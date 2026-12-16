"""pg_catalog 目录兼容：pg_database / pg_attribute、``::`` 转换与目录函数。

对照 dbx（t8y2/dbx）连 PostgreSQL 时报的缺口：

- ``SELECT datname FROM pg_database WHERE datallowconn=true`` → 42P01；
- ``current_setting('server_version_num')::int`` / ``::regclass`` → 0A000；
- ``pg_attribute`` 缺失 → 42P01；
- ``pg_table_is_visible`` / ``has_schema_privilege`` / ``obj_description`` /
  ``col_description`` / ``format_type`` / ``current_schemas`` /
  ``pg_total_relation_size`` / ``pg_encoding_to_char`` → 42883。
"""
from __future__ import annotations

import sqlite3
import unittest

from server.pgwire import catalog, types
from server.pgwire.sql import PgError, Session, normalize_casts
from .helper import PgTestServer


class CastUnitTest(unittest.TestCase):
    """``normalize_casts`` 的 ``::`` 翻译（纯字符串层单测）。"""

    def test_basic_casts(self) -> None:
        cases = {
            "SELECT 1::text": "SELECT CAST(1 AS TEXT)",
            "SELECT id::text FROM t": "SELECT CAST(id AS TEXT) FROM t",
            "SELECT (a + b)::numeric": "SELECT CAST((a + b) AS NUMERIC)",
            "SELECT count(*)::text FROM t": "SELECT CAST(count(*) AS TEXT) FROM t",
            "SELECT $1::int": "SELECT CAST($1 AS INTEGER)",
            "SELECT 1::pg_catalog.text": "SELECT CAST(1 AS TEXT)",
            "SELECT 'x'::pg_catalog.text[]": "SELECT CAST('x' AS TEXT)",
            "SELECT x::int + 1 FROM t": "SELECT CAST(x AS INTEGER) + 1 FROM t",
            "SELECT 'a'::varchar(10)": "SELECT CAST('a' AS TEXT)",
            "SELECT '3.5'::numeric": "SELECT CAST('3.5' AS NUMERIC)",
        }
        for sql, expected in cases.items():
            with self.subTest(sql=sql):
                self.assertEqual(normalize_casts(sql), expected)

    def test_literal_folding(self) -> None:
        cases = {
            "SELECT '42'::int": "SELECT 42",
            "SELECT '42'::bigint": "SELECT 42",
            "SELECT 't'::bool": "SELECT TRUE",
            "SELECT 'false'::boolean": "SELECT FALSE",
            "SELECT true::text": "SELECT 'true'",
            "SELECT NULL::int": "SELECT NULL",
        }
        for sql, expected in cases.items():
            with self.subTest(sql=sql):
                self.assertEqual(normalize_casts(sql), expected)

    def test_chained_casts_and_regclass(self) -> None:
        self.assertEqual(normalize_casts("SELECT oid::regclass::text"),
                         "SELECT CAST(oid AS TEXT)")
        self.assertEqual(normalize_casts("SELECT 'pg_class'::regclass"),
                         "SELECT 'pg_class'")
        self.assertEqual(normalize_casts("SELECT 'pg_class'::regclass::text"),
                         "SELECT CAST('pg_class' AS TEXT)")

    def test_invalid_integer_literal_raises_22p02(self) -> None:
        with self.assertRaises(PgError) as ctx:
            normalize_casts("SELECT 'abc'::int")
        self.assertEqual(ctx.exception.code, "22P02")

    def test_invalid_bool_literal_raises_22p02(self) -> None:
        with self.assertRaises(PgError) as ctx:
            normalize_casts("SELECT 'maybe'::bool")
        self.assertEqual(ctx.exception.code, "22P02")

    def test_strings_and_comments_are_not_touched(self) -> None:
        self.assertEqual(normalize_casts("SELECT 'a::int' AS s"),
                         "SELECT 'a::int' AS s")
        self.assertEqual(normalize_casts("SELECT 1 -- x::int\n"),
                         "SELECT 1 -- x::int\n")
        self.assertEqual(normalize_casts(
            "SELECT id::text FROM t WHERE v = 'b::c'"),
            "SELECT CAST(id AS TEXT) FROM t WHERE v = 'b::c'")


