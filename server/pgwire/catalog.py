"""pg_catalog 最小兼容：虚拟目录表 + 目录函数（按连接注册）。

SQLite 没有系统目录，这里在**每条 PG 连接**的 ``sqlite3`` 连接上：

- 用 ``CREATE TEMP VIEW`` 建 ``pg_database`` / ``pg_attribute`` /
  ``pg_description`` / ``pg_attrdef``（TEMP 只在当前连接可见，不污染主库，
  控制台与其它连接看不到）；``pg_database`` 的 ``datname`` 取会话的 database 名；
- 用 ``conn.create_function()`` 注册目录函数（``pg_table_is_visible``、
  ``has_schema_privilege``、``format_type``、``obj_description`` 等），
  所以它们可以带列参数，在简单查询 / 扩展查询 / JOIN 里都能用；
- ``TABLE_COLUMNS`` 给 ``sql.py`` 的类型推断提供目录表的静态列类型
  （SQLite 视图的 ``PRAGMA table_info`` 报不出精确类型）。

语义是「够 dbx/psql 展开目录用」的最小实现：没有注释（description 恒 NULL）、
没有 ACL（权限函数恒 true）、``pg_total_relation_size`` 恒 0，详见
``docs/pgwire.md`` 第 5 节。
"""
from __future__ import annotations

from . import types

__all__ = ["TABLE_COLUMNS", "init_session"]


def _col(oid: int, typmod: int = -1) -> tuple[int, int, int]:
    return oid, types.size_of(oid), typmod


#: 目录虚拟表的静态列类型：表名 → [(列名, (oid, typlen, typmod)), ...]
TABLE_COLUMNS: dict[str, list[tuple[str, tuple[int, int, int]]]] = {
    "pg_database": [
        ("oid", _col(types.OID)),
        ("datname", _col(types.NAME)),
        ("datdba", _col(types.OID)),
        ("encoding", _col(types.INT4)),
        ("datlocprovider", _col(types.CHAR)),
        ("datcollate", _col(types.TEXT)),
        ("datctype", _col(types.TEXT)),
        ("datistemplate", _col(types.BOOL)),
        ("datallowconn", _col(types.BOOL)),
        ("datconnlimit", _col(types.INT4)),
        ("datfrozenxid", _col(types.OID)),
        ("datminmxid", _col(types.OID)),
        ("dattablespace", _col(types.OID)),
        ("datacl", _col(types.TEXT)),
    ],
    "pg_attribute": [
        ("attrelid", _col(types.OID)),
        ("attname", _col(types.NAME)),
        ("atttypid", _col(types.OID)),
        ("attstattarget", _col(types.INT4)),
        ("attlen", _col(types.INT2)),
        ("attnum", _col(types.INT2)),
        ("attndims", _col(types.INT4)),
        ("attcacheoff", _col(types.INT4)),
        ("atttypmod", _col(types.INT4)),
        ("attbyval", _col(types.BOOL)),
        ("attalign", _col(types.CHAR)),
        ("attstorage", _col(types.CHAR)),
        ("attcompression", _col(types.CHAR)),
        ("attnotnull", _col(types.BOOL)),
        ("atthasdef", _col(types.BOOL)),
        ("atthasmissing", _col(types.BOOL)),
        ("attidentity", _col(types.CHAR)),
        ("attgenerated", _col(types.CHAR)),
        ("attisdropped", _col(types.BOOL)),
        ("attislocal", _col(types.BOOL)),
        ("attinhcount", _col(types.INT4)),
        ("attcollation", _col(types.OID)),
        ("attacl", _col(types.TEXT)),
        ("attoptions", _col(types.TEXT)),
        ("attfdwoptions", _col(types.TEXT)),
        ("attmissingval", _col(types.TEXT)),
    ],
    "pg_attrdef": [
        ("oid", _col(types.OID)),
        ("adrelid", _col(types.OID)),
        ("adnum", _col(types.INT2)),
        ("adbin", _col(types.TEXT)),
    ],
    "pg_description": [
        ("objoid", _col(types.OID)),
        ("classoid", _col(types.OID)),
        ("objsubid", _col(types.INT4)),
        ("description", _col(types.TEXT)),
    ],
    "pg_class": [
        ("oid", _col(types.OID)),
        ("relname", _col(types.NAME)),
        ("relnamespace", _col(types.OID)),
        ("relkind", _col(types.CHAR)),
        ("reltuples", _col(types.FLOAT4)),
        ("relpages", _col(types.INT4)),
    ],
    "pg_namespace": [
        ("oid", _col(types.OID)),
        ("nspname", _col(types.NAME)),
    ],
}


