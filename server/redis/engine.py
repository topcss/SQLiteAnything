"""Redis 数据引擎：把 Redis 的键空间与数据类型语义映射到 SQLite。

设计要点：

- 每个客户端连接持有一个 Engine（绑定一条 sqlite 连接），事务状态天然隔离；
- 每条写命令默认在 ``BEGIN IMMEDIATE`` 中完成，保证单命令原子性；
- ``MULTI/EXEC`` 由上层调用 ``begin()/commit()`` 包住多条命令；
- 所有值以 BLOB 存储，做到二进制安全；
- 每个 key 维护自增版本号，用于 ``WATCH`` 的乐观并发检查。
"""
from __future__ import annotations

import fnmatch
import math
import re
import sqlite3
import struct
import time
from contextlib import contextmanager
from typing import Any, Iterable

from ..resp import ReplyError

WRONGTYPE = "WRONGTYPE Operation against a key holding the wrong kind of value"
INT64_MIN = -(2 ** 63)
INT64_MAX = 2 ** 63 - 1

SCHEMA = """
CREATE TABLE IF NOT EXISTS kv(
    db INTEGER NOT NULL, key BLOB NOT NULL, type TEXT NOT NULL,
    expire_at INTEGER, PRIMARY KEY(db, key)) WITHOUT ROWID;
CREATE TABLE IF NOT EXISTS kv_str(
    db INTEGER NOT NULL, key BLOB NOT NULL, val BLOB NOT NULL,
    PRIMARY KEY(db, key)) WITHOUT ROWID;
CREATE TABLE IF NOT EXISTS kv_hash(
    db INTEGER NOT NULL, key BLOB NOT NULL, field BLOB NOT NULL, val BLOB NOT NULL,
    PRIMARY KEY(db, key, field)) WITHOUT ROWID;
CREATE TABLE IF NOT EXISTS kv_list(
    db INTEGER NOT NULL, key BLOB NOT NULL, seq INTEGER NOT NULL, val BLOB NOT NULL,
    PRIMARY KEY(db, key, seq)) WITHOUT ROWID;
CREATE TABLE IF NOT EXISTS kv_set(
    db INTEGER NOT NULL, key BLOB NOT NULL, member BLOB NOT NULL,
    PRIMARY KEY(db, key, member)) WITHOUT ROWID;
CREATE TABLE IF NOT EXISTS kv_zset(
    db INTEGER NOT NULL, key BLOB NOT NULL, member BLOB NOT NULL, score REAL NOT NULL,
    PRIMARY KEY(db, key, member)) WITHOUT ROWID;
CREATE INDEX IF NOT EXISTS idx_zset_score ON kv_zset(db, key, score, member);
CREATE TABLE IF NOT EXISTS kv_stream(
    db INTEGER NOT NULL, key BLOB NOT NULL, ms INTEGER NOT NULL, seq INTEGER NOT NULL,
    fields BLOB NOT NULL, PRIMARY KEY(db, key, ms, seq)) WITHOUT ROWID;
CREATE TABLE IF NOT EXISTS kv_stream_group(
    db INTEGER NOT NULL, key BLOB NOT NULL, group_name BLOB NOT NULL,
    last_delivered_id BLOB NOT NULL, entries_read INTEGER,
    PRIMARY KEY(db, key, group_name)) WITHOUT ROWID;
CREATE TABLE IF NOT EXISTS kv_stream_consumer(
    db INTEGER NOT NULL, key BLOB NOT NULL, group_name BLOB NOT NULL,
    consumer BLOB NOT NULL, seen_time INTEGER NOT NULL, active_time INTEGER NOT NULL,
    PRIMARY KEY(db, key, group_name, consumer)) WITHOUT ROWID;
CREATE TABLE IF NOT EXISTS kv_stream_pending(
    db INTEGER NOT NULL, key BLOB NOT NULL, group_name BLOB NOT NULL,
    consumer BLOB NOT NULL, id_ms INTEGER NOT NULL, id_seq INTEGER NOT NULL,
    delivery_time INTEGER NOT NULL, delivery_count INTEGER NOT NULL,
    PRIMARY KEY(db, key, group_name, consumer, id_ms, id_seq)) WITHOUT ROWID;
CREATE INDEX IF NOT EXISTS idx_stream_pending_id
    ON kv_stream_pending(db, key, group_name, id_ms, id_seq);
CREATE TABLE IF NOT EXISTS kv_ver(
    db INTEGER NOT NULL, key BLOB NOT NULL, ver INTEGER NOT NULL,
    PRIMARY KEY(db, key)) WITHOUT ROWID;
"""

#: 键值数据表：DEL / SET 覆盖 / FLUSHDB / RENAME 都要整表清理或复制
VALUE_TABLES = (
    "kv_str", "kv_hash", "kv_list", "kv_set", "kv_zset", "kv_stream",
    "kv_stream_group", "kv_stream_consumer", "kv_stream_pending",
)

#: Redis 7.4 实测文案（见 docs/realenv/redis.md）
STREAM_GROUP_MISSING_KEY = (
    "ERR The XGROUP subcommand requires the key to exist. Note that for CREATE "
    "you may want to use the MKSTREAM option to create an empty stream "
    "automatically.")
STREAM_BUSYGROUP = "BUSYGROUP Consumer Group name already exists"

_INT_RE = re.compile(rb"^[+-]?[0-9]+$")


def init_schema(conn: sqlite3.Connection) -> None:
    conn.row_factory = sqlite3.Row
    conn.executescript(SCHEMA)


def now_ms() -> int:
    return int(time.time() * 1000)


def format_float(value: float) -> bytes:
    if math.isinf(value):
        return b"inf" if value > 0 else b"-inf"
    text = repr(float(value))
    if text.endswith(".0"):
        text = text[:-2]
    return text.encode()


def parse_float(raw: bytes) -> float:
    try:
        value = float(raw)
    except (TypeError, ValueError) as exc:
        raise ReplyError("ERR value is not a valid float") from exc
    if math.isnan(value):
        raise ReplyError("ERR value is not a valid float")
    return value


def parse_int(raw: bytes) -> int:
    if not _INT_RE.match(raw):
        raise ReplyError("ERR value is not an integer or out of range")
    value = int(raw)
    if value < INT64_MIN or value > INT64_MAX:
        raise ReplyError("ERR value is not an integer or out of range")
    return value


def parse_score(raw: bytes) -> float:
    text = raw.lower()
    if text in (b"+inf", b"inf"):
        return math.inf
    if text == b"-inf":
        return -math.inf
    try:
        value = float(raw)
    except (TypeError, ValueError) as exc:
        raise ReplyError("ERR min or max is not a float") from exc
    if math.isnan(value):
        raise ReplyError("ERR min or max is not a float")
    return value


def _glob(pattern: bytes, text: bytes) -> bool:
    return fnmatch.fnmatchcase(text.decode("latin-1"), pattern.decode("latin-1"))


def _name(raw: bytes) -> str:
    """错误文案里的 key / 组名：按 latin-1 回显，不丢字节。"""
    return raw.decode("latin-1")


def _norm_range(size: int, start: int, stop: int) -> tuple[int, int]:
    if start < 0:
        start += size
    if stop < 0:
        stop += size
    start = max(start, 0)
    stop = min(stop, size - 1)
    if start > stop or start >= size or stop < 0:
        return 1, 0
    return start, stop


def _pack_pairs(pairs: Iterable[tuple[bytes, bytes]]) -> bytes:
    out = bytearray()
    for field, value in pairs:
        out += struct.pack("<I", len(field)) + field
        out += struct.pack("<I", len(value)) + value
    return bytes(out)


def _unpack_pairs(blob: bytes) -> list[tuple[bytes, bytes]]:
    pairs = []
    pos = 0
    while pos < len(blob):
        (flen,) = struct.unpack_from("<I", blob, pos)
        pos += 4
        field = blob[pos:pos + flen]
        pos += flen
        (vlen,) = struct.unpack_from("<I", blob, pos)
        pos += 4
        value = blob[pos:pos + vlen]
        pos += vlen
        pairs.append((field, value))
    return pairs


