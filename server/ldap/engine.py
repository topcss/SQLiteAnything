"""LDAP 的 SQLite 存储引擎：``entries`` 单表 + WAL。

存储约定与其它中间件一致：

- 一个中间件实例 = 一个 SQLite 文件（``<data_dir>/ldap.db``）；
- **写**：进程内 ``threading.RLock`` + ``BEGIN IMMEDIATE`` 串行化，异常回滚；
- **读**：线程局部连接，多线程各用各的 ``sqlite3.Connection``；
- 属性用 JSON 存在 ``attrs`` 列：``{"cn": {"name": "cn", "values": ["Alice"]}}``，
  键是小写属性名，``name`` 保留原始大小写，``values`` 是字符串数组（多值属性）；
- ``dn`` 保留输入的大小写（规范化后的字符串形式），``dn_lower`` 是大小写不敏感
  的规范键（UNIQUE），``parent_dn_lower`` 为由 RDN 推导的父键。

子树搜索目前按前缀 SQL 过滤 + 全量扫描匹配（性能上限见文档第 9 节）。
"""
from __future__ import annotations

import json
import os
import sqlite3
import threading
import time
from contextlib import contextmanager

__all__ = ["LdapEngine"]

_SCHEMA = """
CREATE TABLE IF NOT EXISTS entries (
    dn              TEXT NOT NULL,
    dn_lower        TEXT NOT NULL UNIQUE,
    parent_dn_lower TEXT NOT NULL,
    attrs           TEXT NOT NULL,
    created         REAL NOT NULL,
    updated         REAL NOT NULL
);
CREATE INDEX IF NOT EXISTS idx_entries_parent ON entries(parent_dn_lower);
"""


def _decode_attrs(raw: str) -> dict:
    try:
        data = json.loads(raw)
    except ValueError:
        return {}
    if not isinstance(data, dict):
        return {}
    attrs: dict[str, dict] = {}
    for key, item in data.items():
        if isinstance(item, dict):
            name = str(item.get("name") or key)
            values = [str(v) for v in (item.get("values") or [])]
        else:  # 兼容手写测试数据：直接是值列表
            name = str(key)
            values = [str(v) for v in (item or [])]
        attrs[str(key).lower()] = {"name": name, "values": values}
    return attrs


def _encode_attrs(attrs: dict) -> str:
    payload = {}
    for key, item in attrs.items():
        payload[key] = {"name": item["name"], "values": list(item["values"])}
    return json.dumps(payload, ensure_ascii=False, separators=(",", ":"))


