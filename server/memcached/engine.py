"""Memcached 持久化引擎：单文件 SQLite 上的 item 表 + CAS/过期/flush 语义。

存储约定与其它中间件一致：

- 一个服务实例 = 一个 SQLite 文件（``<data_dir>/memcached.db``）；
- **写**：进程内 ``threading.RLock`` + ``BEGIN IMMEDIATE`` 串行化，异常回滚；
- **读**：线程局部连接，WAL 下不被写阻塞；
- key/value 全部 BLOB，二进制安全；``flags`` 保存为 32 位无符号整数；
- 过期是惰性的：访问时检查 ``expire_at``（毫秒时间戳），过期即删除；
- ``flush_all [delay]`` 用 meta.flush_at 记录延迟失效时间，到点后删除
  ``created_at <= flush_at`` 的旧 item（之后新写入的保留）。

表结构（与文档第 6.4 节一致）::

    items(key PRIMARY KEY, value BLOB, flags, expire_at, cas, created_at)
    meta(id=1, next_cas, flush_at)
"""
from __future__ import annotations

import os
import sqlite3
import threading
import time
from contextlib import contextmanager

DEFAULT_MAX_VALUE_BYTES = 1024 * 1024
MAX_UINT64 = (1 << 64) - 1

_SCHEMA = """
CREATE TABLE IF NOT EXISTS items (
    key        BLOB PRIMARY KEY,
    value      BLOB NOT NULL,
    flags      INTEGER NOT NULL,
    expire_at  INTEGER,
    cas        INTEGER NOT NULL,
    created_at INTEGER NOT NULL
) WITHOUT ROWID;
CREATE TABLE IF NOT EXISTS meta (
    id       INTEGER PRIMARY KEY CHECK (id = 1),
    next_cas INTEGER NOT NULL,
    flush_at INTEGER
);
INSERT OR IGNORE INTO meta (id, next_cas, flush_at) VALUES (1, 0, NULL);
"""

#: 引擎层 store 的返回状态
STORED = "STORED"
NOT_STORED = "NOT_STORED"
EXISTS = "EXISTS"
NOT_FOUND = "NOT_FOUND"
TOO_LARGE = "TOO_LARGE"


def now_ms() -> int:
    return int(time.time() * 1000)


def _is_numeric(raw: bytes) -> int | None:
    """把 item 里的十进制字符串解析成 64 位无符号整数；非法返回 None。"""
    if not raw or not raw.isdigit():
        return None
    significant = raw.lstrip(b"0") or b"0"
    if len(significant) > 20:
        return None
    value = int(raw)
    if value > MAX_UINT64:
        return None
    return value


