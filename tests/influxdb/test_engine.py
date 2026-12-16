"""引擎用例：库/measurement 管理、写入合并、SELECT/聚合/时间、SHOW 与控制台只读接口。"""
from __future__ import annotations

import os
import shutil
import tempfile
import unittest

from tests.influxdb.helper import InfluxTestServer  # noqa: F401  (导入即注入 ROOT)

from server.influxdb.engine import (
    InfluxEngine,
    format_timestamp,
    normalize_epoch,
    parse_time_literal,
    resolve_time_value,
)
from server.influxdb.errors import InfluxError
from server.influxdb.lineprotocol import parse_batch
from server.influxdb.query import parse_query


class EngineCase(unittest.TestCase):
    def setUp(self) -> None:
        self.engine = InfluxEngine(":memory:")
        self.addCleanup(self.engine.close)

    def write(self, db: str, text: str, precision: str = "ns") -> None:
        points, error = parse_batch(text, precision=precision)
        self.assertIsNone(error)
        self.engine.write(db, points)

    def run_query(self, db: str | None, q: str, *, epoch: str | None = None) -> dict:
        statements = parse_query(q)
        self.assertEqual(len(statements), 1)
        return self.engine.execute_statement(db, statements[0], epoch=epoch)

    def series(self, db: str | None, q: str, **kwargs) -> dict | None:
        result = self.run_query(db, q, **kwargs)
        series = result.get("series") or []
        return series[0] if series else None


class DatabaseTests(EngineCase):
    def test_create_list_drop(self):
        self.assertEqual(self.engine.list_databases(), [])
        self.engine.create_database("b")
        self.engine.create_database("a")
        self.assertEqual(self.engine.list_databases(), ["a", "b"])
        self.assertTrue(self.engine.database_exists("a"))
        self.engine.drop_database("a")
        self.assertEqual(self.engine.list_databases(), ["b"])
        self.assertFalse(self.engine.database_exists("a"))

    def test_create_existing_is_error(self):
        self.engine.create_database("x")
        with self.assertRaises(InfluxError) as ctx:
            self.engine.create_database("x")
        self.assertIn("database already exists: x", ctx.exception.message)

    def test_drop_missing_is_error(self):
        with self.assertRaises(InfluxError) as ctx:
            self.engine.drop_database("nope")
        self.assertIn("database not found: nope", ctx.exception.message)

    def test_ensure_database(self):
        self.assertTrue(self.engine.ensure_database("fresh"))
        self.assertFalse(self.engine.ensure_database("fresh"))
        with self.assertRaises(InfluxError):
            self.engine.ensure_database("")

    def test_write_creates_database(self):
        self.write("auto", "m v=1 1")
        self.assertTrue(self.engine.database_exists("auto"))

    def test_write_requires_db_name(self):
        with self.assertRaises(InfluxError) as ctx:
            self.engine.write("", [])
        self.assertIn("database is required", ctx.exception.message)


class WriteMergeTests(EngineCase):
    def test_same_series_same_time_merges_fields(self):
        self.write("db", "m,host=a v=1 10")
        self.write("db", "m,host=a v=2,w=3 10")
        series = self.series("db", "SELECT * FROM m")
        self.assertEqual(series["columns"], ["time", "host", "v", "w"])
        self.assertEqual(series["values"],
                         [["1970-01-01T00:00:00.00000001Z", "a", 2.0, 3.0]])

    def test_different_tag_is_new_series(self):
        self.write("db", "m,host=a v=1 10")
        self.write("db", "m,host=b v=2 10")
        series = self.series("db", "SELECT * FROM m")
        self.assertEqual(len(series["values"]), 2)
        self.assertEqual([row[1] for row in series["values"]], ["a", "b"])

    def test_tag_order_is_canonical(self):
        self.write("db", "m,a=1,b=2 v=1 10")
        self.write("db", "m,b=2,a=1 w=2 10")
        series = self.series("db", "SELECT * FROM m")
        self.assertEqual(len(series["values"]), 1)
        self.assertEqual(series["values"][0][3:], [1.0, 2.0])

    def test_empty_tag_set_is_its_own_series(self):
        self.write("db", "m v=1 10")
        self.write("db", "m,host=a v=2 10")
        series = self.series("db", "SELECT * FROM m")
        self.assertEqual(len(series["values"]), 2)
        self.assertIsNone(series["values"][0][1])

    def test_different_measurement_kept_apart(self):
        self.write("db", "a v=1 10\nb v=2 10")
        self.assertEqual(self.series("db", "SELECT * FROM a")["values"][0][1], 1.0)
        self.assertEqual(self.series("db", "SELECT * FROM b")["values"][0][1], 2.0)

    def test_persistence_across_reopen(self):
        tmp = tempfile.mkdtemp(prefix="sqliteany_influx_persist_")
        self.addCleanup(shutil.rmtree, tmp, ignore_errors=True)
        path = os.path.join(tmp, "influxdb.db")
        engine = InfluxEngine(path)
        try:
            points, error = parse_batch("m,host=a v=1.5 1465839830100400200")
            self.assertIsNone(error)
            engine.write("db", points)
            mode = engine._conn.execute("PRAGMA journal_mode").fetchone()[0]
            self.assertEqual(str(mode).lower(), "wal")
        finally:
            engine.close()
        reopened = InfluxEngine(path, create=False)
        try:
            result = reopened.execute_statement(
                "db", parse_query("SELECT v FROM m")[0])
            self.assertEqual(result["series"][0]["values"],
                             [["2016-06-13T17:43:50.1004002Z", 1.5]])
        finally:
            reopened.close()


