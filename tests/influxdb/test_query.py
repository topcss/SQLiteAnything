"""InfluxQL 迷你解析器用例：支持语句的 AST、缺省值与明确拒绝的语法。"""
from __future__ import annotations

import unittest

from tests.influxdb.helper import InfluxTestServer  # noqa: F401  (导入即注入 ROOT)

from server.influxdb.errors import QueryError
from server.influxdb.query import (
    Condition,
    CreateDatabase,
    DeleteFrom,
    DropDatabase,
    DropMeasurement,
    Select,
    ShowDatabases,
    ShowFieldKeys,
    ShowMeasurements,
    ShowTagKeys,
    ShowTagValues,
    parse_query,
    split_statements,
)


class DatabaseStatementTests(unittest.TestCase):
    def test_create_database(self):
        [stmt] = parse_query("CREATE DATABASE mydb")
        self.assertEqual(stmt, CreateDatabase(name="mydb"))
        [stmt] = parse_query("create database mydb")
        self.assertEqual(stmt.name, "mydb")

    def test_drop_database_and_measurement(self):
        stmts = parse_query("DROP DATABASE mydb; DROP MEASUREMENT cpu")
        self.assertEqual(stmts[0], DropDatabase(name="mydb"))
        self.assertEqual(stmts[1], DropMeasurement(name="cpu"))

    def test_quoted_database(self):
        [stmt] = parse_query('CREATE DATABASE "my db"')
        self.assertEqual(stmt.name, "my db")

    def test_create_database_with_clause_unsupported(self):
        with self.assertRaises(QueryError) as ctx:
            parse_query("CREATE DATABASE mydb WITH DURATION 1h")
        self.assertIn("WITH", ctx.exception.message)

    def test_drop_series_unsupported(self):
        with self.assertRaises(QueryError) as ctx:
            parse_query("DROP SERIES FROM cpu")
        self.assertIn("DROP SERIES", ctx.exception.message)

    def test_delete_from(self):
        [stmt] = parse_query("DELETE FROM cpu")
        self.assertEqual(stmt, DeleteFrom(measurement="cpu", where=[]))
        [stmt] = parse_query("DELETE FROM cpu WHERE host = 'a' AND time < 5")
        self.assertEqual(stmt.measurement, "cpu")
        self.assertEqual(stmt.where, [
            Condition("host", "=", "a"), Condition("time", "<", 5)])


class ShowStatementTests(unittest.TestCase):
    def test_show_databases(self):
        self.assertEqual(parse_query("SHOW DATABASES"), [ShowDatabases()])

    def test_show_measurements_with_limit_offset(self):
        [stmt] = parse_query("SHOW MEASUREMENTS LIMIT 5 OFFSET 2")
        self.assertEqual(stmt, ShowMeasurements(limit=5, offset=2))

    def test_show_tag_keys(self):
        [stmt] = parse_query("SHOW TAG KEYS")
        self.assertEqual(stmt, ShowTagKeys(measurement=None))
        [stmt] = parse_query("SHOW TAG KEYS FROM cpu LIMIT 3")
        self.assertEqual(stmt, ShowTagKeys(measurement="cpu", limit=3))

    def test_show_field_keys(self):
        [stmt] = parse_query("SHOW FIELD KEYS FROM cpu")
        self.assertEqual(stmt, ShowFieldKeys(measurement="cpu"))

    def test_show_tag_values_equals(self):
        [stmt] = parse_query('SHOW TAG VALUES FROM cpu WITH KEY = "host"')
        self.assertEqual(stmt, ShowTagValues(measurement="cpu", keys=["host"]))

    def test_show_tag_values_in(self):
        [stmt] = parse_query('SHOW TAG VALUES WITH KEY IN ("host", "region")')
        self.assertEqual(stmt, ShowTagValues(
            measurement=None, keys=["host", "region"]))

    def test_show_tag_values_bad_key(self):
        with self.assertRaises(QueryError):
            parse_query('SHOW TAG VALUES FROM cpu WITH KEY != "host"')

    def test_show_measurements_with_unsupported(self):
        with self.assertRaises(QueryError):
            parse_query('SHOW MEASUREMENTS WITH MEASUREMENT =~ /cpu/')

    def test_show_unsupported(self):
        for q in ("SHOW RETENTION POLICIES", "SHOW USERS", "SHOW SERIES"):
            with self.assertRaises(QueryError, msg=q):
                parse_query(q)