class CatalogSchemaUnitTest(unittest.TestCase):
    def test_view_columns_match_declared_catalog_schema(self) -> None:
        """TEMP 视图的实际列必须与 catalog.TABLE_COLUMNS（类型推断口径）一致。"""
        conn = sqlite3.connect(":memory:", isolation_level=None)
        Session(conn, user="postgres", database="postgres", backend_pid=1)
        for name in ("pg_database", "pg_attribute", "pg_attrdef", "pg_description"):
            with self.subTest(name=name):
                actual = [row[1] for row in
                          conn.execute(f"PRAGMA table_info({name})")]
                expected = [column[0] for column in catalog.TABLE_COLUMNS[name]]
                self.assertEqual(actual, expected)


class FormatTypeUnitTest(unittest.TestCase):
    def test_format_type_names_and_typmod(self) -> None:
        self.assertEqual(types.format_type_name(23, -1), "integer")
        self.assertEqual(types.format_type_name(20, -1), "bigint")
        self.assertEqual(types.format_type_name(21, -1), "smallint")
        self.assertEqual(types.format_type_name(16, -1), "boolean")
        self.assertEqual(types.format_type_name(701, -1), "double precision")
        self.assertEqual(types.format_type_name(700, -1), "real")
        self.assertEqual(types.format_type_name(25, -1), "text")
        self.assertEqual(types.format_type_name(1043, 24), "character varying(20)")
        self.assertEqual(types.format_type_name(1043, -1), "character varying")
        self.assertEqual(types.format_type_name(1700, 655366), "numeric(10,2)")
        self.assertEqual(types.format_type_name(1114, 3),
                         "timestamp(3) without time zone")
        self.assertIsNone(types.format_type_name(99999, -1))


class CatalogBase(unittest.TestCase):
    def setUp(self) -> None:
        self.server = PgTestServer()
        self.client = self.server.connect()

    def tearDown(self) -> None:
        self.client.terminate()
        self.server.stop()

    def q(self, sql: str):
        reply = self.client.query(sql)
        self.assertEqual(reply.errors, [], f"{sql} 报错：{reply.errors}")
        return reply


class PgDatabaseTest(CatalogBase):
    def test_dbx_list_databases_query(self) -> None:
        """dbx list_databases_sql：SELECT datname ... WHERE datallowconn = true。"""
        reply = self.q(
            "SELECT datname FROM pg_database WHERE datallowconn = true "
            "ORDER BY datname")
        self.assertEqual(reply.texts(), [["postgres"]])
        self.assertEqual(reply.columns[0].oid, types.NAME)
        reply = self.q(
            "SELECT datname FROM pg_catalog.pg_database WHERE datallowconn=true")
        self.assertEqual(reply.first_text(), "postgres")

    def test_pg_database_columns_and_values(self) -> None:
        reply = self.q(
            "SELECT oid, datname, encoding, datallowconn, datistemplate, "
            "datconnlimit, datacl, pg_catalog.pg_encoding_to_char(encoding) "
            "AS default_charset FROM pg_database")
        self.assertEqual(
            [column.oid for column in reply.columns[:5]],
            [types.OID, types.NAME, types.INT4, types.BOOL, types.BOOL])
        self.assertEqual(reply.texts()[0][:7],
                         ["16384", "postgres", "6", "t", "f", "-1", None])
        self.assertEqual(reply.texts()[0][7], "UTF8")

    def test_pg_database_follows_client_database_name(self) -> None:
        other = self.server.connect(database="tenant_a")
        try:
            reply = other.query(
                "SELECT datname, current_database() FROM pg_database")
            self.assertEqual(reply.errors, [])
            self.assertEqual(reply.texts(), [["tenant_a", "tenant_a"]])
        finally:
            other.terminate()
        # 原会话不受影响
        self.assertEqual(
            self.q("SELECT datname FROM pg_database").first_text(), "postgres")