class SelectTests(EngineCase):
    def setUp(self) -> None:
        super().setUp()
        self.write("metrics", "\n".join([
            'cpu,host=a,region=w usage=1.5,count=3i,ok=true,msg="hello" 1465839830100400200',
            'cpu,host=b,region=w usage=2.5,count=4i,ok=false,msg="bye" 1465839830100400300',
            "mem,host=a used=100i 1465839830100400400",
        ]))

    def test_select_star_columns_sorted_union(self):
        series = self.series("metrics", "SELECT * FROM cpu")
        self.assertEqual(series["name"], "cpu")
        self.assertEqual(series["columns"],
                         ["time", "count", "host", "msg", "ok", "region", "usage"])
        self.assertEqual(series["values"][0],
                         ["2016-06-13T17:43:50.1004002Z", 3, "a", "hello", True,
                          "w", 1.5])
        self.assertEqual(series["values"][1][0], "2016-06-13T17:43:50.1004003Z")

    def test_projection_keeps_order_and_nulls_missing(self):
        series = self.series("metrics", "SELECT usage, host, missing FROM cpu")
        self.assertEqual(series["columns"], ["time", "usage", "host", "missing"])
        self.assertEqual(series["values"][0][1:], [1.5, "a", None])
        self.assertEqual(series["values"][1][1:], [2.5, "b", None])

    def test_select_time_not_duplicated(self):
        series = self.series("metrics", "SELECT time, usage FROM cpu")
        self.assertEqual(series["columns"], ["time", "usage"])
        self.assertEqual(series["values"][0][1], 1.5)

    def test_alias_renames_column(self):
        series = self.series("metrics", "SELECT usage AS u FROM cpu")
        self.assertEqual(series["columns"], ["time", "u"])

    def test_epoch_output_units(self):
        expected = {
            "ns": 1465839830100400200,
            "u": 1465839830100400,
            "ms": 1465839830100,
            "s": 1465839830,
            "m": 1465839830 // 60,
            "h": 1465839830 // 3600,
        }
        for epoch, value in expected.items():
            series = self.series("metrics", "SELECT usage FROM cpu LIMIT 1",
                                 epoch=epoch)
            self.assertEqual(series["values"][0][0], value, epoch)

    def test_where_tag_equals_and_not_equals(self):
        series = self.series("metrics",
                             "SELECT usage FROM cpu WHERE host = 'a' AND region != 'e'")
        self.assertEqual(len(series["values"]), 1)
        self.assertEqual(series["values"][0][1], 1.5)
        series = self.series("metrics",
                             "SELECT usage FROM cpu WHERE host != 'a'")
        self.assertEqual(series["values"][0][1], 2.5)

    def test_where_unknown_tag_returns_empty(self):
        self.assertEqual(self.run_query(
            "metrics", "SELECT usage FROM cpu WHERE host = 'zzz'"), {})

    def test_where_field_comparison(self):
        series = self.series("metrics", "SELECT usage FROM cpu WHERE usage > 2.0")
        self.assertEqual(len(series["values"]), 1)
        self.assertEqual(series["values"][0][1], 2.5)
        series = self.series("metrics", "SELECT usage FROM cpu WHERE count = 3")
        self.assertEqual(len(series["values"]), 1)

    def test_where_time_rfc3339_and_epoch(self):
        series = self.series(
            "metrics",
            "SELECT usage FROM cpu WHERE time >= '2016-06-13T17:43:50.1004003Z'")
        self.assertEqual(len(series["values"]), 1)
        self.assertEqual(series["values"][0][1], 2.5)
        series = self.series(
            "metrics", "SELECT usage FROM cpu WHERE time > 1465839830100400250")
        self.assertEqual(len(series["values"]), 1)
        series = self.series(
            "metrics",
            "SELECT usage FROM cpu WHERE time >= '1465839830100400250'")
        self.assertEqual(len(series["values"]), 1)
        series = self.series(
            "metrics", "SELECT usage FROM cpu WHERE time <= 1465839830100400200")
        self.assertEqual(len(series["values"]), 1)

    def test_where_time_range_both_ends(self):
        series = self.series(
            "metrics",
            "SELECT usage FROM cpu WHERE time >= '2016-06-13T17:43:50.1004002Z'"
            " AND time <= '2016-06-13T17:43:50.1004003Z'")
        self.assertEqual(len(series["values"]), 2)

    def test_order_desc_limit_offset(self):
        series = self.series("metrics", "SELECT usage FROM cpu ORDER BY time DESC")
        self.assertEqual([row[1] for row in series["values"]], [2.5, 1.5])
        series = self.series("metrics", "SELECT usage FROM cpu ORDER BY time DESC LIMIT 1")
        self.assertEqual([row[1] for row in series["values"]], [2.5])
        series = self.series("metrics", "SELECT usage FROM cpu LIMIT 1 OFFSET 1")
        self.assertEqual([row[1] for row in series["values"]], [2.5])
        series = self.series("metrics", "SELECT usage FROM cpu OFFSET 5")
        self.assertEqual(series["values"], [])

    def test_empty_result_has_no_series(self):
        self.assertEqual(self.run_query("metrics", "SELECT * FROM nothing"), {})
        self.assertEqual(self.run_query(
            "metrics", "SELECT * FROM cpu WHERE host = 'zzz'"), {})

    def test_db_missing_or_not_found(self):
        with self.assertRaises(InfluxError) as ctx:
            self.run_query(None, "SELECT * FROM cpu")
        self.assertIn("database name required", ctx.exception.message)
        with self.assertRaises(InfluxError) as ctx:
            self.run_query("ghost", "SELECT * FROM cpu")
        self.assertIn("database not found: ghost", ctx.exception.message)

    def test_invalid_time_literal(self):
        with self.assertRaises(InfluxError) as ctx:
            self.run_query("metrics", "SELECT * FROM cpu WHERE time > 'yesterday'")
        self.assertIn("invalid time literal", ctx.exception.message)


