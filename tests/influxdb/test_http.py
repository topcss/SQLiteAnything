"""HTTP 接口用例：/ping /health /write /query 的形状、错误路径与控制台只读 API。"""
from __future__ import annotations

import gzip
import http.client
import json
import os
import unittest

from tests.influxdb.helper import InfluxTestServer, json_of, series_of

from server.influxdb.engine import InfluxEngine
from server.influxdb.lineprotocol import parse_batch


class HttpCase(unittest.TestCase):
    @classmethod
    def setUpClass(cls) -> None:
        cls.server = InfluxTestServer()

    @classmethod
    def tearDownClass(cls) -> None:
        cls.server.stop()

    def query(self, q: str, db: str | None = None, **kwargs):
        return self.server.query(q, db, **kwargs)


class PingHealthTests(HttpCase):
    def test_ping_returns_204_with_version(self):
        status, headers, body = self.server.request("GET", "/ping")
        self.assertEqual(status, 204)
        self.assertEqual(body, b"")
        self.assertEqual(headers.get("x-influxdb-version"), "1.8.10")
        self.assertNotIn("content-type", headers)

    def test_head_ping(self):
        status, headers, body = self.server.request("HEAD", "/ping")
        self.assertEqual(status, 204)
        self.assertEqual(body, b"")

    def test_ping_wrong_method(self):
        status, headers, body = self.server.request("POST", "/ping")
        self.assertEqual(status, 405)
        self.assertEqual(headers.get("allow"), "GET, HEAD")
        self.assertIn("error", json_of((status, headers, body)))

    def test_health(self):
        status, headers, body = self.server.request("GET", "/health")
        self.assertEqual(status, 200)
        self.assertIn("application/json", headers["content-type"])
        payload = json_of((status, headers, body))
        self.assertEqual(payload["status"], "pass")
        self.assertEqual(payload["name"], "influxdb")
        self.assertEqual(payload["version"], "1.8.10")

    def test_unknown_path_is_404_json(self):
        status, headers, body = self.server.request("GET", "/nope")
        self.assertEqual(status, 404)
        self.assertIn("error", json_of((status, headers, body)))

    def test_wrong_methods(self):
        for method, path, allow in (("GET", "/write", "POST"),
                                    ("PUT", "/query", "GET, POST"),
                                    ("DELETE", "/write", "POST")):
            status, headers, body = self.server.request(method, path)
            self.assertEqual(status, 405, path)
            self.assertEqual(headers.get("allow"), allow, path)
            self.assertIn("error", json_of((status, headers, body)))


