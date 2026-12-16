"""InfluxDB 端到端用例：真子进程 + 真端口（原始 HTTP / 真实 influxdb 客户端）。

- 原始 HTTP 部分（:class:`InfluxDBE2E`）只用标准库，任何环境都跑；
- 真实 ``influxdb`` Python 客户端部分（:class:`InfluxDBClientE2E`）在装了 1.8 风格
  ``influxdb`` 包（5.x）时自动启用，没装就 SKIP；用临时 venv 跑法见 docs/influxdb.md。
"""
from __future__ import annotations

import json
import unittest
import urllib.parse

from tests.e2e.harness import SingleServeCase, http_call

try:  # 真实的 InfluxDB 1.8 Python 客户端（可选）
    from influxdb import InfluxDBClient  # type: ignore
    from influxdb.exceptions import InfluxDBClientError  # type: ignore
except Exception:  # noqa: BLE001 - 没装就跳过客户端用例
    InfluxDBClient = None  # type: ignore
    InfluxDBClientError = Exception  # type: ignore


def json_of(response):
    return json.loads(response[2].decode("utf-8")) if response[2] else None


class InfluxDBE2E(SingleServeCase):
    KIND = "influxdb"
    VERBOSE = True

    def write(self, db: str, body: str, **params):
        query = {"db": db, **params}
        return http_call(self.port, "POST",
                         "/write?" + urllib.parse.urlencode(query),
                         body=body.encode("utf-8"))

    def query(self, q: str, db: str | None = None, **params):
        merged = {"q": q, **params}
        if db is not None:
            merged["db"] = db
        status, _, body = http_call(
            self.port, "GET", "/query?" + urllib.parse.urlencode(merged))
        return status, json.loads(body.decode("utf-8")) if body else None

    def test_ping_and_health(self):
        status, headers, body = http_call(self.port, "GET", "/ping")
        self.assertEqual(status, 204)
        self.assertEqual(body, b"")
        self.assertEqual(headers["x-influxdb-version"], "1.8.10")
        status, _, body = http_call(self.port, "GET", "/health")
        self.assertEqual(status, 200)
        self.assertEqual(json_of((status, {}, body))["status"], "pass")

    def test_write_query_roundtrip(self):
        db = f"{self.prefix}_rt"
        status, _, body = self.write(
            db,
            'cpu,host=a,region=w usage=1.5,count=3i,ok=true,msg="hi" '
            "1465839830100400200\n"
            "cpu,host=b,region=w usage=2.5,count=4i 1465839830100400300\n")
        self.assertEqual((status, body), (204, b""))
        status, payload = self.query("SELECT * FROM cpu", db)
        self.assertEqual(status, 200)
        series = payload["results"][0]["series"][0]
        self.assertEqual(series["name"], "cpu")
        self.assertEqual(series["columns"],
                         ["time", "count", "host", "msg", "ok", "region", "usage"])
        self.assertEqual(series["values"][0],
                         ["2016-06-13T17:43:50.1004002Z", 3, "a", "hi", True,
                          "w", 1.5])
        status, payload = self.query(
            "SELECT count(usage), mean(usage) FROM cpu WHERE region = 'w'", db)
        self.assertEqual(status, 200)
        row = payload["results"][0]["series"][0]["values"][0]
        self.assertEqual((row[1], row[2]), (2, 2.0))
        status, payload = self.query(
            "SHOW TAG KEYS FROM cpu", db)
        self.assertEqual(payload["results"][0]["series"][0]["values"],
                         [["host"], ["region"]])
        status, payload = self.query(
            'SHOW TAG VALUES FROM cpu WITH KEY = "host"', db)
        self.assertEqual(payload["results"][0]["series"][0]["values"],
                         [["host", "a"], ["host", "b"]])

    def test_ddl_and_delete(self):
        db = f"{self.prefix}_ddl"
        quoted = f'"{db}"'
        status, payload = self.query(f"CREATE DATABASE {quoted}")
        self.assertEqual(status, 200, payload)
        status, _, _ = self.write(db, "m,host=a v=1 10\nm,host=a v=2 20\nm,host=b v=3 30")
        self.assertEqual(status, 204)
        status, payload = self.query(f"DELETE FROM m WHERE host = 'a'", db)
        self.assertEqual(status, 200, payload)
        status, payload = self.query("SELECT * FROM m", db)
        self.assertEqual(len(payload["results"][0]["series"][0]["values"]), 1)
        status, payload = self.query("DROP MEASUREMENT m", db)
        self.assertEqual(status, 200, payload)
        status, payload = self.query("SELECT * FROM m", db)
        self.assertEqual(payload, {"results": [{"statement_id": 0}]})
        status, payload = self.query(f"DROP DATABASE {quoted}")
        self.assertEqual(status, 200, payload)
        status, payload = self.query("SHOW DATABASES")
        names = [row[0] for row in payload["results"][0]["series"][0]["values"]]
        self.assertNotIn(db, names)

    def test_bad_write_is_400(self):
        db = f"{self.prefix}_bad"
        status, _, body = self.write(db, "ok,host=a v=1 1\nbroken line\nlater v=2 2\n")
        self.assertEqual(status, 400)
        payload = json_of((status, {}, body))
        self.assertIn("unable to parse", payload["error"])
        status, payload = self.query("SELECT * FROM ok", db)
        self.assertEqual(len(payload["results"][0]["series"][0]["values"]), 1)
        status, payload = self.query("SELECT * FROM later", db)
        self.assertEqual(payload, {"results": [{"statement_id": 0}]})

    def test_gzip_write(self):
        import gzip
        db = f"{self.prefix}_gzip"
        body = gzip.compress(b"m,host=a v=1.5 1465839830100400200")
        status, _, _ = http_call(
            self.port, "POST", f"/write?db={db}", body=body,
            headers={"Content-Encoding": "gzip"})
        self.assertEqual(status, 204)
        status, payload = self.query("SELECT v FROM m", db)
        self.assertEqual(payload["results"][0]["series"][0]["values"][0][1], 1.5)

    def test_persistence_across_restart(self):
        db = f"{self.prefix}_persist"
        status, _, _ = self.write(db, "m,host=a v=42.5 1465839830100400200")
        self.assertEqual(status, 204)
        self.serve.restart(self.KIND)
        self.port = self.serve.port(self.KIND)
        self.rebaseline()
        status, payload = self.query("SELECT v FROM m", db)
        self.assertEqual(status, 200)
        self.assertEqual(payload["results"][0]["series"][0]["values"][0][1], 42.5)

    def test_connection_log(self):
        self.log.wait_connected(1, timeout=5)
        http_call(self.port, "GET", "/ping")
        self.log.wait_disconnected(1, timeout=5)
        self.assertGreaterEqual(self.conn_delta(), 1)