def table_columns(name: str) -> list[tuple[str, tuple[int, int, int]]] | None:
    """目录表的静态列类型；不是目录表回 ``None``。"""
    key = str(name).strip().strip('"').lower()
    if key.startswith("pg_catalog."):
        key = key[len("pg_catalog."):].strip('"')
    return TABLE_COLUMNS.get(key)


# ---------------------------------------------------------------- 目录函数


def _pg_bool(value):
    """``__pgwire_bool(x)``：文本/数字 → 1/0，认不出回 NULL。"""
    if value is None:
        return None
    if isinstance(value, str):
        parsed = types.parse_bool_text(value)
        return None if parsed is None else (1 if parsed else 0)
    return 1 if value else 0


def _pg_table_is_visible(oid):
    """所有用户表/视图都在 search_path 可见：非 NULL → true，NULL → NULL。"""
    return None if oid is None else 1


def _pg_privilege(*args):
    """``has_*_privilege``：本模块没有 ACL，非 NULL 参数恒 true（任一 NULL 回 NULL）。"""
    if not args or any(arg is None for arg in args):
        return None
    return 1


def _pg_null(*_args):
    """``obj_description``/``col_description``/``shobj_description``：没有注释。"""
    return None


def _pg_format_type(*args):
    if not args or args[0] is None:
        return None
    typmod = args[1] if len(args) > 1 and args[1] is not None else -1
    return types.format_type_name(args[0], typmod)


def _pg_total_relation_size(oid):
    """SQLite 不按表统计占用：非 NULL 回 0（bigint），不报 42883。"""
    return None if oid is None else 0


def _pg_encoding_to_char(encoding):
    if encoding is None:
        return None
    try:
        value = int(encoding)
    except (TypeError, ValueError):
        return "UTF8"
    return {0: "SQL_ASCII", 6: "UTF8"}.get(value, "UTF8")


def _pg_get_expr(*args):
    """``pg_get_expr(adbin, adrelid)``：pg_attrdef 里存的就是 SQLite 默认值原文。"""
    if not args or args[0] is None:
        return None
    return str(args[0])


def _array_literal(names: list[str]) -> str:
    items: list[str] = []
    for name in names:
        if (not name or any(ch in name for ch in ',{}" \\')
                or name != name.lower()):
            items.append('"' + name.replace("\\", "\\\\").replace('"', '\\"') + '"')
        else:
            items.append(name)
    return "{" + ",".join(items) + "}"


def _current_schemas(session, include_implicit):
    """``current_schemas(include_implicit)``：按 search_path 返回存在的模式。

    返回 PG 文本数组的字面量（如 ``{pg_catalog,public}``）而不是真数组类型，
    见 ``docs/pgwire.md`` 第 5.2 节。
    """
    if include_implicit is None:
        return None
    names: list[str] = []
    custom = session.schema_names()
    for raw in session.search_path_parts():
        name = session.user if raw == "$user" else raw
        if name in ("pg_catalog", "public") or name in custom:
            if name not in names:
                names.append(name)
    if include_implicit and "pg_catalog" not in names:
        names.insert(0, "pg_catalog")
    return _array_literal(names)