class AggregateTests(EngineCase):
    def setUp(self) -> None:
        super().setUp()
        self.write("agg", "\n".join([
            "m,host=a v=1.0,n=1i 10",
            "m,host=a v=3.0,n=2i 20",
            "m,host=b v=5.0 30",
        ]))

    def agg(self, q: str, **kwargs) -> dict:
        return self.series("agg", q, **kwargs)

    def test_count_mean_sum_min_max(self):
        series = self.agg("SELECT count(v), mean(v), sum(v), min(v), max(v) FROM m")
        self.assertEqual(series["columns"],
                         ["time", "count", "mean", "sum", "min", "max"])
        self.assertEqual(series["values"][0][0], "1970-01-01T00:00:00Z")
        self.assertEqual(series["values"][0][1:], [3, 3.0, 9.0, 1.0, 5.0])

    def test_first_last_return_point_timestamp(self):
        series = self.agg("SELECT first(v) FROM m")
        self.assertEqual(series["values"][0],
                         ["1970-01-01T00:00:00.00000001Z", 1.0])
        series = self.agg("SELECT last(v) FROM m")
        self.assertEqual(series["values"][0],
                         ["1970-01-01T00:00:00.00000003Z", 5.0])

    def test_aggregate_with_where(self):
        series = self.agg("SELECT count(v), sum(v) FROM m WHERE host = 'a'")
        self.assertEqual(series["values"][0][1:], [2, 4.0])

    def test_sum_of_integers_stays_int(self):
        series = self.agg("SELECT sum(n), count(n), mean(n) FROM m")
        self.assertEqual(series["values"][0][1:], [3, 2, 1.5])
        self.assertIsInstance(series["values"][0][1], int)

    def test_count_star_expands_fields(self):
        series = self.agg("SELECT count(*) FROM m")
        self.assertEqual(series["columns"], ["time", "count_n", "count_v"])
        self.assertEqual(series["values"][0][1:], [2, 3])

    def test_count_star_alias_with_single_field(self):
        series = self.agg("SELECT count(*) AS total FROM m WHERE host = 'b'")
        self.assertEqual(series["columns"], ["time", "total"])
        self.assertEqual(series["values"][0][1:], [1])

    def test_count_ignores_rows_without_field(self):
        series = self.agg("SELECT count(v) FROM m WHERE host = 'b'")
        self.assertEqual(series["values"][0][1], 1)
        series = self.agg("SELECT mean(n) FROM m")
        self.assertEqual(series["values"][0][1], 1.5)

    def test_alias_and_epoch(self):
        series = self.agg("SELECT count(v) AS c FROM m", epoch="ns")
        self.assertEqual(series["columns"], ["time", "c"])
        self.assertEqual(series["values"][0], [0, 3])

    def test_empty_measurement_aggregate_returns_empty(self):
        self.assertEqual(self.run_query("agg", "SELECT count(v) FROM none"), {})

    def test_mixing_aggregate_and_raw_is_error(self):
        with self.assertRaises(InfluxError) as ctx:
            self.run_query("agg", "SELECT count(v), host FROM m")
        self.assertIn("mixing aggregate", ctx.exception.message)

    def test_non_numeric_aggregate_is_error(self):
        self.write("agg", 's msg="x" 40')
        with self.assertRaises(InfluxError) as ctx:
            self.run_query("agg", "SELECT mean(msg) FROM s")
        self.assertIn("unsupported type for mean()", ctx.exception.message)

    def test_mean_star_unsupported(self):
        with self.assertRaises(InfluxError) as ctx:
            self.run_query("agg", "SELECT mean(*) FROM m")
        self.assertIn("mean(*)", ctx.exception.message)