class Engine:
    """一个逻辑库（db 0..15）上的 Redis 操作集合。"""

    def __init__(self, conn: sqlite3.Connection, db: int = 0) -> None:
        self.conn = conn
        self.db = db
        self._depth = 0
        init_schema(conn)

    # ------------------------------------------------------------ 事务

    @contextmanager
    def tx(self):
        if self._depth:
            yield
            return
        self.conn.execute("BEGIN IMMEDIATE")
        self._depth = 1
        try:
            yield
            self.conn.execute("COMMIT")
        except BaseException:
            self.conn.execute("ROLLBACK")
            raise
        finally:
            self._depth = 0

    def begin(self) -> None:
        if not self._depth:
            self.conn.execute("BEGIN IMMEDIATE")
            self._depth = 1

    def commit(self) -> None:
        if self._depth:
            self.conn.execute("COMMIT")
            self._depth = 0

    def rollback(self) -> None:
        if self._depth:
            self.conn.execute("ROLLBACK")
            self._depth = 0

    # ------------------------------------------------------------ 键元数据

    def _fetch(self, key: bytes) -> sqlite3.Row | None:
        row = self.conn.execute(
            "SELECT type, expire_at FROM kv WHERE db=? AND key=?", (self.db, key)
        ).fetchone()
        if row is None:
            return None
        expire = row["expire_at"]
        if expire is not None and expire <= now_ms():
            self._drop(key)
            return None
        return row

    def _ensure(self, key: bytes, type_: str) -> None:
        row = self._fetch(key)
        if row is None:
            self.conn.execute(
                "INSERT INTO kv(db,key,type,expire_at) VALUES(?,?,?,NULL)",
                (self.db, key, type_),
            )
            return
        if row["type"] != type_:
            raise ReplyError(WRONGTYPE)

    def _drop(self, key: bytes) -> None:
        for table in VALUE_TABLES:
            self.conn.execute(f"DELETE FROM {table} WHERE db=? AND key=?", (self.db, key))
        self.conn.execute("DELETE FROM kv WHERE db=? AND key=?", (self.db, key))
        self._bump(key)

    def _reset(self, key: bytes, type_: str) -> None:
        """丢弃旧类型数据后，把 key 置为指定类型（用于 SET 覆盖）。"""
        for table in VALUE_TABLES:
            self.conn.execute(f"DELETE FROM {table} WHERE db=? AND key=?", (self.db, key))
        self.conn.execute(
            "INSERT INTO kv(db,key,type,expire_at) VALUES(?,?,?,NULL) "
            "ON CONFLICT(db,key) DO UPDATE SET type=excluded.type, expire_at=NULL",
            (self.db, key, type_),
        )

    def _bump(self, key: bytes) -> None:
        self.conn.execute(
            "INSERT INTO kv_ver(db,key,ver) VALUES(?,?,1) "
            "ON CONFLICT(db,key) DO UPDATE SET ver=ver+1",
            (self.db, key),
        )

    def version(self, key: bytes) -> int:
        row = self.conn.execute(
            "SELECT ver FROM kv_ver WHERE db=? AND key=?", (self.db, key)
        ).fetchone()
        return int(row["ver"]) if row else 0

    def type_of(self, key: bytes) -> str | None:
        row = self._fetch(key)
        return row["type"] if row else None

    def exists(self, *keys: bytes) -> int:
        return sum(1 for key in keys if self._fetch(key) is not None)

    def delete(self, *keys: bytes) -> int:
        count = 0
        with self.tx():
            for key in keys:
                if self._fetch(key) is not None:
                    self._drop(key)
                    count += 1
        return count

    def expire(self, key: bytes, at_ms: int) -> bool:
        with self.tx():
            if self._fetch(key) is None:
                return False
            self.conn.execute(
                "UPDATE kv SET expire_at=? WHERE db=? AND key=?", (at_ms, self.db, key)
            )
            self._bump(key)
        return True

    def pttl(self, key: bytes) -> int:
        row = self._fetch(key)
        if row is None:
            return -2
        if row["expire_at"] is None:
            return -1
        return max(0, int(row["expire_at"]) - now_ms())

    def persist(self, key: bytes) -> bool:
        with self.tx():
            row = self._fetch(key)
            if row is None or row["expire_at"] is None:
                return False
            self.conn.execute(
                "UPDATE kv SET expire_at=NULL WHERE db=? AND key=?", (self.db, key)
            )
            self._bump(key)
        return True

    def keys(self, pattern: bytes = b"*") -> list[bytes]:
        rows = self.conn.execute(
            "SELECT key FROM kv WHERE db=? AND (expire_at IS NULL OR expire_at>?)",
            (self.db, now_ms()),
        ).fetchall()
        return sorted(row["key"] for row in rows if _glob(pattern, row["key"]))

    def randomkey(self) -> bytes | None:
        row = self.conn.execute(
            "SELECT key FROM kv WHERE db=? AND (expire_at IS NULL OR expire_at>?) "
            "ORDER BY RANDOM() LIMIT 1",
            (self.db, now_ms()),
        ).fetchone()
        return row["key"] if row else None

    def dbsize(self) -> int:
        row = self.conn.execute(
            "SELECT count(*) AS n FROM kv WHERE db=? AND (expire_at IS NULL OR expire_at>?)",
            (self.db, now_ms()),
        ).fetchone()
        return int(row["n"])

    def flushdb(self) -> None:
        with self.tx():
            for table in ("kv", *VALUE_TABLES):
                self.conn.execute(f"DELETE FROM {table} WHERE db=?", (self.db,))

    def rename(self, src: bytes, dst: bytes, nx: bool = False) -> bool:
        with self.tx():
            if self._fetch(src) is None:
                raise ReplyError("ERR no such key")
            if nx and self._fetch(dst) is not None:
                return False
            self._copy_value(src, dst)
            self._drop(src)
        return True

    def _copy_value(self, src: bytes, dst: bytes) -> None:
        """把 src 的类型、TTL 与数据整体复制到 dst（覆盖 dst）。"""
        self._reset(dst, self.type_of(src) or "string")
        self.conn.execute(
            "UPDATE kv SET expire_at=(SELECT expire_at FROM kv WHERE db=? AND key=?) "
            "WHERE db=? AND key=?",
            (self.db, src, self.db, dst),
        )
        for table, col in (("kv_str", "val"), ("kv_hash", "field,val"),
                           ("kv_list", "seq,val"), ("kv_set", "member"),
                           ("kv_zset", "member,score"),
                           ("kv_stream", "ms,seq,fields"),
                           ("kv_stream_group", "group_name,last_delivered_id,entries_read"),
                           ("kv_stream_consumer", "group_name,consumer,seen_time,active_time"),
                           ("kv_stream_pending", "group_name,consumer,id_ms,id_seq,"
                                                 "delivery_time,delivery_count")):
            cols = ", ".join(part.strip() for part in col.split(","))
            self.conn.execute(
                f"INSERT INTO {table}(db,key,{cols}) SELECT db,?,{cols} FROM {table} "
                f"WHERE db=? AND key=?",
                (dst, self.db, src),
            )
        self._bump(dst)

    def scan(self, cursor: int, pattern: bytes | None = None,
             count: int = 10, type_: bytes | None = None) -> tuple[int, list[bytes]]:
        rows = self.conn.execute(
            "SELECT key, type FROM kv WHERE db=? AND (expire_at IS NULL OR expire_at>?) "
            "ORDER BY key",
            (self.db, now_ms()),
        ).fetchall()
        items = [row["key"] for row in rows
                 if (pattern is None or _glob(pattern, row["key"]))
                 and (type_ is None or row["type"] == type_.decode())]
        chunk = items[cursor:cursor + max(count, 1)]
        nxt = cursor + len(chunk)
        if nxt >= len(items):
            nxt = 0
        return nxt, chunk

    # ------------------------------------------------------------ 字符串

    def _str_value(self, key: bytes) -> bytes | None:
        row = self.conn.execute(
            "SELECT val FROM kv_str WHERE db=? AND key=?", (self.db, key)
        ).fetchone()
        return row["val"] if row else None

    def get(self, key: bytes) -> bytes | None:
        row = self._fetch(key)
        if row is None:
            return None
        if row["type"] != "string":
            raise ReplyError(WRONGTYPE)
        return self._str_value(key)

    def set(self, key: bytes, value: bytes, *, nx: bool = False, xx: bool = False,
            get: bool = False, expire_at_ms: int | None = None,
            keep_ttl: bool = False) -> tuple[bool, bytes | None]:
        with self.tx():
            row = self._fetch(key)
            old: bytes | None = None
            if row is not None and row["type"] == "string":
                old = self._str_value(key)
            if get and row is not None and row["type"] != "string":
                raise ReplyError(WRONGTYPE)
            if nx and row is not None:
                return False, old
            if xx and row is None:
                return False, old
            if row is not None and row["type"] != "string":
                self._reset(key, "string")
            else:
                self._ensure(key, "string")
            self.conn.execute(
                "INSERT INTO kv_str(db,key,val) VALUES(?,?,?) "
                "ON CONFLICT(db,key) DO UPDATE SET val=excluded.val",
                (self.db, key, value),
            )
            if keep_ttl and row is not None:
                expire = row["expire_at"]
            else:
                expire = expire_at_ms
            self.conn.execute(
                "UPDATE kv SET expire_at=? WHERE db=? AND key=?", (expire, self.db, key)
            )
            self._bump(key)
        return True, old

    def setnx(self, key: bytes, value: bytes) -> bool:
        return self.set(key, value, nx=True)[0]

    def getdel(self, key: bytes) -> bytes | None:
        with self.tx():
            row = self._fetch(key)
            if row is None:
                return None
            if row["type"] != "string":
                raise ReplyError(WRONGTYPE)
            value = self._str_value(key)
            self._drop(key)
        return value

    def getex(self, key: bytes, expire_at_ms: int | None | object = ...) -> bytes | None:
        row = self._fetch(key)
        if row is None:
            return None
        if row["type"] != "string":
            raise ReplyError(WRONGTYPE)
        if expire_at_ms is not ...:
            with self.tx():
                self.conn.execute(
                    "UPDATE kv SET expire_at=? WHERE db=? AND key=?",
                    (expire_at_ms, self.db, key),
                )
                self._bump(key)
        return self._str_value(key)

    def append(self, key: bytes, value: bytes) -> int:
        with self.tx():
            row = self._fetch(key)
            if row is None:
                self._ensure(key, "string")
                current = b""
            elif row["type"] != "string":
                raise ReplyError(WRONGTYPE)
            else:
                current = self._str_value(key) or b""
            merged = current + value
            self.conn.execute(
                "INSERT INTO kv_str(db,key,val) VALUES(?,?,?) "
                "ON CONFLICT(db,key) DO UPDATE SET val=excluded.val",
                (self.db, key, merged),
            )
            self._bump(key)
        return len(merged)

    def strlen(self, key: bytes) -> int:
        return len(self.get(key) or b"")

    def incrby(self, key: bytes, delta: int) -> int:
        with self.tx():
            row = self._fetch(key)
            if row is not None and row["type"] != "string":
                raise ReplyError(WRONGTYPE)
            current = self._str_value(key) if row is not None else None
            base = parse_int(current if current is not None else b"0")
            value = base + delta
            if value < INT64_MIN or value > INT64_MAX:
                raise ReplyError("ERR increment or decrement would overflow")
            self._ensure(key, "string")
            self.conn.execute(
                "INSERT INTO kv_str(db,key,val) VALUES(?,?,?) "
                "ON CONFLICT(db,key) DO UPDATE SET val=excluded.val",
                (self.db, key, str(value).encode()),
            )
            self._bump(key)
        return value

    def incrbyfloat(self, key: bytes, delta: float) -> bytes:
        with self.tx():
            row = self._fetch(key)
            if row is not None and row["type"] != "string":
                raise ReplyError(WRONGTYPE)
            current = self._str_value(key) if row is not None else None
            base = parse_float(current if current is not None else b"0")
            value = base + delta
            if math.isnan(value) or math.isinf(value):
                raise ReplyError("ERR increment would produce NaN or Infinity")
            text = format_float(value)
            self._ensure(key, "string")
            self.conn.execute(
                "INSERT INTO kv_str(db,key,val) VALUES(?,?,?) "
                "ON CONFLICT(db,key) DO UPDATE SET val=excluded.val",
                (self.db, key, text),
            )
            self._bump(key)
        return text

    def getrange(self, key: bytes, start: int, stop: int) -> bytes:
        value = self.get(key) or b""
        size = len(value)
        if start < 0:
            start += size
        if stop < 0:
            stop += size
        start = max(start, 0)
        stop = min(stop, size - 1)
        if start > stop or size == 0:
            return b""
        return value[start:stop + 1]

    def setrange(self, key: bytes, offset: int, value: bytes) -> int:
        if offset < 0:
            raise ReplyError("ERR offset is out of range")
        if not value:
            return self.strlen(key)
        with self.tx():
            current = self.get(key) or b""
            if offset > len(current):
                current = current + b"\x00" * (offset - len(current))
            merged = current[:offset] + value + current[offset + len(value):]
            self._ensure(key, "string")
            self.conn.execute(
                "INSERT INTO kv_str(db,key,val) VALUES(?,?,?) "
                "ON CONFLICT(db,key) DO UPDATE SET val=excluded.val",
                (self.db, key, merged),
            )
            self._bump(key)
        return len(merged)

    def mget(self, keys: list[bytes]) -> list[bytes | None]:
        out: list[bytes | None] = []
        for key in keys:
            row = self._fetch(key)
            if row is None or row["type"] != "string":
                out.append(None)
            else:
                out.append(self._str_value(key))
        return out

    def mset(self, pairs: list[tuple[bytes, bytes]]) -> None:
        with self.tx():
            for key, value in pairs:
                self.set(key, value)

    def msetnx(self, pairs: list[tuple[bytes, bytes]]) -> bool:
        if any(self._fetch(key) is not None for key, _ in pairs):
            return False
        self.mset(pairs)
        return True

    # ------------------------------------------------------------ 哈希

    def hset(self, key: bytes, pairs: list[tuple[bytes, bytes]]) -> int:
        added = 0
        with self.tx():
            self._ensure(key, "hash")
            for field, value in pairs:
                exists = self.conn.execute(
                    "SELECT 1 FROM kv_hash WHERE db=? AND key=? AND field=?",
                    (self.db, key, field),
                ).fetchone()
                if not exists:
                    added += 1
                self.conn.execute(
                    "INSERT INTO kv_hash(db,key,field,val) VALUES(?,?,?,?) "
                    "ON CONFLICT(db,key,field) DO UPDATE SET val=excluded.val",
                    (self.db, key, field, value),
                )
            self._bump(key)
        return added

    def hsetnx(self, key: bytes, field: bytes, value: bytes) -> bool:
        with self.tx():
            self._ensure(key, "hash")
            exists = self.conn.execute(
                "SELECT 1 FROM kv_hash WHERE db=? AND key=? AND field=?",
                (self.db, key, field),
            ).fetchone()
            if exists:
                return False
            self.conn.execute(
                "INSERT INTO kv_hash(db,key,field,val) VALUES(?,?,?,?)",
                (self.db, key, field, value),
            )
            self._bump(key)
        return True

    def _hash_row(self, key: bytes, need: bool = True) -> bool:
        row = self._fetch(key)
        if row is None:
            return False
        if row["type"] != "hash":
            raise ReplyError(WRONGTYPE)
        return True

    def hget(self, key: bytes, field: bytes) -> bytes | None:
        if not self._hash_row(key):
            return None
        row = self.conn.execute(
            "SELECT val FROM kv_hash WHERE db=? AND key=? AND field=?",
            (self.db, key, field),
        ).fetchone()
        return row["val"] if row else None

    def hmget(self, key: bytes, fields: list[bytes]) -> list[bytes | None]:
        if not self._hash_row(key):
            return [None] * len(fields)
        return [self.hget(key, field) for field in fields]

    def hgetall(self, key: bytes) -> dict[bytes, bytes]:
        if not self._hash_row(key):
            return {}
        rows = self.conn.execute(
            "SELECT field, val FROM kv_hash WHERE db=? AND key=? ORDER BY field",
            (self.db, key),
        )
        return {row["field"]: row["val"] for row in rows}

    def hdel(self, key: bytes, fields: list[bytes]) -> int:
        if not self._hash_row(key):
            return 0
        removed = 0
        with self.tx():
            for field in fields:
                cur = self.conn.execute(
                    "DELETE FROM kv_hash WHERE db=? AND key=? AND field=?",
                    (self.db, key, field),
                )
                removed += cur.rowcount
            if removed:
                self._bump(key)
                self._drop_if_empty_hash(key)
        return removed

    def _drop_if_empty_hash(self, key: bytes) -> None:
        row = self.conn.execute(
            "SELECT 1 FROM kv_hash WHERE db=? AND key=? LIMIT 1", (self.db, key)
        ).fetchone()
        if row is None:
            self._drop(key)

    def hexists(self, key: bytes, field: bytes) -> bool:
        if not self._hash_row(key):
            return False
        row = self.conn.execute(
            "SELECT 1 FROM kv_hash WHERE db=? AND key=? AND field=?",
            (self.db, key, field),
        ).fetchone()
        return row is not None

    def hlen(self, key: bytes) -> int:
        if not self._hash_row(key):
            return 0
        return int(self.conn.execute(
            "SELECT count(*) AS n FROM kv_hash WHERE db=? AND key=?", (self.db, key)
        ).fetchone()["n"])

    def hkeys(self, key: bytes) -> list[bytes]:
        if not self._hash_row(key):
            return []
        rows = self.conn.execute(
            "SELECT field FROM kv_hash WHERE db=? AND key=? ORDER BY field", (self.db, key)
        )
        return [row["field"] for row in rows]

    def hvals(self, key: bytes) -> list[bytes]:
        if not self._hash_row(key):
            return []
        rows = self.conn.execute(
            "SELECT val FROM kv_hash WHERE db=? AND key=? ORDER BY field", (self.db, key)
        )
        return [row["val"] for row in rows]

    def hincrby(self, key: bytes, field: bytes, delta: int) -> int:
        with self.tx():
            current = self.hget(key, field)
            base = 0 if current is None else parse_int(current)
            value = base + delta
            if value < INT64_MIN or value > INT64_MAX:
                raise ReplyError("ERR increment or decrement would overflow")
            self.hset(key, [(field, str(value).encode())])
        return value

    def hincrbyfloat(self, key: bytes, field: bytes, delta: float) -> bytes:
        with self.tx():
            current = self.hget(key, field)
            base = 0.0 if current is None else parse_float(current)
            value = base + delta
            if math.isnan(value) or math.isinf(value):
                raise ReplyError("ERR increment would produce NaN or Infinity")
            text = format_float(value)
            self.hset(key, [(field, text)])
        return text

    def hscan(self, key: bytes, cursor: int, pattern: bytes | None = None,
              count: int = 10) -> tuple[int, list[tuple[bytes, bytes]]]:
        data = self.hgetall(key)
        items = [(f, v) for f, v in data.items() if pattern is None or _glob(pattern, f)]
        chunk = items[cursor:cursor + max(count, 1)]
        nxt = cursor + len(chunk)
        return (0 if nxt >= len(items) else nxt), chunk

    def hrandfield(self, key: bytes, count: int) -> list[bytes]:
        fields = self.hkeys(key)
        if count >= 0:
            import random
            random.shuffle(fields)
            return fields[:count]
        import random
        return [random.choice(fields) for _ in range(-count)] if fields else []

    # ------------------------------------------------------------ 列表

    def _list_rows(self, key: bytes) -> list[sqlite3.Row]:
        row = self._fetch(key)
        if row is None:
            return []
        if row["type"] != "list":
            raise ReplyError(WRONGTYPE)
        return self.conn.execute(
            "SELECT seq, val FROM kv_list WHERE db=? AND key=? ORDER BY seq", (self.db, key)
        ).fetchall()

    def llen(self, key: bytes) -> int:
        return len(self._list_rows(key))

    def lpush(self, key: bytes, values: list[bytes], left: bool = True,
              only_exists: bool = False) -> int:
        row = self._fetch(key)
        if row is None and only_exists:
            return 0
        with self.tx():
            self._ensure(key, "list")
            for value in values:
                if left:
                    seq = self.conn.execute(
                        "SELECT COALESCE(MIN(seq),0)-1 FROM kv_list WHERE db=? AND key=?",
                        (self.db, key),
                    ).fetchone()[0]
                else:
                    seq = self.conn.execute(
                        "SELECT COALESCE(MAX(seq),0)+1 FROM kv_list WHERE db=? AND key=?",
                        (self.db, key),
                    ).fetchone()[0]
                self.conn.execute(
                    "INSERT INTO kv_list(db,key,seq,val) VALUES(?,?,?,?)",
                    (self.db, key, seq, value),
                )
            self._bump(key)
            return int(self.conn.execute(
                "SELECT count(*) AS n FROM kv_list WHERE db=? AND key=?", (self.db, key)
            ).fetchone()["n"])

    def lpop(self, key: bytes, count: int | None = None, left: bool = True) -> list[bytes]:
        with self.tx():
            rows = self._list_rows(key)
            if not rows:
                return []
            take = 1 if count is None else max(count, 0)
            if take == 0:
                return []
            chosen = rows[:take] if left else rows[-take:]
            for row in chosen:
                self.conn.execute(
                    "DELETE FROM kv_list WHERE db=? AND key=? AND seq=?",
                    (self.db, key, row["seq"]),
                )
            self._bump(key)
            self._drop_if_empty_list(key)
            values = [row["val"] for row in chosen]
            return values if left else list(reversed(values))

    def _drop_if_empty_list(self, key: bytes) -> None:
        row = self.conn.execute(
            "SELECT 1 FROM kv_list WHERE db=? AND key=? LIMIT 1", (self.db, key)
        ).fetchone()
        if row is None:
            self._drop(key)

    def lrange(self, key: bytes, start: int, stop: int) -> list[bytes]:
        rows = self._list_rows(key)
        start, stop = _norm_range(len(rows), start, stop)
        return [row["val"] for row in rows[start:stop + 1]]

    def lindex(self, key: bytes, index: int) -> bytes | None:
        values = [row["val"] for row in self._list_rows(key)]
        if index < 0:
            index += len(values)
        if 0 <= index < len(values):
            return values[index]
        return None

    def lset(self, key: bytes, index: int, value: bytes) -> None:
        with self.tx():
            rows = self._list_rows(key)
            if index < 0:
                index += len(rows)
            if not (0 <= index < len(rows)):
                raise ReplyError("ERR index out of range")
            self.conn.execute(
                "UPDATE kv_list SET val=? WHERE db=? AND key=? AND seq=?",
                (value, self.db, key, rows[index]["seq"]),
            )
            self._bump(key)

    def _rewrite_list(self, key: bytes, values: list[bytes]) -> None:
        self.conn.execute("DELETE FROM kv_list WHERE db=? AND key=?", (self.db, key))
        if not values:
            self._drop(key)
            return
        for index, value in enumerate(values):
            self.conn.execute(
                "INSERT INTO kv_list(db,key,seq,val) VALUES(?,?,?,?)",
                (self.db, key, index, value),
            )
        self._bump(key)

    def lrem(self, key: bytes, count: int, value: bytes) -> int:
        with self.tx():
            values = [row["val"] for row in self._list_rows(key)]
            removed = 0
            if count == 0:
                kept = [v for v in values if v != value]
                removed = len(values) - len(kept)
            else:
                limit = abs(count)
                kept = []
                iterator = values if count > 0 else list(reversed(values))
                for item in iterator:
                    if item == value and removed < limit:
                        removed += 1
                    else:
                        kept.append(item)
                if count < 0:
                    kept.reverse()
            if removed:
                self._rewrite_list(key, kept)
        return removed

    def ltrim(self, key: bytes, start: int, stop: int) -> None:
        with self.tx():
            rows = self._list_rows(key)
            start, stop = _norm_range(len(rows), start, stop)
            kept = [row["val"] for row in rows[start:stop + 1]]
            self._rewrite_list(key, kept)

    def linsert(self, key: bytes, before: bool, pivot: bytes, value: bytes) -> int:
        with self.tx():
            values = [row["val"] for row in self._list_rows(key)]
            for index, item in enumerate(values):
                if item == pivot:
                    values.insert(index if before else index + 1, value)
                    self._rewrite_list(key, values)
                    return len(values)
            return -1

    def lpos(self, key: bytes, element: bytes, rank: int = 1,
             count: int | None = None) -> list[int] | int | None:
        values = [row["val"] for row in self._list_rows(key)]
        hits = [i for i, item in enumerate(values) if item == element]
        if rank < 0:
            hits = list(reversed(hits))
        skip = abs(rank) - 1
        hits = hits[skip:]
        if count is None:
            return hits[0] if hits else None
        return hits[:count] if count >= 0 else hits

    def rpoplpush(self, src: bytes, dst: bytes) -> bytes | None:
        with self.tx():
            values = self.lpop(src, 1, left=False)
            if not values:
                return None
            self.lpush(dst, values, left=True)
            return values[0]

    def lmove(self, src: bytes, dst: bytes, from_left: bool, to_left: bool) -> bytes | None:
        with self.tx():
            values = self.lpop(src, 1, left=from_left)
            if not values:
                return None
            self.lpush(dst, values, left=to_left)
            return values[0]

    # ------------------------------------------------------------ 集合

    def _set_guard(self, key: bytes) -> bool:
        row = self._fetch(key)
        if row is None:
            return False
        if row["type"] != "set":
            raise ReplyError(WRONGTYPE)
        return True

    def sadd(self, key: bytes, members: list[bytes]) -> int:
        added = 0
        with self.tx():
            self._ensure(key, "set")
            for member in members:
                cur = self.conn.execute(
                    "INSERT OR IGNORE INTO kv_set(db,key,member) VALUES(?,?,?)",
                    (self.db, key, member),
                )
                added += cur.rowcount
            if added:
                self._bump(key)
        return added

    def srem(self, key: bytes, members: list[bytes]) -> int:
        if not self._set_guard(key):
            return 0
        removed = 0
        with self.tx():
            for member in members:
                cur = self.conn.execute(
                    "DELETE FROM kv_set WHERE db=? AND key=? AND member=?",
                    (self.db, key, member),
                )
                removed += cur.rowcount
            if removed:
                self._bump(key)
                self._drop_if_empty_set(key)
        return removed

    def _drop_if_empty_set(self, key: bytes) -> None:
        row = self.conn.execute(
            "SELECT 1 FROM kv_set WHERE db=? AND key=? LIMIT 1", (self.db, key)
        ).fetchone()
        if row is None:
            self._drop(key)

    def smembers(self, key: bytes) -> list[bytes]:
        if not self._set_guard(key):
            return []
        rows = self.conn.execute(
            "SELECT member FROM kv_set WHERE db=? AND key=? ORDER BY member", (self.db, key)
        )
        return [row["member"] for row in rows]

    def scard(self, key: bytes) -> int:
        if not self._set_guard(key):
            return 0
        return int(self.conn.execute(
            "SELECT count(*) AS n FROM kv_set WHERE db=? AND key=?", (self.db, key)
        ).fetchone()["n"])

    def sismember(self, key: bytes, member: bytes) -> bool:
        if not self._set_guard(key):
            return False
        return self.conn.execute(
            "SELECT 1 FROM kv_set WHERE db=? AND key=? AND member=?", (self.db, key, member)
        ).fetchone() is not None

    def smismember(self, key: bytes, members: list[bytes]) -> list[int]:
        return [1 if self.sismember(key, member) else 0 for member in members]

    def _member_set(self, key: bytes) -> set[bytes]:
        return set(self.smembers(key))

    def sinter(self, keys: list[bytes]) -> list[bytes]:
        if not keys:
            return []
        result = self._member_set(keys[0])
        for key in keys[1:]:
            result &= self._member_set(key)
        return sorted(result)

    def sunion(self, keys: list[bytes]) -> list[bytes]:
        result: set[bytes] = set()
        for key in keys:
            result |= self._member_set(key)
        return sorted(result)

    def sdiff(self, keys: list[bytes]) -> list[bytes]:
        if not keys:
            return []
        result = self._member_set(keys[0])
        for key in keys[1:]:
            result -= self._member_set(key)
        return sorted(result)

    def smove(self, src: bytes, dst: bytes, member: bytes) -> bool:
        if not self.sismember(src, member):
            return False
        with self.tx():
            self.srem(src, [member])
            self.sadd(dst, [member])
        return True

    def spop(self, key: bytes, count: int = 1) -> list[bytes]:
        with self.tx():
            members = self.smembers(key)
            import random
            random.shuffle(members)
            chosen = members[:max(count, 0)]
            if chosen:
                self.srem(key, chosen)
            return chosen

    def srandmember(self, key: bytes, count: int = 1) -> list[bytes]:
        members = self.smembers(key)
        import random
        if count >= 0:
            random.shuffle(members)
            return members[:count]
        return [random.choice(members) for _ in range(-count)] if members else []

    def sscan(self, key: bytes, cursor: int, pattern: bytes | None = None,
              count: int = 10) -> tuple[int, list[bytes]]:
        members = self.smembers(key)
        if pattern is not None:
            members = [m for m in members if _glob(pattern, m)]
        chunk = members[cursor:cursor + max(count, 1)]
        nxt = cursor + len(chunk)
        return (0 if nxt >= len(members) else nxt), chunk

    # ------------------------------------------------------------ 有序集合

    def _zset_guard(self, key: bytes) -> bool:
        row = self._fetch(key)
        if row is None:
            return False
        if row["type"] != "zset":
            raise ReplyError(WRONGTYPE)
        return True

    def zadd(self, key: bytes, items: list[tuple[float, bytes]], *, nx: bool = False,
             xx: bool = False, gt: bool = False, lt: bool = False,
             incr: bool = False) -> tuple[int, int, float | None]:
        added = changed = 0
        incr_value: float | None = None
        with self.tx():
            self._ensure(key, "zset")
            for score, member in items:
                row = self.conn.execute(
                    "SELECT score FROM kv_zset WHERE db=? AND key=? AND member=?",
                    (self.db, key, member),
                ).fetchone()
                old = row["score"] if row else None
                if old is not None:
                    if nx:
                        if incr:
                            incr_value = None
                        continue
                    if gt and score <= old:
                        continue
                    if lt and score >= old:
                        continue
                    target = score
                    if incr:
                        target = old + score
                        incr_value = target
                    if target != old:
                        changed += 1
                        self.conn.execute(
                            "UPDATE kv_zset SET score=? WHERE db=? AND key=? AND member=?",
                            (target, self.db, key, member),
                        )
                    elif incr:
                        incr_value = old
                else:
                    if xx:
                        if incr:
                            incr_value = None
                        continue
                    added += 1
                    target = score
                    self.conn.execute(
                        "INSERT INTO kv_zset(db,key,member,score) VALUES(?,?,?,?)",
                        (self.db, key, member, target),
                    )
                    if incr:
                        incr_value = target
            if added or changed or incr_value is not None:
                self._bump(key)
        return added, changed, incr_value

    def zscore(self, key: bytes, member: bytes) -> float | None:
        if not self._zset_guard(key):
            return None
        row = self.conn.execute(
            "SELECT score FROM kv_zset WHERE db=? AND key=? AND member=?",
            (self.db, key, member),
        ).fetchone()
        return row["score"] if row else None

    def zmscore(self, key: bytes, members: list[bytes]) -> list[float | None]:
        return [self.zscore(key, member) for member in members]

    def zincrby(self, key: bytes, delta: float, member: bytes) -> float:
        with self.tx():
            _, _, value = self.zadd(key, [(delta, member)], incr=True, xx=False)
        if value is None:
            raise ReplyError("ERR zincrby failed")
        return value

    def zcard(self, key: bytes) -> int:
        if not self._zset_guard(key):
            return 0
        return int(self.conn.execute(
            "SELECT count(*) AS n FROM kv_zset WHERE db=? AND key=?", (self.db, key)
        ).fetchone()["n"])

    def zcount(self, key: bytes, minimum: float, maximum: float) -> int:
        if not self._zset_guard(key):
            return 0
        row = self.conn.execute(
            "SELECT count(*) AS n FROM kv_zset WHERE db=? AND key=? AND score>=? AND score<=?",
            (self.db, key, minimum, maximum),
        ).fetchone()
        return int(row["n"])

    def _zrows(self, key: bytes, rev: bool = False) -> list[sqlite3.Row]:
        if not self._zset_guard(key):
            return []
        order = "DESC" if rev else "ASC"
        return self.conn.execute(
            f"SELECT member, score FROM kv_zset WHERE db=? AND key=? "
            f"ORDER BY score {order}, member {order}",
            (self.db, key),
        ).fetchall()

    def zrange(self, key: bytes, start: int, stop: int,
               rev: bool = False) -> list[tuple[bytes, float]]:
        rows = self._zrows(key, rev)
        start, stop = _norm_range(len(rows), start, stop)
        return [(row["member"], row["score"]) for row in rows[start:stop + 1]]

    def zrangebyscore(self, key: bytes, minimum: float, maximum: float, *,
                      rev: bool = False, offset: int = 0,
                      count: int = -1) -> list[tuple[bytes, float]]:
        rows = self.conn.execute(
            "SELECT member, score FROM kv_zset WHERE db=? AND key=? AND score>=? AND score<=? "
            "ORDER BY score DESC, member DESC" if rev else
            "SELECT member, score FROM kv_zset WHERE db=? AND key=? AND score>=? AND score<=? "
            "ORDER BY score ASC, member ASC",
            (self.db, key, minimum, maximum),
        ).fetchall() if self._zset_guard(key) else []
        chunk = rows[offset:] if count < 0 else rows[offset:offset + count]
        return [(row["member"], row["score"]) for row in chunk]

    def zrank(self, key: bytes, member: bytes, rev: bool = False) -> int | None:
        score = self.zscore(key, member)
        if score is None:
            return None
        rows = self._zrows(key, rev)
        for index, row in enumerate(rows):
            if row["member"] == member:
                return index
        return None

    def zrem(self, key: bytes, members: list[bytes]) -> int:
        if not self._zset_guard(key):
            return 0
        removed = 0
        with self.tx():
            for member in members:
                cur = self.conn.execute(
                    "DELETE FROM kv_zset WHERE db=? AND key=? AND member=?",
                    (self.db, key, member),
                )
                removed += cur.rowcount
            if removed:
                self._bump(key)
                self._drop_if_empty_zset(key)
        return removed

    def _drop_if_empty_zset(self, key: bytes) -> None:
        row = self.conn.execute(
            "SELECT 1 FROM kv_zset WHERE db=? AND key=? LIMIT 1", (self.db, key)
        ).fetchone()
        if row is None:
            self._drop(key)

    def zremrangebyrank(self, key: bytes, start: int, stop: int) -> int:
        with self.tx():
            rows = self._zrows(key)
            start, stop = _norm_range(len(rows), start, stop)
            members = [row["member"] for row in rows[start:stop + 1]]
            return self.zrem(key, members) if members else 0

    def zremrangebyscore(self, key: bytes, minimum: float, maximum: float) -> int:
        with self.tx():
            rows = self.conn.execute(
                "SELECT member FROM kv_zset WHERE db=? AND key=? AND score>=? AND score<=?",
                (self.db, key, minimum, maximum),
            ).fetchall() if self._zset_guard(key) else []
            return self.zrem(key, [row["member"] for row in rows]) if rows else 0

    def zpop(self, key: bytes, count: int = 1,
             minimum: bool = True) -> list[tuple[bytes, float]]:
        with self.tx():
            rows = self._zrows(key, rev=not minimum)
            chosen = rows[:max(count, 0)]
            if chosen:
                self.zrem(key, [row["member"] for row in chosen])
            return [(row["member"], row["score"]) for row in chosen]

    def zrandmember(self, key: bytes, count: int = 1) -> list[tuple[bytes, float]]:
        rows = self._zrows(key)
        import random
        if count >= 0:
            random.shuffle(rows)
            return [(row["member"], row["score"]) for row in rows[:count]]
        return [(row["member"], row["score"]) for row in
                (random.choice(rows) for _ in range(-count))] if rows else []

    def zscan(self, key: bytes, cursor: int, pattern: bytes | None = None,
              count: int = 10) -> tuple[int, list[tuple[bytes, float]]]:
        rows = self._zrows(key)
        items = [(row["member"], row["score"]) for row in rows
                 if pattern is None or _glob(pattern, row["member"])]
        chunk = items[cursor:cursor + max(count, 1)]
        nxt = cursor + len(chunk)
        return (0 if nxt >= len(items) else nxt), chunk

    # ------------------------------------------------------------ Stream

    def _stream_guard(self, key: bytes) -> bool:
        row = self._fetch(key)
        if row is None:
            return False
        if row["type"] != "stream":
            raise ReplyError(WRONGTYPE)
        return True

    def _has_groups(self, key: bytes) -> bool:
        return self.conn.execute(
            "SELECT 1 FROM kv_stream_group WHERE db=? AND key=? LIMIT 1", (self.db, key)
        ).fetchone() is not None

    def _last_stream_id(self, key: bytes) -> tuple[int, int]:
        row = self.conn.execute(
            "SELECT ms, seq FROM kv_stream WHERE db=? AND key=? "
            "ORDER BY ms DESC, seq DESC LIMIT 1",
            (self.db, key),
        ).fetchone()
        return (row["ms"], row["seq"]) if row else (0, 0)

    def xadd(self, key: bytes, fields: list[tuple[bytes, bytes]],
             id_spec: bytes = b"*") -> bytes:
        last_ms, last_seq = self._last_stream_id(key)
        if id_spec in (b"*", b""):
            ms = max(now_ms(), last_ms)
            seq = last_seq + 1 if ms == last_ms else 0
        else:
            text = id_spec.decode()
            if text.endswith("-*"):
                ms = int(text[:-2])
                seq = last_seq + 1 if ms == last_ms else 0
            elif "-" in text:
                ms_text, seq_text = text.split("-", 1)
                ms, seq = int(ms_text), int(seq_text)
            else:
                ms, seq = int(text), 0
        if (ms, seq) <= (last_ms, last_seq) and (last_ms, last_seq) != (0, 0):
            raise ReplyError(
                "ERR The ID specified in XADD is equal or smaller than the target stream top item")
        with self.tx():
            self._ensure(key, "stream")
            self.conn.execute(
                "INSERT OR REPLACE INTO kv_stream(db,key,ms,seq,fields) VALUES(?,?,?,?,?)",
                (self.db, key, ms, seq, _pack_pairs(fields)),
            )
            self._bump(key)
        return f"{ms}-{seq}".encode()

    def xlen(self, key: bytes) -> int:
        if not self._stream_guard(key):
            return 0
        return int(self.conn.execute(
            "SELECT count(*) AS n FROM kv_stream WHERE db=? AND key=?", (self.db, key)
        ).fetchone()["n"])

    @staticmethod
    def _parse_stream_id(raw: bytes, default: tuple[int, int]) -> tuple[int, int]:
        if raw in (b"-", b""):
            return default
        if raw == b"+":
            return (2 ** 62, 2 ** 62)
        text = raw.decode()
        if "-" in text:
            ms_text, seq_text = text.split("-", 1)
            return int(ms_text), int(seq_text)
        return int(text), 0

    def xrange(self, key: bytes, start: bytes = b"-", end: bytes = b"+",
               count: int | None = None, rev: bool = False) -> list[tuple[bytes, list[tuple[bytes, bytes]]]]:
        if not self._stream_guard(key):
            return []
        low = self._parse_stream_id(start, (0, 0))
        high = self._parse_stream_id(end, (2 ** 62, 2 ** 62))
        order = "DESC" if rev else "ASC"
        sql = (f"SELECT ms, seq, fields FROM kv_stream WHERE db=? AND key=? "
               f"AND (ms>? OR (ms=? AND seq>=?)) AND (ms<? OR (ms=? AND seq<=?)) "
               f"ORDER BY ms {order}, seq {order}")
        params: list[Any] = [self.db, key, low[0], low[0], low[1], high[0], high[0], high[1]]
        if count is not None and count >= 0:
            sql += " LIMIT ?"
            params.append(count)
        rows = self.conn.execute(sql, params).fetchall()
        return [(f"{row['ms']}-{row['seq']}".encode(), _unpack_pairs(row["fields"]))
                for row in rows]

    def xread(self, requests: list[tuple[bytes, bytes]], count: int | None = None
              ) -> list[tuple[bytes, list[tuple[bytes, list[tuple[bytes, bytes]]]]]]:
        out = []
        for key, raw_id in requests:
            if not self._stream_guard(key):
                continue
            if raw_id == b"$":
                ms, seq = self._last_stream_id(key)
                out.append((key, []))
                continue
            ms, seq = self._parse_stream_id(raw_id, (0, 0))
            rows = self.conn.execute(
                "SELECT ms, seq, fields FROM kv_stream WHERE db=? AND key=? "
                "AND (ms>? OR (ms=? AND seq>?)) ORDER BY ms, seq"
                + (" LIMIT ?" if count else ""),
                (self.db, key, ms, ms, seq, *([count] if count else [])),
            ).fetchall()
            entries = [(f"{row['ms']}-{row['seq']}".encode(), _unpack_pairs(row["fields"]))
                       for row in rows]
            out.append((key, entries))
        return out

    def xdel(self, key: bytes, ids: list[bytes]) -> int:
        if not self._stream_guard(key):
            return 0
        removed = 0
        with self.tx():
            for raw in ids:
                ms, seq = self._parse_stream_id(raw, (0, 0))
                cur = self.conn.execute(
                    "DELETE FROM kv_stream WHERE db=? AND key=? AND ms=? AND seq=?",
                    (self.db, key, ms, seq),
                )
                removed += cur.rowcount
                # 消息被删就不该再留在 PEL：否则 XREADGROUP 会投出空字段幽灵条目
                self.conn.execute(
                    "DELETE FROM kv_stream_pending WHERE db=? AND key=? "
                    "AND id_ms=? AND id_seq=?",
                    (self.db, key, ms, seq),
                )
            if removed:
                self._bump(key)
                self._drop_if_empty_stream(key)
        return removed

    def _drop_if_empty_stream(self, key: bytes) -> None:
        """空流默认删 key；但消费组还存在时保留（组元数据要向客户端可见）。"""
        row = self.conn.execute(
            "SELECT 1 FROM kv_stream WHERE db=? AND key=? LIMIT 1", (self.db, key)
        ).fetchone()
        if row is None and not self._has_groups(key):
            self._drop(key)

    def xtrim(self, key: bytes, maxlen: int) -> int:
        if not self._stream_guard(key):
            return 0
        total = self.xlen(key)
        excess = total - max(maxlen, 0)
        if excess <= 0:
            return 0
        rows = self.conn.execute(
            "SELECT ms, seq FROM kv_stream WHERE db=? AND key=? ORDER BY ms, seq LIMIT ?",
            (self.db, key, excess),
        ).fetchall()
        with self.tx():
            for row in rows:
                self.conn.execute(
                    "DELETE FROM kv_stream WHERE db=? AND key=? AND ms=? AND seq=?",
                    (self.db, key, row["ms"], row["seq"]),
                )
                self.conn.execute(
                    "DELETE FROM kv_stream_pending WHERE db=? AND key=? "
                    "AND id_ms=? AND id_seq=?",
                    (self.db, key, row["ms"], row["seq"]),
                )
            self._bump(key)
            self._drop_if_empty_stream(key)
        return len(rows)

    # ------------------------------------------------------------ Stream 消费组
    #
    # 元数据单独落表：kv_stream_group / kv_stream_consumer / kv_stream_pending。
    # last_delivered_id 存成 b"ms-seq"，与 RESP 形状一致；PEL 行按 (group, consumer)
    # 归属，XDEL / XTRIM 删消息时同步删 PEL，避免投出字段为空的幽灵条目。

    def _group_row(self, key: bytes, group: bytes) -> sqlite3.Row | None:
        return self.conn.execute(
            "SELECT last_delivered_id, entries_read FROM kv_stream_group "
            "WHERE db=? AND key=? AND group_name=?",
            (self.db, key, group),
        ).fetchone()

    def _group_required(self, key: bytes, group: bytes) -> sqlite3.Row:
        """XGROUP 子命令（除 CREATE/DESTROY）的 key + group 存在性检查。"""
        row = self._fetch(key)
        if row is None:
            raise ReplyError(STREAM_GROUP_MISSING_KEY)
        if row["type"] != "stream":
            raise ReplyError(WRONGTYPE)
        grow = self._group_row(key, group)
        if grow is None:
            raise ReplyError(
                f"NOGROUP No such consumer group '{_name(group)}' "
                f"for key name '{_name(key)}'")
        return grow

    @staticmethod
    def _id_bytes(ms: int, seq: int) -> bytes:
        return f"{ms}-{seq}".encode()

    def _id_pair(self, raw: bytes) -> tuple[int, int]:
        return self._parse_stream_id(raw, (0, 0))

    def _group_last_id(self, key: bytes, id_spec: bytes) -> bytes:
        if id_spec == b"$":
            return self._id_bytes(*self._last_stream_id(key))
        return self._id_bytes(*self._id_pair(id_spec))

    def _touch_consumer(self, key: bytes, group: bytes, consumer: bytes) -> None:
        now = now_ms()
        self.conn.execute(
            "INSERT INTO kv_stream_consumer"
            "(db,key,group_name,consumer,seen_time,active_time) VALUES(?,?,?,?,?,?) "
            "ON CONFLICT(db,key,group_name,consumer) DO UPDATE SET "
            "seen_time=excluded.seen_time, active_time=excluded.active_time",
            (self.db, key, group, consumer, now, now),
        )

    def xgroup_create(self, key: bytes, group: bytes, id_spec: bytes,
                      mkstream: bool = False) -> None:
        with self.tx():
            row = self._fetch(key)
            if row is None:
                if not mkstream:
                    raise ReplyError(STREAM_GROUP_MISSING_KEY)
                self._ensure(key, "stream")
            elif row["type"] != "stream":
                raise ReplyError(WRONGTYPE)
            if self._group_row(key, group) is not None:
                raise ReplyError(STREAM_BUSYGROUP)
            self.conn.execute(
                "INSERT INTO kv_stream_group"
                "(db,key,group_name,last_delivered_id,entries_read) VALUES(?,?,?,?,NULL)",
                (self.db, key, group, self._group_last_id(key, id_spec)),
            )

    def xgroup_destroy(self, key: bytes, group: bytes) -> int:
        row = self._fetch(key)
        if row is None:
            raise ReplyError(STREAM_GROUP_MISSING_KEY)
        if row["type"] != "stream":
            raise ReplyError(WRONGTYPE)
        if self._group_row(key, group) is None:
            return 0
        with self.tx():
            self.conn.execute(
                "DELETE FROM kv_stream_group WHERE db=? AND key=? AND group_name=?",
                (self.db, key, group),
            )
            self.conn.execute(
                "DELETE FROM kv_stream_consumer WHERE db=? AND key=? AND group_name=?",
                (self.db, key, group),
            )
            self.conn.execute(
                "DELETE FROM kv_stream_pending WHERE db=? AND key=? AND group_name=?",
                (self.db, key, group),
            )
            self._drop_if_empty_stream(key)
        return 1

    def xgroup_createconsumer(self, key: bytes, group: bytes, consumer: bytes) -> int:
        with self.tx():
            self._group_required(key, group)
            existed = self.conn.execute(
                "SELECT 1 FROM kv_stream_consumer "
                "WHERE db=? AND key=? AND group_name=? AND consumer=?",
                (self.db, key, group, consumer),
            ).fetchone() is not None
            self._touch_consumer(key, group, consumer)
        return 0 if existed else 1

    def xgroup_delconsumer(self, key: bytes, group: bytes, consumer: bytes) -> int:
        with self.tx():
            self._group_required(key, group)
            cur = self.conn.execute(
                "DELETE FROM kv_stream_pending WHERE db=? AND key=? "
                "AND group_name=? AND consumer=?",
                (self.db, key, group, consumer),
            )
            pending = cur.rowcount
            self.conn.execute(
                "DELETE FROM kv_stream_consumer WHERE db=? AND key=? "
                "AND group_name=? AND consumer=?",
                (self.db, key, group, consumer),
            )
        return pending

    def xgroup_setid(self, key: bytes, group: bytes, id_spec: bytes) -> None:
        with self.tx():
            self._group_required(key, group)
            self.conn.execute(
                "UPDATE kv_stream_group SET last_delivered_id=? "
                "WHERE db=? AND key=? AND group_name=?",
                (self._group_last_id(key, id_spec), self.db, key, group),
            )

    def _pel_add(self, key: bytes, group: bytes, consumer: bytes,
                 ident: tuple[int, int], when: int) -> None:
        self.conn.execute(
            "INSERT OR REPLACE INTO kv_stream_pending"
            "(db,key,group_name,consumer,id_ms,id_seq,delivery_time,delivery_count) "
            "VALUES(?,?,?,?,?,?,?,1)",
            (self.db, key, group, consumer, ident[0], ident[1], when),
        )

    def _deliver_new(self, key: bytes, group: bytes, consumer: bytes,
                     grow: sqlite3.Row, count: int | None,
                     noack: bool) -> list[tuple[bytes, list[tuple[bytes, bytes]]]]:
        last_ms, last_seq = self._id_pair(grow["last_delivered_id"])
        sql = ("SELECT ms, seq, fields FROM kv_stream WHERE db=? AND key=? "
               "AND (ms>? OR (ms=? AND seq>?)) ORDER BY ms, seq")
        params: list[Any] = [self.db, key, last_ms, last_ms, last_seq]
        if count is not None:
            sql += " LIMIT ?"
            params.append(max(count, 0))
        rows = self.conn.execute(sql, params).fetchall()
        if not rows:
            return []
        now = now_ms()
        entries = []
        last = (last_ms, last_seq)
        for row in rows:
            ident = (row["ms"], row["seq"])
            last = ident
            entries.append((self._id_bytes(*ident), _unpack_pairs(row["fields"])))
            if not noack:
                self._pel_add(key, group, consumer, ident, now)
        self.conn.execute(
            "UPDATE kv_stream_group SET last_delivered_id=? "
            "WHERE db=? AND key=? AND group_name=?",
            (self._id_bytes(*last), self.db, key, group),
        )
        return entries

    def _replay_pending(self, key: bytes, group: bytes, consumer: bytes,
                        raw_id: bytes, count: int | None
                        ) -> list[tuple[bytes, list[tuple[bytes, bytes]]]]:
        """按具体 id 读该消费者自己的 PEL，并递增 delivery_count。"""
        after_ms, after_seq = self._id_pair(raw_id)
        sql = ("SELECT p.id_ms, p.id_seq, s.fields FROM kv_stream_pending p "
               "LEFT JOIN kv_stream s ON s.db=p.db AND s.key=p.key "
               "AND s.ms=p.id_ms AND s.seq=p.id_seq "
               "WHERE p.db=? AND p.key=? AND p.group_name=? AND p.consumer=? "
               "AND (p.id_ms>? OR (p.id_ms=? AND p.id_seq>?)) "
               "ORDER BY p.id_ms, p.id_seq")
        params: list[Any] = [self.db, key, group, consumer,
                             after_ms, after_ms, after_seq]
        if count is not None:
            sql += " LIMIT ?"
            params.append(max(count, 0))
        rows = self.conn.execute(sql, params).fetchall()
        if not rows:
            return []
        now = now_ms()
        entries = []
        for row in rows:
            ident = (row["id_ms"], row["id_seq"])
            self.conn.execute(
                "UPDATE kv_stream_pending SET delivery_time=?, "
                "delivery_count=delivery_count+1 "
                "WHERE db=? AND key=? AND group_name=? AND consumer=? "
                "AND id_ms=? AND id_seq=?",
                (now, self.db, key, group, consumer, *ident),
            )
            fields = _unpack_pairs(row["fields"]) if row["fields"] is not None else []
            entries.append((self._id_bytes(*ident), fields))
        return entries

    def xreadgroup(self, requests: list[tuple[bytes, bytes]], group: bytes,
                   consumer: bytes, count: int | None = None,
                   noack: bool = False
                   ) -> list[tuple[bytes, list[tuple[bytes, list[tuple[bytes, bytes]]]]]]:
        out = []
        with self.tx():
            for key, raw_id in requests:
                row = self._fetch(key)
                if row is not None and row["type"] != "stream":
                    raise ReplyError(WRONGTYPE)
                if row is None or self._group_row(key, group) is None:
                    raise ReplyError(
                        f"NOGROUP No such key '{_name(key)}' or consumer group "
                        f"'{_name(group)}' in XREADGROUP with GROUP option")
                grow = self._group_row(key, group)
                # Redis 即使没有新消息也会建消费者，这里保持一致
                self._touch_consumer(key, group, consumer)
                if raw_id == b">":
                    entries = self._deliver_new(key, group, consumer, grow, count, noack)
                else:
                    entries = self._replay_pending(key, group, consumer, raw_id, count)
                if entries:
                    out.append((key, entries))
        return out

    def xack(self, key: bytes, group: bytes, ids: list[bytes]) -> int:
        row = self._fetch(key)
        if row is None:
            return 0
        if row["type"] != "stream":
            raise ReplyError(WRONGTYPE)
        if self._group_row(key, group) is None:
            return 0
        removed = 0
        with self.tx():
            for raw in ids:
                ms, seq = self._id_pair(raw)
                cur = self.conn.execute(
                    "DELETE FROM kv_stream_pending WHERE db=? AND key=? "
                    "AND group_name=? AND id_ms=? AND id_seq=?",
                    (self.db, key, group, ms, seq),
                )
                removed += cur.rowcount
        return removed

    def xpending_summary(self, key: bytes, group: bytes):
        """返回 ``(count, min_id|None, max_id|None, [(consumer, count), ...])``。"""
        row = self._fetch(key)
        if row is not None and row["type"] != "stream":
            raise ReplyError(WRONGTYPE)
        if row is None or self._group_row(key, group) is None:
            raise ReplyError(
                f"NOGROUP No such key '{_name(key)}' or consumer group '{_name(group)}'")
        rows = self.conn.execute(
            "SELECT id_ms, id_seq FROM kv_stream_pending WHERE db=? AND key=? "
            "AND group_name=? ORDER BY id_ms, id_seq",
            (self.db, key, group),
        ).fetchall()
        if not rows:
            return 0, None, None, []
        consumers = self.conn.execute(
            "SELECT consumer, count(*) AS n FROM kv_stream_pending "
            "WHERE db=? AND key=? AND group_name=? GROUP BY consumer ORDER BY consumer",
            (self.db, key, group),
        ).fetchall()
        first, last = rows[0], rows[-1]
        return (len(rows),
                self._id_bytes(first["id_ms"], first["id_seq"]),
                self._id_bytes(last["id_ms"], last["id_seq"]),
                [(item["consumer"], int(item["n"])) for item in consumers])

    def stream_group_overview(self, key: bytes) -> list[dict]:
        """控制台只读视图：组 / 消费者 / pending 计数（不暴露 PEL 明细）。"""
        if not self._stream_guard(key):
            return []
        groups = self.conn.execute(
            "SELECT group_name, last_delivered_id FROM kv_stream_group "
            "WHERE db=? AND key=? ORDER BY group_name",
            (self.db, key),
        ).fetchall()
        out = []
        for grow in groups:
            consumers = self.conn.execute(
                "SELECT c.consumer, c.seen_time, c.active_time, "
                "(SELECT count(*) FROM kv_stream_pending p WHERE p.db=c.db AND p.key=c.key "
                " AND p.group_name=c.group_name AND p.consumer=c.consumer) AS pending "
                "FROM kv_stream_consumer c WHERE c.db=? AND c.key=? AND c.group_name=? "
                "ORDER BY c.consumer",
                (self.db, key, grow["group_name"]),
            ).fetchall()
            pending = self.conn.execute(
                "SELECT count(*) AS n FROM kv_stream_pending "
                "WHERE db=? AND key=? AND group_name=?",
                (self.db, key, grow["group_name"]),
            ).fetchone()
            out.append({
                "group": grow["group_name"],
                "last_delivered_id": grow["last_delivered_id"],
                "pending": int(pending["n"]),
                "consumers": [
                    {"consumer": item["consumer"], "pending": int(item["pending"]),
                     "seen_time": int(item["seen_time"]),
                     "active_time": int(item["active_time"])}
                    for item in consumers
                ],
            })
        return out