class WriteHttpTests(HttpCase):
    def test_write_then_select(self):
        status, headers, body = self.server.write(
            "http_basic",
            "cpu,host=a usage=1.5,count=3i,ok=true,msg=\"hi\" 1465839830100400200")
        self.assertEqual(status, 204)
        self.assertEqual(body, b"")
        status, payload = self.query(
            "SELECT * FROM cpu", "http_basic")
        self.assertEqual(status, 200)
        series = series_of(payload)
        self.assertEqual(series["name"], "cpu")
        self.assertEqual(series["columns"],
                         ["time", "count", "host", "msg", "ok", "usage"])
        self.assertEqual(series["values"], [[
            "2016-06-13T17:43:50.1004002Z", 3, "a", "hi", True, 1.5]])

    def test_write_auto_creates_database(self):
        status, _, _ = self.server.write("http_auto", "m v=1 1")
        self.assertEqual(status, 204)
        status, payload = self.query("SHOW DATABASES")
        self.assertEqual(status, 200)
        names = [row[0] for row in series_of(payload)["values"]]
        self.assertIn("http_auto", names)

    def test_write_empty_body_204_and_creates_db(self):
        status, _, body = self.server.write("http_empty", "")
        self.assertEqual((status, body), (204, b""))
        status, payload = self.query("SHOW DATABASES")
        names = [row[0] for row in series_of(payload)["values"]]
        self.assertIn("http_empty", names)

    def test_write_blank_lines_skipped(self):
        status, _, _ = self.server.write("http_blank", "\n\nm v=1 1\n \n\nm v=2 2\n\n")
        self.assertEqual(status, 204)
        status, payload = self.query("SELECT v FROM m", "http_blank")
        self.assertEqual(len(series_of(payload)["values"]), 2)

    def test_write_missing_db(self):
        status, _, body = self.server.request(
            "POST", "/write", body="m v=1 1")
        self.assertEqual(status, 400)
        self.assertEqual(json_of((status, {}, body))["error"],
                         "database is required")

    def test_write_invalid_precision(self):
        status, _, body = self.server.write("http_prec", "m v=1 1",
                                            precision="d")
        self.assertEqual(status, 400)
        self.assertEqual(json_of((status, {}, body))["error"],
                         'invalid precision "d"')

    def test_write_precision_units(self):
        cases = (("s", "1465839830", "2016-06-13T17:43:50Z"),
                 ("ms", "1465839830100", "2016-06-13T17:43:50.1Z"),
                 ("u", "1465839830100400", "2016-06-13T17:43:50.1004Z"),
                 ("m", "24430663", "2016-06-13T17:43:00Z"))
        for index, (precision, stamp, expected) in enumerate(cases):
            db = f"http_prec_{index}"
            status, _, _ = self.server.write(db, f"m v=1 {stamp}",
                                             precision=precision)
            self.assertEqual(status, 204, precision)
            status, payload = self.query("SELECT v FROM m", db)
            self.assertEqual(series_of(payload)["values"][0][0], expected,
                             precision)

    def test_write_escaping_roundtrip(self):
        status, _, _ = self.server.write(
            "http_esc",
            r'weather\,station,host\ name=server\ 1 temp\ c=1.5,msg="a \"b\" c" 5')
        self.assertEqual(status, 204)
        status, payload = self.query("SELECT * FROM \"weather,station\"", "http_esc")
        series = series_of(payload)
        self.assertEqual(series["name"], "weather,station")
        self.assertEqual(series["columns"], ["time", "host name", "msg", "temp c"])
        self.assertEqual(series["values"][0][1:], ["server 1", 'a "b" c', 1.5])

    def test_write_bad_line_is_400_and_keeps_prefix(self):
        body = "good v=1 1\nbadline\nlater v=2 2\n"
        status, _, raw = self.server.write("http_partial", body)
        self.assertEqual(status, 400)
        payload = json_of((status, {}, raw))
        self.assertEqual(payload["error"],
                         "unable to parse 'badline': missing fields")
        status, good = self.query("SELECT v FROM good", "http_partial")
        self.assertEqual(len(series_of(good)["values"]), 1)
        status, later = self.query("SELECT v FROM later", "http_partial")
        self.assertEqual(status, 200)
        self.assertIsNone(series_of(later))

    def test_write_gzip_body(self):
        body = gzip.compress("m,host=a v=9.5 1465839830100400200".encode("utf-8"))
        status, _, raw = self.server.request(
            "POST", "/write", params={"db": "http_gzip"}, body=body,
            headers={"Content-Encoding": "gzip"})
        self.assertEqual(status, 204, raw)
        status, payload = self.query("SELECT v FROM m", "http_gzip")
        self.assertEqual(series_of(payload)["values"][0][1], 9.5)

    def test_write_unsupported_encoding(self):
        status, _, raw = self.server.request(
            "POST", "/write", params={"db": "http_gzip"}, body=b"m v=1 1",
            headers={"Content-Encoding": "br"})
        self.assertEqual(status, 400)
        self.assertIn("unsupported content encoding: br",
                      json_of((status, {}, raw))["error"])

    def test_write_broken_gzip(self):
        status, _, raw = self.server.request(
            "POST", "/write", params={"db": "http_gzip"}, body=b"not gzip",
            headers={"Content-Encoding": "gzip"})
        self.assertEqual(status, 400)
        self.assertIn("unable to decode gzip body",
                      json_of((status, {}, raw))["error"])

    def test_write_invalid_utf8(self):
        status, _, raw = self.server.write("http_utf8", b"m v=1 \xff\xfe")
        self.assertEqual(status, 400)
        self.assertIn("UTF-8", json_of((status, {}, raw))["error"])

    def test_write_auth_params_ignored(self):
        status, _, _ = self.server.request(
            "POST", "/write",
            params={"db": "http_auth", "u": "admin", "p": "secret", "rp": "autogen"},
            body="m v=1 1")
        self.assertEqual(status, 204)
        status, payload = self.query("SELECT v FROM m", "http_auth",
                                     params={"u": "admin", "p": "wrong"})
        self.assertEqual(status, 200)
        self.assertEqual(len(series_of(payload)["values"]), 1)