class PgAttributeTest(CatalogBase):
    TABLE = ("demo", "CREATE TABLE demo("
                     "id INTEGER PRIMARY KEY, "
                     "name VARCHAR(20) NOT NULL DEFAULT 'x', "
                     "price NUMERIC(10,2), "
                     "note TEXT)")

    def setUp(self) -> None:
        super().setUp()
        self.q(self.TABLE[1])

    def test_dbx_columns_query(self) -> None:
        reply = self.q(
            "SELECT a.attname, "
            "pg_catalog.format_type(a.atttypid, a.atttypmod) AS data_type, "
            "NOT a.attnotnull AS is_nullable, "
            "a.atthasdef, a.attnum, a.attisdropped "
            "FROM pg_catalog.pg_attribute a "
            "JOIN pg_catalog.pg_class c ON c.oid = a.attrelid "
            "JOIN pg_catalog.pg_namespace n ON n.oid = c.relnamespace "
            "WHERE n.nspname = 'public' AND c.relname = 'demo' "
            "AND a.attnum > 0 AND NOT a.attisdropped "
            "ORDER BY a.attnum")
        self.assertEqual(reply.texts(), [
            ["id", "integer", "t", "f", "1", "f"],
            ["name", "character varying(20)", "f", "t", "2", "f"],
            ["price", "numeric(10,2)", "t", "f", "3", "f"],
            ["note", "text", "t", "f", "4", "f"],
        ])
        oids = {column.name: column.oid for column in reply.columns}
        self.assertEqual(oids["attname"], types.NAME)
        self.assertEqual(oids["data_type"], types.TEXT)
        self.assertEqual(oids["is_nullable"], types.BOOL)
        self.assertEqual(oids["atthasdef"], types.BOOL)
        self.assertEqual(oids["attnum"], types.INT2)
        self.assertEqual(oids["attisdropped"], types.BOOL)

    def test_attribute_type_oids_and_typmod(self) -> None:
        reply = self.q(
            "SELECT a.attname, a.attrelid, a.atttypid, a.atttypmod, a.attlen, "
            "c.oid AS reloid "
            "FROM pg_attribute a JOIN pg_class c ON c.oid = a.attrelid "
            "WHERE c.relname = 'demo' AND a.attnum > 0 ORDER BY a.attnum")
        rows = {row[0]: row[1:] for row in reply.texts()}
        for name in ("id", "name", "price", "note"):
            self.assertEqual(rows[name][0], rows[name][-1])  # attrelid == c.oid
        self.assertEqual(rows["id"][1:4], ["23", "-1", "4"])
        self.assertEqual(rows["name"][1:4], ["1043", "24", "-1"])
        self.assertEqual(rows["price"][1:4], ["1700", "655366", "-1"])
        self.assertEqual(rows["note"][1:4], ["25", "-1", "-1"])
        oids = {column.name: column.oid for column in reply.columns}
        self.assertEqual(oids["attrelid"], types.OID)
        self.assertEqual(oids["atttypid"], types.OID)
        self.assertEqual(oids["atttypmod"], types.INT4)
        self.assertEqual(oids["attlen"], types.INT2)

    def test_wildcard_columns_and_live_ddl(self) -> None:
        self.q("CREATE TABLE later(a INTEGER, b TEXT)")
        reply = self.q(
            "SELECT * FROM pg_attribute a JOIN pg_class c "
            "ON c.oid = a.attrelid WHERE c.relname = 'later'")
        names = [column.name for column in reply.columns]
        for expected in ("attrelid", "attname", "atttypid", "atttypmod",
                         "attnum", "attnotnull", "atthasdef", "attisdropped"):
            self.assertIn(expected, names)
        self.assertEqual([row[names.index("attname")] for row in reply.texts()],
                         ["a", "b"])
        self.q("DROP TABLE later")
        gone = self.q(
            "SELECT count(*) FROM pg_attribute a JOIN pg_class c "
            "ON c.oid = a.attrelid WHERE c.relname = 'later'")
        self.assertEqual(gone.first_text(), "0")

    def test_dbx_completion_columns_prepared(self) -> None:
        """dbx postgres_completion_columns_sql（预处理 + 参数）。"""
        self.client.parse(
            "",
            "SELECT a.attname, pg_catalog.format_type(a.atttypid, a.atttypmod), "
            "col_description(c.oid, a.attnum) "
            "FROM pg_catalog.pg_attribute a "
            "JOIN pg_catalog.pg_class c ON c.oid = a.attrelid "
            "JOIN pg_catalog.pg_namespace n ON n.oid = c.relnamespace "
            "WHERE n.nspname = $1 AND c.relname = $2 AND a.attnum > 0 "
            "AND NOT a.attisdropped ORDER BY a.attnum",
            [types.TEXT, types.TEXT])
        self.client.bind("", "", [b"public", b"demo"])
        self.client.describe("P", "")
        self.client.execute("", 0)
        self.client.sync()
        reply = self.client.collect()
        self.assertEqual(reply.errors, [], reply.errors)
        self.assertEqual(reply.texts(), [
            ["id", "integer", None],
            ["name", "character varying(20)", None],
            ["price", "numeric(10,2)", None],
            ["note", "text", None],
        ])