class ShowTests(EngineCase):
    def setUp(self) -> None:
        super().setUp()
        self.engine.create_database("zdb")
        self.write("adb", "\n".join([
            "net,host=a,region=w rx=1.5,tx=2i,up=true 10",
            "net,host=b rx=3.5 20",
            "disk,host=a used=100i 30",
        ]))

    def test_show_databases(self):
        series = self.series(None, "SHOW DATABASES")
        self.assertEqual(series["name"], "databases")
        self.assertEqual(series["columns"], ["name"])
        self.assertEqual(series["values"], [["adb"], ["zdb"]])

    def test_show_databases_empty(self):
        engine = InfluxEngine(":memory:")
        self.addCleanup(engine.close)
        result = engine.execute_statement(None, parse_query("SHOW DATABASES")[0])
        self.assertEqual(result, {})

    def test_show_measurements(self):
        series = self.series("adb", "SHOW MEASUREMENTS")
        self.assertEqual(series["columns"], ["name"])
        self.assertEqual(series["values"], [["disk"], ["net"]])
        series = self.series("adb", "SHOW MEASUREMENTS LIMIT 1 OFFSET 1")
        self.assertEqual(series["values"], [["net"]])
        with self.assertRaises(InfluxError):
            self.run_query("missing", "SHOW MEASUREMENTS")

    def test_show_tag_keys_from_measurement(self):
        series = self.series("adb", "SHOW TAG KEYS FROM net")
        self.assertEqual(series["name"], "net")
        self.assertEqual(series["columns"], ["tagKey"])
        self.assertEqual(series["values"], [["host"], ["region"]])

    def test_show_tag_keys_all_measurements(self):
        result = self.run_query("adb", "SHOW TAG KEYS")
        series = {item["name"]: item for item in result["series"]}
        self.assertEqual(set(series), {"net", "disk"})
        self.assertEqual(series["net"]["values"], [["host"], ["region"]])
        self.assertEqual(series["disk"]["values"], [["host"]])

    def test_show_tag_keys_no_tags_is_empty(self):
        self.write("adb", "plain v=1 40")
        self.assertEqual(self.run_query("adb", "SHOW TAG KEYS FROM plain"), {})

    def test_show_field_keys_with_types(self):
        series = self.series("adb", "SHOW FIELD KEYS FROM net")
        self.assertEqual(series["columns"], ["fieldKey", "fieldType"])
        self.assertEqual(series["values"],
                         [["rx", "float"], ["tx", "integer"], ["up", "boolean"]])

    def test_show_tag_values_with_key(self):
        series = self.series(
            "adb", 'SHOW TAG VALUES FROM net WITH KEY = "host"')
        self.assertEqual(series["name"], "net")
        self.assertEqual(series["columns"], ["key", "value"])
        self.assertEqual(series["values"], [["host", "a"], ["host", "b"]])

    def test_show_tag_values_in_keys(self):
        series = self.series(
            "adb", 'SHOW TAG VALUES FROM net WITH KEY IN ("host", "region")')
        self.assertEqual(series["values"], [
            ["host", "a"], ["host", "b"], ["region", "w"]])

    def test_show_tag_values_without_from(self):
        result = self.run_query("adb", 'SHOW TAG VALUES WITH KEY = "host"')
        series = {item["name"]: item for item in result["series"]}
        self.assertEqual(series["disk"]["values"], [["host", "a"]])
        self.assertIn("net", series)

    def test_show_tag_values_limit(self):
        series = self.series(
            "adb", 'SHOW TAG VALUES FROM net WITH KEY IN ("host", "region") LIMIT 1')
        self.assertEqual(series["values"], [["host", "a"]])