class QueryHttpTests(HttpCase):
    @classmethod
    def setUpClass(cls) -> None:
        super().setUpClass()
        cls.server.write("http_q", "\n".join([
            'cpu,host=a,region=w usage=1.5,count=3i 1465839830100400200',
            'cpu,host=b,region=w usage=2.5,count=4i 1465839830100400300',
            "mem,host=a used=100i 1465839830100400400",
        ]))

    def test_select_shape_and_json_content_type(self):
        status, headers, raw = self.server.request(
            "GET", "/query",
            params={"db": "http_q", "q": "SELECT usage, host FROM cpu"})
        self.assertEqual(status, 200)
        self.assertEqual(headers["content-type"], "application/json")
        self.assertEqual(headers.get("x-influxdb-version"), "1.8.10")
        payload = json.loads(raw.decode("utf-8"))
        self.assertEqual(list(payload), ["results"])
        self.assertEqual(payload["results"][0]["statement_id"], 0)
        series = payload["results"][0]["series"][0]
        self.assertEqual(series["name"], "cpu")
        self.assertEqual(series["columns"], ["time", "usage", "host"])
        self.assertEqual(series["values"], [
            ["2016-06-13T17:43:50.1004002Z", 1.5, "a"],
            ["2016-06-13T17:43:50.1004003Z", 2.5, "b"],
        ])

    def test_empty_result_follows_18_shape(self):
        status, payload = self.query("SELECT * FROM missing", "http_q")
        self.assertEqual(status, 200)
        self.assertEqual(payload, {"results": [{"statement_id": 0}]})
        status, payload = self.query("SELECT * FROM cpu WHERE host = 'zzz'", "http_q")
        self.assertEqual(status, 200)
        self.assertEqual(payload, {"results": [{"statement_id": 0}]})

    def test_where_and_order_limit(self):
        status, payload = self.query(
            "SELECT usage FROM cpu WHERE host = 'a' AND time >= "
            "'2016-06-13T17:43:50Z'", "http_q")
        self.assertEqual(status, 200)
        self.assertEqual(series_of(payload)["values"],
                         [["2016-06-13T17:43:50.1004002Z", 1.5]])
        status, payload = self.query(
            "SELECT usage FROM cpu ORDER BY time DESC LIMIT 1", "http_q")
        self.assertEqual(series_of(payload)["values"],
                         [["2016-06-13T17:43:50.1004003Z", 2.5]])
        status, payload = self.query(
            "SELECT usage FROM cpu ORDER BY time ASC LIMIT 1 OFFSET 1", "http_q")
        self.assertEqual(series_of(payload)["values"],
                         [["2016-06-13T17:43:50.1004003Z", 2.5]])

    def test_aggregates_over_http(self):
        status, payload = self.query(
            "SELECT count(usage), mean(usage), sum(usage), min(usage), max(usage), "
            "first(usage), last(usage) FROM cpu", "http_q")
        self.assertEqual(status, 200)
        series = series_of(payload)
        self.assertEqual(series["columns"],
                         ["time", "count", "mean", "sum", "min", "max", "first", "last"])
        self.assertEqual(series["values"], [[
            "2016-06-13T17:43:50.1004002Z", 2, 2.0, 4.0, 1.5, 2.5, 1.5, 2.5]])

    def test_epoch_parameter(self):
        status, payload = self.query(
            "SELECT usage FROM cpu LIMIT 1", "http_q", params={"epoch": "ns"})
        self.assertEqual(status, 200)
        self.assertEqual(series_of(payload)["values"][0][0], 1465839830100400200)
        status, payload = self.query(
            "SELECT usage FROM cpu LIMIT 1", "http_q", params={"epoch": "s"})
        self.assertEqual(series_of(payload)["values"][0][0], 1465839830)
        status, payload = self.query(
            "SHOW TAG VALUES FROM cpu WITH KEY = \"host\"", "http_q",
            params={"epoch": "ns"})
        self.assertEqual(status, 200)

    def test_invalid_epoch(self):
        status, payload = self.query("SELECT * FROM cpu", "http_q",
                                     params={"epoch": "weeks"})
        self.assertEqual(status, 400)
        self.assertEqual(payload["error"], 'invalid epoch "weeks"')

    def test_post_form_body(self):
        status, headers, raw = self.server.request(
            "POST", "/query", body="q=SELECT+count(usage)+FROM+cpu&db=http_q",
            headers={"Content-Type": "application/x-www-form-urlencoded"})
        self.assertEqual(status, 200, raw)
        series = series_of(json.loads(raw.decode("utf-8")))
        self.assertEqual(series["values"][0][1], 2)

    def test_post_body_wins_over_query_params(self):
        status, headers, raw = self.server.request(
            "POST", "/query", params={"q": "SELECT * FROM cpu", "db": "http_q"},
            body="q=SHOW+MEASUREMENTS&db=http_q",
            headers={"Content-Type": "application/x-www-form-urlencoded"})
        self.assertEqual(status, 200)
        series = series_of(json.loads(raw.decode("utf-8")))
        self.assertEqual(series["columns"], ["name"])

    def test_post_query_with_query_params_only(self):
        status, _, raw = self.server.request(
            "POST", "/query", params={"q": "SHOW DATABASES"})
        self.assertEqual(status, 200)
        self.assertIn("databases", raw.decode("utf-8"))

    def test_missing_query(self):
        status, _, raw = self.server.request("GET", "/query", params={"db": "http_q"})
        self.assertEqual(status, 400)
        self.assertEqual(json_of((status, {}, raw))["error"],
                         'missing required parameter "q"')
        status, payload = self.query("   ", "http_q")
        self.assertEqual(status, 400)
        self.assertEqual(payload["error"], 'missing required parameter "q"')

    def test_missing_db(self):
        status, payload = self.query("SELECT * FROM cpu")
        self.assertEqual(status, 400)
        self.assertEqual(payload["error"], "database name required")

    def test_database_not_found(self):
        status, payload = self.query("SELECT * FROM cpu", "ghost_db")
        self.assertEqual(status, 400)
        self.assertEqual(payload["error"], "database not found: ghost_db")
        self.assertEqual(payload["results"][0]["error"],
                         "database not found: ghost_db")

    def test_show_statements(self):
        status, payload = self.query("SHOW MEASUREMENTS", "http_q")
        self.assertEqual([row[0] for row in series_of(payload)["values"]],
                         ["cpu", "mem"])
        status, payload = self.query("SHOW TAG KEYS FROM cpu", "http_q")
        series = series_of(payload)
        self.assertEqual(series["name"], "cpu")
        self.assertEqual(series["values"], [["host"], ["region"]])
        status, payload = self.query("SHOW FIELD KEYS FROM cpu", "http_q")
        self.assertEqual(series_of(payload)["values"],
                         [["count", "integer"], ["usage", "float"]])
        status, payload = self.query(
            'SHOW TAG VALUES FROM cpu WITH KEY = "host"', "http_q")
        self.assertEqual(series_of(payload)["values"],
                         [["host", "a"], ["host", "b"]])

    def test_create_and_drop_database(self):
        status, payload = self.query("CREATE DATABASE http_created")
        self.assertEqual(status, 200)
        self.assertEqual(payload, {"results": [{"statement_id": 0}]})
        status, payload = self.query("SHOW DATABASES")
        self.assertIn(["http_created"], series_of(payload)["values"])
        status, payload = self.query("CREATE DATABASE http_created")
        self.assertEqual(status, 400)
        self.assertEqual(payload["error"], "database already exists: http_created")
        status, payload = self.query("DROP DATABASE http_created")
        self.assertEqual(status, 200)
        self.assertEqual(payload, {"results": [{"statement_id": 0}]})
        status, payload = self.query("DROP DATABASE http_created")
        self.assertEqual(status, 400)
        self.assertEqual(payload["error"], "database not found: http_created")

    def test_drop_measurement_and_delete(self):
        self.server.write("http_del", "a,host=x v=1 1\na,host=x v=2 2\nb v=3 3")
        status, payload = self.query("DELETE FROM a WHERE time >= 2", "http_del")
        self.assertEqual(status, 200)
        status, payload = self.query("SELECT v FROM a", "http_del")
        self.assertEqual([row[1] for row in series_of(payload)["values"]], [1.0])
        status, payload = self.query("DROP MEASUREMENT a", "http_del")
        self.assertEqual(status, 200)
        status, payload = self.query("SELECT v FROM a", "http_del")
        self.assertIsNone(series_of(payload))
        status, payload = self.query("SHOW MEASUREMENTS", "http_del")
        self.assertEqual(series_of(payload)["values"], [["b"]])

    def test_multiple_statements(self):
        status, payload = self.query(
            "CREATE DATABASE http_multi; SHOW DATABASES")
        self.assertEqual(status, 200)
        results = payload["results"]
        self.assertEqual([item["statement_id"] for item in results], [0, 1])
        self.assertNotIn("series", results[0])
        names = [row[0] for row in results[1]["series"][0]["values"]]
        self.assertIn("http_multi", names)

    def test_later_statement_error_reports_partial_results(self):
        status, payload = self.query(
            "CREATE DATABASE http_partial_stmt; SELECT * FROM cpu", "ghost_db")
        self.assertEqual(status, 400)
        self.assertIn("database not found: ghost_db", payload["error"])
        self.assertEqual(payload["results"][0]["statement_id"], 0)
        self.assertEqual(payload["results"][1]["statement_id"], 1)
        self.assertIn("database not found", payload["results"][1]["error"])

    def test_unsupported_syntax_is_400(self):
        cases = (
            ("SELECT mean(usage) FROM cpu GROUP BY time(1m)", "GROUP BY"),
            ("SELECT median(usage) FROM cpu", "不支持的函数"),
            ("SELECT usage FROM cpu WHERE host = 'a' OR host = 'b'", "OR"),
            ("SELECT * INTO other FROM cpu", "INTO"),
            ("SELEC * FROM cpu", "不支持的语句"),
            ("SELECT usage FROM cpu WHERE usage =~ /1/", "正则"),
            ("ALTER DATABASE http_q", "不支持的语句"),
        )
        for q, fragment in cases:
            status, payload = self.query(q, "http_q")
            self.assertEqual(status, 400, q)
            self.assertIn("error parsing query", payload["error"], q)
            self.assertIn(fragment, payload["error"], q)

    def test_keep_alive_reuses_connection(self):
        conn = http.client.HTTPConnection("127.0.0.1", self.server.port, timeout=5)
        try:
            for _ in range(3):
                conn.request("GET", "/ping", headers={"Connection": "keep-alive"})
                response = conn.getresponse()
                self.assertEqual(response.status, 204)
                response.read()
            conn.request("GET", "/query?db=http_q&q=SHOW+DATABASES",
                         headers={"Connection": "close"})
            response = conn.getresponse()
            self.assertEqual(response.status, 200)
            payload = json.loads(response.read().decode("utf-8"))
            self.assertIn("results", payload)
        finally:
            conn.close()


class ConsoleApiTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls) -> None:
        from tests.console.helper import ConsoleTestServer
        cls.server = ConsoleTestServer()

    @classmethod
    def tearDownClass(cls) -> None:
        cls.server.stop()

    def setUp(self) -> None:
        path = os.path.join(self.server.tmp, "influxdb.db")
        engine = InfluxEngine(path)
        try:
            points, error = parse_batch(
                "cpu,host=a v=1.5 1465839830100400200\n"
                "cpu,host=b v=2.5 1465839830100400300\n"
                "mem,host=a used=10i 1465839830100400400")
            self.assertIsNone(error)
            engine.write("metrics", points)
        finally:
            engine.close()

    def test_overview(self):
        status, payload = self.server.api("GET", "/api/influxdb/overview")
        self.assertEqual(status, 200, payload)
        data = payload["data"]
        self.assertEqual(data["databases"], [
            {"name": "metrics", "points": 3, "measurements": 2}])
        self.assertEqual((data["measurements"], data["points"]), (2, 3))
        self.assertEqual(data["dataFile"], "influxdb.db")
        self.assertGreater(data["dataSize"], 0)

    def test_measurements(self):
        status, payload = self.server.api(
            "GET", "/api/influxdb/measurements", query={"db": "metrics"})
        self.assertEqual(status, 200, payload)
        items = payload["data"]["measurements"]
        self.assertEqual([item["name"] for item in items], ["cpu", "mem"])
        self.assertEqual(items[0]["tagKeys"], ["host"])
        self.assertEqual(items[0]["fieldKeys"], [{"name": "v", "type": "float"}])
        self.assertEqual(items[0]["points"], 2)

    def test_points_paging(self):
        status, payload = self.server.api("GET", "/api/influxdb/points", query={
            "db": "metrics", "measurement": "cpu", "limit": 1, "offset": 0})
        self.assertEqual(status, 200, payload)
        data = payload["data"]
        self.assertEqual(data["total"], 2)
        self.assertEqual(len(data["points"]), 1)
        self.assertEqual(data["points"][0]["tags"], {"host": "a"})
        self.assertEqual(data["points"][0]["fields"], {"v": 1.5})
        status, payload = self.server.api("GET", "/api/influxdb/points", query={
            "db": "metrics", "measurement": "cpu", "limit": 5, "order": "desc"})
        hosts = [item["tags"]["host"] for item in payload["data"]["points"]]
        self.assertEqual(hosts, ["b", "a"])

    def test_points_missing_measurement(self):
        status, payload = self.server.api(
            "GET", "/api/influxdb/points", query={"db": "metrics"})
        self.assertEqual(status, 400)
        self.assertFalse(payload["ok"])

    def test_console_is_read_only(self):
        status, payload = self.server.api(
            "POST", "/api/influxdb/overview", body={"db": "metrics"})
        self.assertEqual(status, 405)
        self.assertFalse(payload["ok"])

    def test_static_page_served(self):
        status, headers, body = self.server.request("GET", "/influxdb/index.js")
        self.assertEqual(status, 200)
        self.assertIn("text/javascript", headers["content-type"])
        self.assertTrue(body)

    def test_overview_lists_influxdb(self):
        status, payload = self.server.api("GET", "/api/overview")
        self.assertEqual(status, 200)
        names = {item["name"] for item in payload["data"]["middleware"]}
        self.assertIn("influxdb", names)
        status, payload = self.server.api("GET", "/api/completeness")
        items = {item["name"]: item for item in payload["data"]["middlewares"]}
        self.assertIn("influxdb", items)
        self.assertIn(items["influxdb"]["status"], ("full", "partial", "none"))


if __name__ == "__main__":  # pragma: no cover
    unittest.main()