class LdapEngine:
    """单文件 SQLite 上的 LDAP 条目存储。"""

    def __init__(self, path: str) -> None:
        self.path = os.path.abspath(path)
        directory = os.path.dirname(self.path)
        if directory:
            os.makedirs(directory, exist_ok=True)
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
            conn = sqlite3.connect(self.path, timeout=5.0,
                                   isolation_level=None,
                                   check_same_thread=False)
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
            raise sqlite3.ProgrammingError("LDAP 引擎已关闭")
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

    # ------------------------------------------------------------ 行转换

    @staticmethod
    def _row_to_entry(row) -> dict:
        dn, dn_lower, parent, attrs_raw, created, updated = row
        return {
            "dn": dn,
            "dn_lower": dn_lower,
            "parent": parent,
            "attrs": _decode_attrs(attrs_raw),
            "created": created,
            "updated": updated,
        }

    @staticmethod
    def _select(conn, where: str, params: tuple, order: bool = True) -> list[dict]:
        sql = ("SELECT dn, dn_lower, parent_dn_lower, attrs, created, updated "
               f"FROM entries WHERE {where}")
        if order:
            sql += " ORDER BY dn_lower"
        return [LdapEngine._row_to_entry(row)
                for row in conn.execute(sql, params).fetchall()]

    # ------------------------------------------------------------ 查询

    def get(self, dn_lower: str) -> dict | None:
        rows = self._select(self._conn(), "dn_lower=?", (dn_lower,), order=False)
        return rows[0] if rows else None

    def exists(self, dn_lower: str) -> bool:
        row = self._conn().execute(
            "SELECT 1 FROM entries WHERE dn_lower=? LIMIT 1", (dn_lower,)).fetchone()
        return row is not None

    def count_children(self, dn_lower: str) -> int:
        row = self._conn().execute(
            "SELECT COUNT(*) FROM entries WHERE parent_dn_lower=?",
            (dn_lower,)).fetchone()
        return int(row[0] if row else 0)

    def search_scope(self, base_lower: str, scope: int) -> list[dict]:
        """按 scope 返回候选条目（0=base，1=one，2=sub）；不含虚拟 Root DSE。"""
        conn = self._conn()
        if scope == 0:
            return self._select(conn, "dn_lower=?", (base_lower,))
        if scope == 1:
            return self._select(conn, "parent_dn_lower=?", (base_lower,))
        # subtree：base 本身 + 以 ",base" 结尾的所有后代（UTF-8 字符串后缀匹配，
        # 避免 SQLite LIKE 对 %/_ 与 ASCII 大小写折叠的坑）
        if base_lower == "":
            return self._select(conn, "1=1", ())
        suffix = "," + base_lower
        return self._select(
            conn,
            "dn_lower=? OR (length(dn_lower) > length(?) "
            "AND substr(dn_lower, -length(?)) = ?)",
            (base_lower, suffix, suffix, suffix),
        )

    def list_all(self, limit: int = 0) -> list[dict]:
        conn = self._conn()
        if limit and limit > 0:
            rows = conn.execute(
                "SELECT dn, dn_lower, parent_dn_lower, attrs, created, updated "
                "FROM entries ORDER BY dn_lower LIMIT ?", (int(limit),)).fetchall()
            return [self._row_to_entry(row) for row in rows]
        return self._select(conn, "1=1", ())

    def stats(self) -> dict:
        conn = self._conn()
        count = int(conn.execute("SELECT COUNT(*) FROM entries").fetchone()[0])
        size = 0
        try:
            size = os.path.getsize(self.path)
        except OSError:
            pass
        return {"entries": count, "bytes": size}

    # ------------------------------------------------------------ 写入

    def add(self, dn: str, dn_lower: str, parent_lower: str, attrs: dict) -> None:
        now = time.time()
        with self._write() as conn:
            try:
                conn.execute(
                    "INSERT INTO entries(dn, dn_lower, parent_dn_lower, attrs, "
                    "created, updated) VALUES(?,?,?,?,?,?)",
                    (dn, dn_lower, parent_lower, _encode_attrs(attrs), now, now),
                )
            except sqlite3.IntegrityError as exc:
                raise KeyError(dn_lower) from exc

    def delete(self, dn_lower: str) -> bool:
        with self._write() as conn:
            cursor = conn.execute("DELETE FROM entries WHERE dn_lower=?", (dn_lower,))
            return cursor.rowcount > 0

    def update_attrs(self, dn_lower: str, attrs: dict) -> bool:
        with self._write() as conn:
            cursor = conn.execute(
                "UPDATE entries SET attrs=?, updated=? WHERE dn_lower=?",
                (_encode_attrs(attrs), time.time(), dn_lower))
            return cursor.rowcount > 0

    def rename(self, old_lower: str, new_dn: str, new_lower: str,
               new_parent_lower: str, new_attrs: dict,
               replacements: list[tuple[str, str, str, str, dict]]) -> bool:
        """在一个事务里更新条目本身 + 所有后代条目。

        ``replacements`` 是 ``(old_dn_lower, new_dn, new_dn_lower,
        new_parent_lower, attrs)`` 列表，由调用方（core）按相对 RDN 算好；
        这里只负责原子写回，避免引擎反向依赖 DN 解析。
        """
        now = time.time()
        with self._write() as conn:
            cursor = conn.execute(
                "UPDATE entries SET dn=?, dn_lower=?, parent_dn_lower=?, attrs=?, "
                "updated=? WHERE dn_lower=?",
                (new_dn, new_lower, new_parent_lower, _encode_attrs(new_attrs),
                 now, old_lower))
            if cursor.rowcount == 0:
                return False
            for old_desc, dn, key, parent, attrs in replacements:
                conn.execute(
                    "UPDATE entries SET dn=?, dn_lower=?, parent_dn_lower=?, "
                    "attrs=?, updated=? WHERE dn_lower=?",
                    (dn, key, parent, _encode_attrs(attrs), now, old_desc))
            return True

    def update_display_dn(self, dn_lower: str, new_dn: str, new_lower: str,
                          attrs: dict) -> None:
        """DN 规范键不变、只改显示大小写/属性值（例如只改 RDN 值的大小写）。"""
        with self._write() as conn:
            conn.execute(
                "UPDATE entries SET dn=?, dn_lower=?, attrs=?, updated=? "
                "WHERE dn_lower=?",
                (new_dn, new_lower, _encode_attrs(attrs), time.time(), dn_lower))