@unittest.skipUnless(InfluxDBClient is not None,
                     "未安装 influxdb 客户端（pip install influxdb）")
class InfluxDBClientE2E(SingleServeCase):
    """用真实 ``influxdb`` Python 客户端（1.8 API）打服务端。"""

    KIND = "influxdb"

    def client(self, db: str | None = None):
        return InfluxDBClient(host="127.0.0.1", port=self.port, database=db,
                              timeout=10)

    def test_client_full_flow(self):
        db = f"{self.prefix}_client"
        client = self.client()
        try:
            client.create_database(db)
            names = {item["name"] for item in client.get_list_database()}
            self.assertIn(db, names)
            client.switch_database(db)
            client.write_points([
                {"measurement": "cpu", "tags": {"host": "a", "region": "w"},
                 "fields": {"usage": 1.5, "count": 3, "ok": True},
                 "time": 1465839830},
                {"measurement": "cpu", "tags": {"host": "b", "region": "w"},
                 "fields": {"usage": 2.5, "count": 4},
                 "time": 1465839831},
            ], time_precision="s")
            result = client.query("SELECT * FROM cpu ORDER BY time ASC")
            points = list(result.get_points())
            self.assertEqual(len(points), 2)
            self.assertEqual(points[0]["host"], "a")
            self.assertEqual(points[0]["usage"], 1.5)
            self.assertEqual(points[1]["count"], 4)
            raw = client.query("SELECT usage FROM cpu WHERE host = 'a'").raw
            values = raw["series"][0]["values"]
            self.assertEqual(values, [["2016-06-13T17:43:50Z", 1.5]])
            agg = client.query("SELECT count(usage), mean(usage) FROM cpu")
            row = list(agg.get_points())[0]
            self.assertEqual((row["count"], row["mean"]), (2, 2.0))
            measurements = {item["name"] for item in client.get_list_measurements()}
            self.assertIn("cpu", measurements)
            tags = list(client.query('SHOW TAG VALUES FROM cpu WITH KEY = "host"')
                        .get_points())
            self.assertEqual([item["value"] for item in tags], ["a", "b"])
            # 原始 line protocol 写入（带转义与空行）
            client.write_points(
                ['disk,host=a path="c:\\\\tmp",used=10i 1465839832000000000',
                 "",
                 "disk,host=b used=20i 1465839833000000000"],
                protocol="line", time_precision="n")
            rows = list(client.query("SELECT * FROM disk ORDER BY time ASC")
                        .get_points())
            self.assertEqual(len(rows), 2)
            self.assertEqual(rows[0]["path"], "c:\\tmp")
            # 错误路径：不支持的函数 / 坏行都抛客户端异常
            with self.assertRaises(InfluxDBClientError):
                client.query("SELECT median(usage) FROM cpu")
            with self.assertRaises(InfluxDBClientError):
                client.write_points(["not a valid line"], protocol="line")
            client.drop_measurement("cpu")
            result = client.query("SELECT * FROM cpu")
            self.assertFalse(result.raw.get("series"))
        finally:
            client.drop_database(db)
            client.close()

    def test_client_ping(self):
        client = self.client()
        try:
            # influxdb 5.3.2 的 ping() 直接返回 X-Influxdb-Version 头
            self.assertEqual(client.ping(), "1.8.10")
        finally:
            client.close()


if __name__ == "__main__":  # pragma: no cover
    unittest.main()