class ManageTests(EngineCase):
    def setUp(self) -> None:
        super().setUp()
        self.write("ops", "\n".join([
            "m,host=a v=1 10",
            "m,host=a v=2 20",
            "m,host=b v=3 30",
            "other,host=a v=4 40",
        ]))

    def test_drop_measurement(self):
        self.run_query("ops", "DROP MEASUREMENT other")
        self.assertEqual(self.run_query("ops", "SELECT * FROM other"), {})
        self.assertEqual(self.series("ops", "SHOW MEASUREMENTS")["values"], [["m"]])
        # 幂等：再删一次不报错
        self.run_query("ops", "DROP MEASUREMENT other")

    def test_drop_measurement_missing_db(self):
        with self.assertRaises(InfluxError) as ctx:
            self.run_query("ghost", "DROP MEASUREMENT m")
        self.assertIn("database not found: ghost", ctx.exception.message)

    def test_delete_all_points(self):
        self.run_query("ops", "DELETE FROM m")
        self.assertEqual(self.run_query("ops", "SELECT * FROM m"), {})
        self.assertEqual(self.series("ops", "SHOW MEASUREMENTS")["values"], [["other"]])

    def test_delete_with_tag_where(self):
        self.run_query("ops", "DELETE FROM m WHERE host = 'a'")
        series = self.series("ops", "SELECT * FROM m")
        self.assertEqual(len(series["values"]), 1)
        self.assertEqual(series["values"][0][1], "b")

    def test_delete_with_time_where(self):
        self.run_query("ops",
                       "DELETE FROM m WHERE time >= 20 AND time < 30")
        series = self.series("ops", "SELECT * FROM m")
        self.assertEqual([row[1] for row in series["values"]], ["a", "b"])
        self.assertEqual([row[2] for row in series["values"]], [1.0, 3.0])

    def test_drop_database_removes_points(self):
        self.run_query("ops", "DROP DATABASE ops")
        self.assertEqual(self.engine.list_databases(), [])
        self.engine.create_database("ops")
        self.assertEqual(self.run_query("ops", "SELECT * FROM m"), {})

    def test_create_database_statement(self):
        self.run_query(None, "CREATE DATABASE fresh")
        self.assertIn("fresh", self.engine.list_databases())
        with self.assertRaises(InfluxError) as ctx:
            self.run_query(None, "CREATE DATABASE fresh")
        self.assertIn("database already exists", ctx.exception.message)