class SelectStatementTests(unittest.TestCase):
    def test_select_star(self):
        [stmt] = parse_query("SELECT * FROM cpu")
        self.assertIsInstance(stmt, Select)
        self.assertEqual(stmt.measurement, "cpu")
        self.assertEqual([(i.kind, i.name) for i in stmt.items], [("all", "*")])
        self.assertEqual((stmt.where, stmt.desc, stmt.limit, stmt.offset),
                         ([], False, None, None))

    def test_select_fields_and_alias(self):
        [stmt] = parse_query('SELECT value, host AS h FROM cpu')
        self.assertEqual([(i.kind, i.name, i.alias) for i in stmt.items],
                         [("field", "value", None), ("field", "host", "h")])

    def test_select_aggregates(self):
        [stmt] = parse_query(
            "SELECT count(value), mean(value), sum(value), min(value), "
            "max(value), first(value), last(value) FROM cpu")
        self.assertEqual([i.func for i in stmt.items],
                         ["count", "mean", "sum", "min", "max", "first", "last"])
        self.assertTrue(all(i.kind == "aggregate" and i.name == "value"
                            for i in stmt.items))

    def test_select_count_star_and_alias(self):
        [stmt] = parse_query('SELECT count(*) FROM cpu')
        self.assertEqual((stmt.items[0].func, stmt.items[0].name), ("count", "*"))
        [stmt] = parse_query('SELECT mean(value) AS avg_v FROM cpu')
        self.assertEqual(stmt.items[0].alias, "avg_v")

    def test_where_conditions(self):
        [stmt] = parse_query(
            "SELECT value FROM cpu WHERE host = 'a' AND region != 'w' "
            "AND time >= '2016-06-13T17:43:50Z' AND time < 1465839830100400200 "
            "AND value > 1.5")
        self.assertEqual(stmt.where, [
            Condition("host", "=", "a"),
            Condition("region", "!=", "w"),
            Condition("time", ">=", "2016-06-13T17:43:50Z"),
            Condition("time", "<", 1465839830100400200),
            Condition("value", ">", 1.5),
        ])

    def test_where_diamond_and_boolean(self):
        [stmt] = parse_query("SELECT * FROM m WHERE a <> 1 AND b = true AND c = false")
        self.assertEqual([c.op for c in stmt.where], ["!=", "=", "="])
        self.assertEqual([c.value for c in stmt.where], [1, True, False])

    def test_order_limit_offset(self):
        [stmt] = parse_query(
            "SELECT * FROM cpu WHERE host = 'a' ORDER BY time DESC LIMIT 10 OFFSET 5")
        self.assertEqual((stmt.desc, stmt.limit, stmt.offset), (True, 10, 5))
        [stmt] = parse_query("SELECT * FROM cpu ORDER BY time ASC")
        self.assertFalse(stmt.desc)
        [stmt] = parse_query("SELECT * FROM cpu OFFSET 3")
        self.assertEqual((stmt.limit, stmt.offset), (None, 3))

    def test_quoted_measurement_and_field(self):
        [stmt] = parse_query('SELECT "value field" FROM "my measurement"')
        self.assertEqual(stmt.measurement, "my measurement")
        self.assertEqual(stmt.items[0].name, "value field")

    def test_multiple_statements(self):
        stmts = parse_query(
            "CREATE DATABASE x; SELECT count(v) FROM m WHERE host = 'a'; SHOW DATABASES")
        self.assertEqual(len(stmts), 3)
        self.assertIsInstance(stmts[0], CreateDatabase)
        self.assertIsInstance(stmts[1], Select)
        self.assertIsInstance(stmts[2], ShowDatabases)

    def test_semicolon_inside_string_not_split(self):
        self.assertEqual(len(split_statements("SELECT * FROM m WHERE a = 'x;y'")), 1)
        [stmt] = parse_query("SELECT * FROM m WHERE a = 'x;y'")
        self.assertEqual(stmt.where[0].value, "x;y")


class QueryErrorTests(unittest.TestCase):
    def assert_error(self, q: str, fragment: str):
        with self.assertRaises(QueryError) as ctx:
            parse_query(q)
        self.assertIn("error parsing query", ctx.exception.message)
        self.assertIn(fragment, ctx.exception.message)

    def test_group_by_unsupported(self):
        self.assert_error("SELECT mean(v) FROM m GROUP BY time(1m)",
                          "GROUP BY")
        self.assert_error("SELECT mean(v) FROM m GROUP BY host", "GROUP BY")

    def test_or_unsupported(self):
        self.assert_error("SELECT * FROM m WHERE a = 'x' OR b = 'y'", "OR")

    def test_regex_unsupported(self):
        self.assert_error("SELECT * FROM m WHERE host =~ /a/", "正则")

    def test_unknown_function(self):
        self.assert_error("SELECT median(v) FROM m", "不支持的函数 median()")
        self.assert_error("SELECT distinct(v) FROM m", "不支持的函数 distinct()")

    def test_select_into_unsupported(self):
        self.assert_error("SELECT * INTO other FROM m", "INTO")

    def test_unknown_statement(self):
        self.assert_error("ALTER DATABASE x", "不支持的语句")
        self.assert_error("GRANT ALL ON x TO y", "不支持的语句")

    def test_missing_from(self):
        self.assert_error("SELECT *", "expected FROM")

    def test_order_by_other_column(self):
        self.assert_error("SELECT * FROM m ORDER BY host", "ORDER BY 仅支持 time")

    def test_slimit_unsupported(self):
        self.assert_error("SELECT * FROM m SLIMIT 5", "SLIMIT")

    def test_tz_unsupported(self):
        self.assert_error("SELECT * FROM m TZ('Asia/Shanghai')", "TZ")

    def test_negative_limit(self):
        self.assert_error("SELECT * FROM m LIMIT -1", "expected LIMIT")

    def test_empty_query(self):
        self.assert_error("", "empty query")
        self.assert_error("  ;  ", "empty query")

    def test_trailing_garbage(self):
        self.assert_error("SELECT * FROM m garbage", "garbage")

    def test_unexpected_character(self):
        self.assert_error("SELECT * FROM m WHERE a = 'x' ]", "unexpected character")

    def test_function_in_where(self):
        self.assert_error("SELECT * FROM m WHERE time > now()", "now()")

    def test_where_parentheses_not_supported(self):
        self.assert_error("SELECT * FROM m WHERE (a = 'x')", "expected condition column")

    def test_missing_literal(self):
        self.assert_error("SELECT * FROM m WHERE a = ", "expected literal")

    def test_show_tag_values_missing_with(self):
        self.assert_error('SHOW TAG VALUES FROM m KEY = "a"', "expected WITH")

    def test_bad_aggregate_star(self):
        with self.assertRaises(QueryError):
            parse_query("SELECT count() FROM m")


if __name__ == "__main__":  # pragma: no cover
    unittest.main()