def _register_functions(conn, session) -> None:
    conn.create_function(
        "__pgwire_type_oid", 1,
        lambda decl: types.decl_to_type(decl or "")[0], deterministic=True)
    conn.create_function(
        "__pgwire_type_typmod", 1,
        lambda decl: types.decl_to_type(decl or "")[2], deterministic=True)
    conn.create_function(
        "__pgwire_type_len", 1,
        lambda decl: types.decl_to_type(str(decl or ""))[1], deterministic=True)
    conn.create_function("__pgwire_bool", 1, _pg_bool, deterministic=True)
    conn.create_function("pg_table_is_visible", 1, _pg_table_is_visible,
                         deterministic=True)
    conn.create_function("pg_encoding_to_char", 1, _pg_encoding_to_char,
                         deterministic=True)
    conn.create_function("format_type", -1, _pg_format_type, deterministic=True)
    conn.create_function("pg_total_relation_size", 1, _pg_total_relation_size,
                         deterministic=True)
    conn.create_function("current_schemas", 1,
                         lambda include: _current_schemas(session, include))
    conn.create_function("obj_description", -1, _pg_null)
    conn.create_function("col_description", -1, _pg_null)
    conn.create_function("shobj_description", -1, _pg_null)
    conn.create_function("pg_get_expr", -1, _pg_get_expr)
    for name in ("has_schema_privilege", "has_table_privilege",
                 "has_database_privilege", "has_sequence_privilege"):
        conn.create_function(name, -1, _pg_privilege)


# ---------------------------------------------------------------- 目录视图

_ATTRIBUTE_VIEW = """
CREATE TEMP VIEW pg_attribute AS
SELECT m.rowid AS attrelid,
       p.name AS attname,
       __pgwire_type_oid(p.type) AS atttypid,
       -1 AS attstattarget,
       __pgwire_type_len(p.type) AS attlen,
       p.cid + 1 AS attnum,
       0 AS attndims,
       -1 AS attcacheoff,
       __pgwire_type_typmod(p.type) AS atttypmod,
       0 AS attbyval,
       'i' AS attalign,
       'p' AS attstorage,
       '' AS attcompression,
       p."notnull" AS attnotnull,
       (p.dflt_value IS NOT NULL) AS atthasdef,
       0 AS atthasmissing,
       '' AS attidentity,
       '' AS attgenerated,
       0 AS attisdropped,
       1 AS attislocal,
       0 AS attinhcount,
       0 AS attcollation,
       NULL AS attacl,
       NULL AS attoptions,
       NULL AS attfdwoptions,
       NULL AS attmissingval
FROM sqlite_master AS m
JOIN pragma_table_info(m.name) AS p
WHERE m.type IN ('table', 'view')
  AND m.name NOT LIKE 'sqlite_%'
  AND substr(m.name, 1, 8) <> '_pgwire_'
"""

_ATTRDEF_VIEW = """
CREATE TEMP VIEW pg_attrdef AS
SELECT m.rowid * 1000 + p.cid AS oid,
       m.rowid AS adrelid,
       p.cid + 1 AS adnum,
       p.dflt_value AS adbin
FROM sqlite_master AS m
JOIN pragma_table_info(m.name) AS p
WHERE m.type IN ('table', 'view')
  AND p.dflt_value IS NOT NULL
  AND m.name NOT LIKE 'sqlite_%'
  AND substr(m.name, 1, 8) <> '_pgwire_'
"""

_DESCRIPTION_VIEW = (
    "CREATE TEMP VIEW pg_description AS SELECT "
    "NULL AS objoid, NULL AS classoid, NULL AS objsubid, NULL AS description "
    "WHERE 0"
)


def _create_views(conn, session) -> None:
    database = str(session.database).replace("'", "''")
    conn.execute(
        "CREATE TEMP VIEW pg_database AS SELECT "
        f"16384 AS oid, '{database}' AS datname, 10 AS datdba, 6 AS encoding, "
        "'c' AS datlocprovider, 'C' AS datcollate, 'C' AS datctype, "
        "0 AS datistemplate, 1 AS datallowconn, -1 AS datconnlimit, "
        "726 AS datfrozenxid, 1 AS datminmxid, 1663 AS dattablespace, "
        "NULL AS datacl")
    conn.execute(_ATTRIBUTE_VIEW)
    conn.execute(_ATTRDEF_VIEW)
    conn.execute(_DESCRIPTION_VIEW)


def init_session(conn, session) -> None:
    """在会话的 sqlite3 连接上注册目录函数并建 TEMP 目录视图。"""
    _register_functions(conn, session)
    _create_views(conn, session)