class TimeFormatTests(unittest.TestCase):
    def test_format_rfc3339(self):
        self.assertEqual(format_timestamp(0), "1970-01-01T00:00:00Z")
        self.assertEqual(format_timestamp(1_000_000_000),
                         "1970-01-01T00:00:01Z")
        self.assertEqual(format_timestamp(1465839830100400200),
                         "2016-06-13T17:43:50.1004002Z")
        self.assertEqual(format_timestamp(1_500_000_000),
                         "1970-01-01T00:00:01.5Z")
        self.assertEqual(format_timestamp(-1),
                         "1969-12-31T23:59:59.999999999Z")

    def test_format_epoch(self):
        self.assertEqual(format_timestamp(1_500_000_000, "s"), 1)
        self.assertEqual(format_timestamp(1_500_000_000, "ms"), 1500)
        self.assertEqual(format_timestamp(1_500_000_000, "u"), 1500000)
        self.assertEqual(format_timestamp(1_500_000_000, "ns"), 1500000000)
        self.assertEqual(format_timestamp(90 * 10**9, "m"), 1)
        self.assertEqual(format_timestamp(3600 * 10**9, "h"), 1)

    def test_parse_time_literal(self):
        self.assertEqual(parse_time_literal("1970-01-01T00:00:00Z"), 0)
        self.assertEqual(
            parse_time_literal("2016-06-13T17:43:50.1004002Z"),
            1465839830100400200)
        self.assertEqual(parse_time_literal("1970-01-01"), 0)
        self.assertEqual(parse_time_literal("1970-01-01T08:00:00+08:00"), 0)
        self.assertEqual(parse_time_literal("1970-01-01T00:00:01.5Z"),
                         1_500_000_000)
        for bad in ("yesterday", "2016-13-01T00:00:00Z", "2016-06-13T25:00:00Z"):
            with self.assertRaises(ValueError, msg=bad):
                parse_time_literal(bad)

    def test_resolve_time_value(self):
        self.assertEqual(resolve_time_value(5), 5)
        self.assertEqual(resolve_time_value(5.9), 5)
        self.assertEqual(resolve_time_value("1970-01-01T00:00:01Z"),
                         1_000_000_000)
        self.assertEqual(resolve_time_value("12345"), 12345)
        for bad in (True, "soon", None):
            with self.assertRaises(InfluxError, msg=repr(bad)):
                resolve_time_value(bad)

    def test_normalize_epoch(self):
        self.assertIsNone(normalize_epoch(None))
        self.assertIsNone(normalize_epoch(""))
        self.assertEqual(normalize_epoch("ns"), "ns")
        self.assertEqual(normalize_epoch("u"), "u")
        self.assertEqual(normalize_epoch("us"), "u")
        self.assertEqual(normalize_epoch("MS"), "ms")
        with self.assertRaises(ValueError):
            normalize_epoch("weeks")


class ConsoleReadTests(EngineCase):
    def setUp(self) -> None:
        super().setUp()
        self.write("one", "cpu,host=a v=1 10\ncpu,host=b v=2 20")
        self.write("one", "mem used=10i 30")
        self.engine.create_database("empty")

    def test_overview(self):
        data = self.engine.overview()
        self.assertEqual(data["databases"], [
            {"name": "empty", "points": 0, "measurements": 0},
            {"name": "one", "points": 3, "measurements": 2},
        ])
        self.assertEqual((data["measurements"], data["points"]), (2, 3))

    def test_measurements_detail(self):
        items = self.engine.measurements("one")
        self.assertEqual([item["name"] for item in items], ["cpu", "mem"])
        self.assertEqual(items[0]["points"], 2)
        self.assertEqual(items[0]["tagKeys"], ["host"])
        self.assertEqual(items[0]["fieldKeys"], [{"name": "v", "type": "float"}])
        self.assertEqual(items[1]["fieldKeys"], [{"name": "used", "type": "integer"}])

    def test_read_points_paging(self):
        data = self.engine.read_points("one", "cpu", limit=1, offset=0)
        self.assertEqual(data["total"], 2)
        self.assertEqual(len(data["points"]), 1)
        self.assertEqual(data["points"][0]["timeText"],
                         "1970-01-01T00:00:00.00000001Z")
        self.assertEqual(data["points"][0]["tags"], {"host": "a"})
        self.assertEqual(data["points"][0]["fields"], {"v": 1.0})
        data = self.engine.read_points("one", "cpu", limit=1, offset=1, desc=True)
        self.assertEqual(data["points"][0]["tags"], {"host": "a"})
        data = self.engine.read_points("one", "cpu", limit=5, offset=0, desc=True)
        self.assertEqual([p["tags"]["host"] for p in data["points"]], ["b", "a"])

    def test_read_points_missing_db(self):
        with self.assertRaises(InfluxError):
            self.engine.read_points("ghost", "cpu")


if __name__ == "__main__":  # pragma: no cover
    unittest.main()