class PgDescriptionAndAttrdefTest(CatalogBase):
    def test_pg_description_is_empty_but_queryable(self) -> None:
        reply = self.q(
            "SELECT objoid, classoid, objsubid, description FROM pg_description")
        self.assertEqual(reply.rows, [])
        self.assertEqual([column.oid for column in reply.columns],
                         [types.OID, types.OID, types.INT4, types.TEXT])
        sub = self.q(
            "SELECT (SELECT d.description FROM pg_catalog.pg_description d "
            "WHERE d.classoid = 'pg_catalog.pg_class'::pg_catalog.regclass "
            "AND d.objoid = c.oid AND d.objsubid = 1) AS column_comment "
            "FROM pg_catalog.pg_class c WHERE c.relname = 'pg_class'")
        self.assertEqual(sub.errors, [])

    def test_pg_attrdef_exposes_sqlite_defaults(self) -> None:
        self.q("CREATE TABLE demo(id INTEGER PRIMARY KEY, "
               "name VARCHAR(20) NOT NULL DEFAULT 'x', note TEXT)")
        reply = self.q(
            "SELECT a.attname, ad.adnum, ad.adbin, "
            "pg_catalog.pg_get_expr(ad.adbin, ad.adrelid) AS expr "
            "FROM pg_attrdef ad "
            "JOIN pg_attribute a ON a.attrelid = ad.adrelid "
            "AND a.attnum = ad.adnum ORDER BY ad.adnum")
        self.assertEqual(len(reply.texts()), 1)
        row = reply.texts()[0]
        self.assertEqual(row[0], "name")
        self.assertEqual(row[1], "2")
        self.assertIn("x", row[2])
        self.assertEqual(row[3], row[2])
        oids = {column.name: column.oid for column in reply.columns}
        self.assertEqual(oids["adnum"], types.INT2)
        self.assertEqual(oids["adbin"], types.TEXT)


class CastProtocolTest(CatalogBase):
    def test_literal_casts_and_type_inference(self) -> None:
        reply = self.q(
            "SELECT 1::text AS a, '42'::int AS b, '42'::int4 AS c, "
            "'42'::bigint AS d, '42'::int8 AS e")
        self.assertEqual(reply.texts(), [["1", "42", "42", "42", "42"]])
        self.assertEqual([column.oid for column in reply.columns],
                         [types.TEXT, types.INT4, types.INT4, types.INT8,
                          types.INT8])

        numeric = self.q("SELECT '3.14'::numeric AS n")
        self.assertEqual(numeric.first_text(), "3.14")
        self.assertEqual(numeric.columns[0].oid, types.NUMERIC)

        varchar = self.q("SELECT 'hello'::varchar(10) AS v")
        self.assertEqual(varchar.first_text(), "hello")
        self.assertEqual(varchar.columns[0].oid, types.VARCHAR)
        self.assertEqual(varchar.columns[0].typmod, 14)

        flags = self.q(
            "SELECT 'true'::bool AS t1, 'false'::bool AS f1, "
            "true::text AS t2, NULL::int AS n")
        self.assertEqual(flags.texts(), [["t", "f", "true", None]])
        self.assertEqual([column.oid for column in flags.columns],
                         [types.BOOL, types.BOOL, types.TEXT, types.INT4])

        temporal = self.q(
            "SELECT '2024-01-02 03:04:05'::timestamp AS ts, "
            "'2024-01-02'::date AS d")
        self.assertEqual(temporal.texts(),
                         [["2024-01-02 03:04:05", "2024-01-02"]])
        self.assertEqual([column.oid for column in temporal.columns],
                         [types.TIMESTAMP, types.DATE])

    def test_current_setting_cast_is_int(self) -> None:
        reply = self.q("SELECT current_setting('server_version_num')::int AS n")
        self.assertEqual(reply.first_text(), "160002")
        self.assertEqual(reply.columns[0].oid, types.INT4)

    def test_cast_on_columns_and_where(self) -> None:
        self.q("CREATE TABLE demo(id INTEGER PRIMARY KEY, v TEXT)")
        self.q("INSERT INTO demo VALUES (5, 'x')")
        self.assertEqual(self.q("SELECT id::text AS sid FROM demo").texts(),
                         [["5"]])
        self.assertEqual(
            self.q("SELECT id FROM demo WHERE id = '5'::int").texts(), [["5"]])
        self.assertEqual(
            self.q("SELECT id::text || '-x' AS label FROM demo").first_text(),
            "5-x")
        count = self.q("SELECT count(*)::int AS n FROM demo")
        self.assertEqual(count.first_text(), "1")
        self.assertEqual(count.columns[0].oid, types.INT4)
        chained = self.q("SELECT 1::text::varchar(3) AS c")
        self.assertEqual(chained.first_text(), "1")
        self.assertEqual(chained.columns[0].oid, types.VARCHAR)
        self.assertEqual(chained.columns[0].typmod, 7)

    def test_cast_in_extended_query_with_params(self) -> None:
        self.client.parse("", "SELECT $1::int + 1 AS n")
        self.client.describe("S", "")
        self.client.bind("", "", [b"41"])
        self.client.describe("P", "")
        self.client.execute("", 0)
        self.client.sync()
        reply = self.client.collect()
        self.assertEqual(reply.errors, [], reply.errors)
        self.assertEqual(reply.parameter_oids, [types.INT4])
        self.assertEqual(reply.texts(), [["42"]])
        self.assertEqual(reply.columns[0].oid, types.INT4)

        self.client.parse("s2", "SELECT $1::text AS v", [types.TEXT])
        self.client.bind("p2", "s2", [b"abc"])
        self.client.describe("P", "p2")
        self.client.execute("p2", 0)
        self.client.sync()
        second = self.client.collect()
        self.assertEqual(second.errors, [], second.errors)
        self.assertEqual(second.texts(), [["abc"]])
        self.assertEqual(second.columns[0].oid, types.TEXT)

    def test_regclass_minimal_and_type_qualified(self) -> None:
        reply = self.q(
            "SELECT 'pg_class'::regclass AS r, "
            "'pg_catalog.pg_class'::regclass::text AS t, "
            "1::pg_catalog.text AS n")
        self.assertEqual(reply.texts(),
                         [["pg_class", "pg_catalog.pg_class", "1"]])
        self.assertEqual(reply.columns[0].oid, types.TEXT)
        # dbx 用法：classoid = 'pg_catalog.pg_class'::pg_catalog.regclass
        empty = self.q(
            "SELECT objoid FROM pg_description "
            "WHERE classoid = 'pg_catalog.pg_class'::pg_catalog.regclass")
        self.assertEqual(empty.rows, [])