class MemcachedEngine:
    """单文件 SQLite 上的 Memcached item 存储。"""

    def __init__(self, path: str, *,
                 max_value_bytes: int = DEFAULT_MAX_VALUE_BYTES) -> None:
        self.path = os.path.abspath(path)
        directory = os.path.dirname(self.path)
        if directory:
            os.makedirs(directory, exist_ok=True)
        self.max_value_bytes = int(max_value_bytes)
        self._write_lock = threading.RLock()
        self._local = threading.local()
        self._conns: set[sqlite3.Connection] = set()
        self._conns_lock = threading.Lock()
        self.closed = False
        with self._write_lock:
            conn = self._conn()
            conn.executescript(_SCHEMA)

    # ------------------------------------------------------------ 连接与事务

    def _conn(self) -> sqlite3.Connection:
        conn = getattr(self._local, "conn", None)
        if conn is None:
            conn = sqlite3.connect(self.path, timeout=5.0, isolation_level=None,
                                   check_same_thread=False)
            conn.row_factory = sqlite3.Row
            conn.execute("PRAGMA journal_mode=WAL")
            conn.execute("PRAGMA synchronous=NORMAL")
            conn.execute("PRAGMA busy_timeout=5000")
            self._local.conn = conn
            with self._conns_lock:
                self._conns.add(conn)
        return conn

    @contextmanager
    def _write(self):
        if self.closed:
            raise sqlite3.ProgrammingError("Memcached 引擎已关闭")
        with self._write_lock:
            conn = self._conn()
            conn.execute("BEGIN IMMEDIATE")
            try:
                yield conn
            except BaseException:
                conn.execute("ROLLBACK")
                raise
            else:
                conn.execute("COMMIT")

    def close(self) -> None:
        if self.closed:
            return
        self.closed = True
        with self._conns_lock:
            conns = list(self._conns)
            self._conns.clear()
        for conn in conns:
            try:
                conn.close()
            except sqlite3.Error:
                pass
        self._local = threading.local()

    # ------------------------------------------------------------ 内部工具

    @staticmethod
    def _flush_due(conn: sqlite3.Connection, now: int) -> bool:
        row = conn.execute("SELECT flush_at FROM meta WHERE id=1").fetchone()
        flush_at = row["flush_at"] if row is not None else None
        if flush_at is None or flush_at > now:
            return False
        conn.execute("DELETE FROM items WHERE created_at <= ?", (flush_at,))
        conn.execute("UPDATE meta SET flush_at=NULL WHERE id=1")
        return True

    def _maybe_flush(self, now: int) -> None:
        """读路径：如果延迟 flush 已到点，补一次写事务把旧数据清掉。"""
        conn = self._conn()
        row = conn.execute("SELECT flush_at FROM meta WHERE id=1").fetchone()
        flush_at = row["flush_at"] if row is not None else None
        if flush_at is not None and flush_at <= now:
            with self._write() as writer:
                self._flush_due(writer, now)

    @staticmethod
    def _next_cas(conn: sqlite3.Connection) -> int:
        conn.execute("UPDATE meta SET next_cas = next_cas + 1 WHERE id=1")
        return int(conn.execute("SELECT next_cas FROM meta WHERE id=1").fetchone()[0])

    @staticmethod
    def _fetch(conn: sqlite3.Connection, key: bytes) -> sqlite3.Row | None:
        return conn.execute(
            "SELECT key, value, flags, expire_at, cas, created_at "
            "FROM items WHERE key=?", (key,)).fetchone()

    @staticmethod
    def _drop_expired(conn: sqlite3.Connection, key: bytes, cas: int,
                      now: int) -> None:
        conn.execute(
            "DELETE FROM items WHERE key=? AND cas=? "
            "AND expire_at IS NOT NULL AND expire_at <= ?", (key, cas, now))

    @staticmethod
    def _row_dict(row: sqlite3.Row) -> dict:
        return {
            "key": bytes(row["key"]),
            "value": bytes(row["value"]),
            "flags": int(row["flags"]),
            "expire_at": row["expire_at"],
            "cas": int(row["cas"]),
            "created_at": int(row["created_at"]),
        }

    # ------------------------------------------------------------ 读写命令

    def lookup(self, key: bytes, now: int | None = None) -> tuple[str, dict | None]:
        """返回 ``("hit"|"miss"|"expired", item)``；过期项顺带删除。"""
        now = now_ms() if now is None else now
        self._maybe_flush(now)
        row = self._fetch(self._conn(), key)
        if row is None:
            return "miss", None
        expire_at = row["expire_at"]
        if expire_at is not None and expire_at <= now:
            with self._write() as conn:
                self._drop_expired(conn, key, int(row["cas"]), now)
            return "expired", None
        return "hit", self._row_dict(row)

    def store(self, mode: str, key: bytes, value: bytes, flags: int,
              expire_at: int | None, cas_expected: int | None = None) -> str:
        """执行 set/add/replace/append/prepend/cas 并返回协议结果状态。"""
        now = now_ms()
        with self._write() as conn:
            self._flush_due(conn, now)
            row = self._fetch(conn, key)
            if row is not None and row["expire_at"] is not None \
                    and row["expire_at"] <= now:
                conn.execute("DELETE FROM items WHERE key=? AND cas=?",
                             (key, int(row["cas"])))
                row = None
            existing = self._row_dict(row) if row is not None else None
            if mode == "add":
                if existing is not None:
                    return NOT_STORED
                new_value = value
            elif mode == "replace":
                if existing is None:
                    return NOT_STORED
                new_value = value
            elif mode == "append":
                if existing is None:
                    return NOT_STORED
                new_value = existing["value"] + value
            elif mode == "prepend":
                if existing is None:
                    return NOT_STORED
                new_value = value + existing["value"]
            elif mode == "cas":
                if existing is None:
                    return NOT_FOUND
                if existing["cas"] != cas_expected:
                    return EXISTS
                new_value = value
            else:  # set
                new_value = value
            if len(new_value) > self.max_value_bytes:
                return TOO_LARGE
            if mode in ("append", "prepend") and existing is not None:
                # append/prepend 保留原有 flags 与 exptime（忽略命令里的值）
                flags = existing["flags"]
                expire_at = existing["expire_at"]
            cas = self._next_cas(conn)
            conn.execute(
                "INSERT INTO items (key, value, flags, expire_at, cas, created_at) "
                "VALUES (?, ?, ?, ?, ?, ?) "
                "ON CONFLICT(key) DO UPDATE SET value=excluded.value, "
                "flags=excluded.flags, expire_at=excluded.expire_at, "
                "cas=excluded.cas, created_at=excluded.created_at",
                (key, new_value, int(flags), expire_at, cas, now))
            return STORED

    def delete(self, key: bytes) -> bool:
        now = now_ms()
        with self._write() as conn:
            self._flush_due(conn, now)
            row = self._fetch(conn, key)
            if row is None:
                return False
            conn.execute("DELETE FROM items WHERE key=?", (key,))
            if row["expire_at"] is not None and row["expire_at"] <= now:
                return False
            return True

    def touch(self, key: bytes, expire_at: int | None) -> bool:
        now = now_ms()
        with self._write() as conn:
            self._flush_due(conn, now)
            row = self._fetch(conn, key)
            if row is None:
                return False
            if row["expire_at"] is not None and row["expire_at"] <= now:
                conn.execute("DELETE FROM items WHERE key=? AND cas=?",
                             (key, int(row["cas"])))
                return False
            conn.execute(
                "UPDATE items SET expire_at=?, created_at=? WHERE key=?",
                (expire_at, now, key))
            return True

    def incr_decr(self, key: bytes, delta: int,
                  increment: bool) -> tuple[str, bytes | None]:
        """返回 ``("OK", 新值字节)`` / ``("NOT_FOUND", None)`` / ``("NON_NUMERIC", None)``。"""
        now = now_ms()
        with self._write() as conn:
            self._flush_due(conn, now)
            row = self._fetch(conn, key)
            if row is None:
                return "NOT_FOUND", None
            if row["expire_at"] is not None and row["expire_at"] <= now:
                conn.execute("DELETE FROM items WHERE key=? AND cas=?",
                             (key, int(row["cas"])))
                return "NOT_FOUND", None
            current = _is_numeric(bytes(row["value"]))
            if current is None:
                return "NON_NUMERIC", None
            if increment:
                new_value = (current + delta) & MAX_UINT64
            else:
                new_value = max(0, current - delta)
            payload = str(new_value).encode("ascii")
            cas = self._next_cas(conn)
            conn.execute(
                "UPDATE items SET value=?, cas=?, created_at=? WHERE key=?",
                (payload, cas, now, key))
            return "OK", payload

    def flush_all(self, delay_seconds: int = 0) -> None:
        now = now_ms()
        with self._write() as conn:
            self._flush_due(conn, now)
            if delay_seconds <= 0:
                conn.execute("DELETE FROM items")
                conn.execute("UPDATE meta SET flush_at=NULL WHERE id=1")
            else:
                conn.execute("UPDATE meta SET flush_at=? WHERE id=1",
                             (now + delay_seconds * 1000,))

    # ------------------------------------------------------------ 统计 / 控制台

    def stats_state(self, now: int | None = None) -> dict:
        now = now_ms() if now is None else now
        self._maybe_flush(now)
        row = self._conn().execute(
            "SELECT COUNT(*) AS n, COALESCE(SUM(LENGTH(value)), 0) AS bytes "
            "FROM items WHERE expire_at IS NULL OR expire_at > ?",
            (now,)).fetchone()
        return {"curr_items": int(row["n"]), "bytes": int(row["bytes"])}

    def list_items(self, limit: int = 200, now: int | None = None) -> list[dict]:
        now = now_ms() if now is None else now
        self._maybe_flush(now)
        rows = self._conn().execute(
            "SELECT key, value, flags, expire_at, cas, created_at FROM items "
            "WHERE expire_at IS NULL OR expire_at > ? ORDER BY key LIMIT ?",
            (now, max(1, int(limit)))).fetchall()
        return [self._row_dict(row) for row in rows]