class CatalogFunctionsTest(CatalogBase):
    def setUp(self) -> None:
        super().setUp()
        self.q("CREATE TABLE demo(id INTEGER PRIMARY KEY, v TEXT)")
        self.q("CREATE VIEW demo_view AS SELECT id FROM demo")

    def test_visibility_and_privilege_functions(self) -> None:
        reply = self.q(
            "SELECT pg_catalog.pg_table_is_visible(c.oid) AS vis "
            "FROM pg_class c WHERE c.relname = 'demo'")
        self.assertEqual(reply.texts(), [["t"]])
        self.assertEqual(reply.columns[0].oid, types.BOOL)

        privileges = self.q(
            "SELECT has_schema_privilege(2200, 'USAGE') AS a, "
            "has_schema_privilege('postgres', 'public', 'CREATE') AS b, "
            "has_table_privilege('demo', 'SELECT') AS c, "
            "pg_table_is_visible(NULL) AS d")
        self.assertEqual(privileges.texts(), [["t", "t", "t", None]])
        self.assertEqual([column.oid for column in privileges.columns],
                         [types.BOOL] * 4)

    def test_schema_visibility_dbx_query(self) -> None:
        reply = self.q(
            "SELECT n.nspname FROM pg_catalog.pg_class c "
            "JOIN pg_catalog.pg_namespace n ON n.oid = c.relnamespace "
            "WHERE c.relname = 'demo' "
            "AND pg_catalog.pg_table_is_visible(c.oid) LIMIT 1")
        self.assertEqual(reply.first_text(), "public")

    def test_description_functions_return_null(self) -> None:
        reply = self.q(
            "SELECT obj_description(1) AS a, "
            "obj_description(1, 'pg_class') AS b, "
            "col_description(1, 1) AS c, "
            "shobj_description(1, 'pg_database') AS d")
        self.assertEqual(reply.texts(), [[None, None, None, None]])
        self.assertEqual([column.oid for column in reply.columns],
                         [types.TEXT] * 4)

    def test_format_type_function(self) -> None:
        reply = self.q(
            "SELECT format_type(23, NULL) AS a, format_type(1043, 24) AS b, "
            "format_type(1700, 655366) AS c, format_type(25, -1) AS d, "
            "format_type(99999, -1) AS e")
        self.assertEqual(reply.texts(),
                         [["integer", "character varying(20)",
                           "numeric(10,2)", "text", None]])
        self.assertEqual([column.oid for column in reply.columns],
                         [types.TEXT] * 5)

    def test_current_schemas(self) -> None:
        reply = self.q(
            "SELECT current_schemas(true) AS a, current_schemas(false) AS b")
        self.assertEqual(reply.texts(), [["{pg_catalog,public}", "{public}"]])
        self.assertEqual([column.oid for column in reply.columns],
                         [types.TEXT, types.TEXT])

        self.q("CREATE SCHEMA app")
        self.q("SET search_path TO app, public")
        scoped = self.q(
            "SELECT current_schemas(true) AS a, current_schemas(false) AS b")
        self.assertEqual(scoped.texts(),
                         [["{pg_catalog,app,public}", "{app,public}"]])
        self.q("SET search_path TO missing_schema, public")
        filtered = self.q("SELECT current_schemas(false) AS b")
        self.assertEqual(filtered.first_text(), "{public}")

    def test_relation_size_and_encoding_functions(self) -> None:
        size = self.q(
            "SELECT pg_total_relation_size(c.oid) AS sz FROM pg_class c "
            "WHERE c.relname = 'demo'")
        self.assertEqual(size.first_text(), "0")
        self.assertEqual(size.columns[0].oid, types.INT8)
        encoding = self.q(
            "SELECT pg_encoding_to_char(6) AS utf8, "
            "pg_encoding_to_char(0) AS ascii")
        self.assertEqual(encoding.texts(), [["UTF8", "SQL_ASCII"]])
        self.assertEqual([column.oid for column in encoding.columns],
                         [types.TEXT, types.TEXT])

    def test_function_result_type_inference(self) -> None:
        reply = self.q(
            "SELECT pg_table_is_visible(1) AS vis, "
            "has_schema_privilege(1, 'USAGE') AS priv, "
            "pg_total_relation_size(1) AS sz, format_type(23, -1) AS ft, "
            "pg_encoding_to_char(6) AS enc, current_schemas(false) AS cs, "
            "obj_description(1) AS od")
        self.assertEqual(
            [column.oid for column in reply.columns],
            [types.BOOL, types.BOOL, types.INT8, types.TEXT, types.TEXT,
             types.TEXT, types.TEXT])

    def test_dbx_view_comments_query(self) -> None:
        """dbx postgres_view_comments.rs 的 comments_query（视图评论查询）。"""
        reply = self.q(
            "SELECT c.relkind::text, pg_catalog.obj_description(c.oid, 'pg_class'), "
            "a.attname, pg_catalog.col_description(c.oid, a.attnum) "
            "FROM pg_catalog.pg_class c "
            "JOIN pg_catalog.pg_namespace n ON n.oid = c.relnamespace "
            "LEFT JOIN pg_catalog.pg_attribute a ON a.attrelid = c.oid "
            "AND a.attnum > 0 AND NOT a.attisdropped "
            "WHERE n.nspname = 'public' AND c.relname = 'demo_view' "
            "AND c.relkind IN ('v', 'm') ORDER BY a.attnum")
        self.assertEqual(reply.texts(), [["v", None, "id", None]])

    def test_pg_class_and_namespace_column_types(self) -> None:
        reply = self.q(
            "SELECT c.oid, c.relname, c.relkind, n.oid AS nspoid, n.nspname "
            "FROM pg_catalog.pg_class c "
            "JOIN pg_catalog.pg_namespace n ON n.oid = c.relnamespace "
            "WHERE c.relname = 'demo'")
        self.assertEqual(reply.texts()[0][1:], ["demo", "r", "2200", "public"])
        self.assertEqual(
            [column.oid for column in reply.columns],
            [types.OID, types.NAME, types.CHAR, types.OID, types.NAME])
        namespaces = self.q(
            "SELECT oid, nspname FROM pg_namespace ORDER BY oid")
        rows = dict((row[1], row[0]) for row in namespaces.texts())
        self.assertEqual(rows["pg_catalog"], "11")
        self.assertEqual(rows["public"], "2200")


if __name__ == "__main__":  # pragma: no cover
    unittest.main()
