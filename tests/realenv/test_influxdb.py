"""InfluxDB 双目标对比：同一份用例跑真实 InfluxDB 1.8 与 SQLiteAnything 模拟层。

只断言两边一致的客户端可观察行为（状态码、JSON 形状、列名集合、值、排序）；
``GROUP BY`` / 不支持函数的 400 属于模拟层自身的边界，留在 ``tests/influxdb``。

运行::

    $env:SQLITEANY_E2E_TARGET='sim';  python -m unittest tests.realenv.test_influxdb -v
    $env:SQLITEANY_E2E_TARGET='real'; python -m unittest tests.realenv.test_influxdb -v

约定：每个用例用 ``self.prefix`` 生成唯一的库名（下划线版，InfluxQL 里不用加引号），
``addCleanup`` 里 ``DROP DATABASE``，不碰别的数据。
"""
from __future__ import annotations

import http.client
import json
import unittest
import urllib.parse

from tests.realenv.harness import ParityCase


class InfluxDBParity(ParityCase):
    """裸 HTTP 用例：/ping、写入、查询、聚合、SHOW、DDL、错误路径。"""

    KINDS = ["influxdb"]

    # ------------------------------------------------------------ 工具

    def request(self, method: str, path: str, *, params: dict | None = None,
                body: bytes | str | None = None, headers: dict | None = None,
                timeout: float = 10.0):
        target = path
        if params:
            target += "?" + urllib.parse.urlencode(params)
        merged = {"Connection": "close"}
        merged.update(headers or {})
        payload = body.encode("utf-8") if isinstance(body, str) else body
        conn = http.client.HTTPConnection(self.host(), self.port(), timeout=timeout)
        try:
            conn.request(method, target, body=payload, headers=merged)
            response = conn.getresponse()
            raw = response.read()
            return (response.status,
                    {key.lower(): value for key, value in response.getheaders()},
                    raw)
        finally:
            conn.close()

    def write(self, db: str, body: str, **params):
        merged = {"db": db, **params}
        status, _, raw = self.request("POST", "/write", params=merged, body=body)
        return status, (json.loads(raw.decode("utf-8")) if raw else None)

    def query(self, db: str | None, q: str, **params):
        merged = {"q": q, **params}
        if db is not None:
            merged["db"] = db
        status, _, raw = self.request("GET", "/query", params=merged)
        return status, (json.loads(raw.decode("utf-8")) if raw else None)

    def new_db(self, suffix: str) -> str:
        db = f"{self.prefix.replace('-', '_')}_{suffix}"
        status, payload = self.query(None, f"CREATE DATABASE {db}")
        self.assertEqual(status, 200, payload)
        self.addCleanup(self._drop_db, db)
        return db

    def _drop_db(self, db: str) -> None:
        try:
            self.query(None, f"DROP DATABASE {db}")
        except Exception:  # noqa: BLE001 - 清理阶段不抛异常
            pass

    @staticmethod
    def series(payload: dict, index: int = 0) -> dict:
        return payload["results"][index]["series"][0]

    @staticmethod
    def rows(series: dict) -> list[dict]:
        columns = series["columns"]
        return [dict(zip(columns, row)) for row in series["values"]]

    @staticmethod
    def db_names(payload: dict) -> list[str]:
        """SHOW DATABASES 的库名列表（模拟层没有任何库时没有 series）。"""
        results = payload.get("results") or []
        series = (results[0].get("series") or []) if results else []
        return [row[0] for item in series for row in item["values"]]

    # ------------------------------------------------------------ 用例

    def test_ping(self):
        status, headers, body = self.request("GET", "/ping")
        self.assertEqual(status, 204)
        self.assertEqual(body, b"")
        self.assertIn("x-influxdb-version", headers)

    def test_write_and_select_roundtrip(self):
        db = self.new_db("rt")
        status, payload = self.write(
            db,
            'cpu,host=a,region=w usage=1.5,count=3i,ok=true,msg="hi" '
            "1465839830100400200\n"
            "cpu,host=b,region=w usage=2.5,count=4i 1465839830100400300\n")
        self.assertEqual(status, 204, payload)
        status, payload = self.query(db, "SELECT * FROM cpu ORDER BY time ASC")
        self.assertEqual(status, 200, payload)
        series = self.series(payload)
        self.assertEqual(series["name"], "cpu")
        self.assertEqual(set(series["columns"]),
                         {"time", "host", "region", "usage", "count", "ok", "msg"})
        rows = self.rows(series)
        self.assertEqual(len(rows), 2)
        self.assertEqual(rows[0]["time"], "2016-06-13T17:43:50.1004002Z")
        self.assertEqual(rows[0]["host"], "a")
        self.assertEqual(rows[0]["usage"], 1.5)
        self.assertEqual(rows[0]["count"], 3)
        self.assertIs(rows[0]["ok"], True)
        self.assertEqual(rows[0]["msg"], "hi")
        self.assertIsNone(rows[1]["msg"])
        self.assertEqual(rows[1]["time"], "2016-06-13T17:43:50.1004003Z")

    def test_escaping_and_empty_tag_set(self):
        db = self.new_db("esc")
        status, payload = self.write(
            db,
            r'weather\,station,host\ name=server\ 1 temp\ c=1.5,msg="a \"b\" c" 5'
            "\nplain v=2 6\n")
        self.assertEqual(status, 204, payload)
        status, payload = self.query(db, 'SELECT * FROM "weather,station"')
        row = self.rows(self.series(payload))[0]
        self.assertEqual(row["host name"], "server 1")
        self.assertEqual(row["temp c"], 1.5)
        self.assertEqual(row["msg"], 'a "b" c')
        status, payload = self.query(db, "SELECT v FROM plain")
        self.assertEqual(self.rows(self.series(payload))[0]["v"], 2.0)

    def test_precision_seconds(self):
        db = self.new_db("prec")
        status, payload = self.write(db, "m v=1 1465839830", precision="s")
        self.assertEqual(status, 204, payload)
        status, payload = self.query(db, "SELECT v FROM m")
        row = self.rows(self.series(payload))[0]
        self.assertEqual(row["time"], "2016-06-13T17:43:50Z")
        self.assertEqual(row["v"], 1.0)

    def test_field_types_and_field_keys(self):
        db = self.new_db("types")
        status, payload = self.write(
            db, 'm f=1.5,i=2i,b=false,s="txt" 10')
        self.assertEqual(status, 204, payload)
        status, payload = self.query(db, "SHOW FIELD KEYS FROM m")
        values = self.series(payload)["values"]
        self.assertEqual([tuple(item) for item in values], [
            ("b", "boolean"), ("f", "float"), ("i", "integer"), ("s", "string")])

    def test_where_filter_and_order_limit(self):
        db = self.new_db("where")
        self.write(db, "cpu,host=a v=1 10\ncpu,host=b v=2 20\ncpu,host=b v=3 30\n")
        status, payload = self.query(
            db, "SELECT v FROM cpu WHERE host = 'b' AND time >= 20")
        values = [row["v"] for row in self.rows(self.series(payload))]
        self.assertEqual(values, [2.0, 3.0])
        status, payload = self.query(
            db, "SELECT v FROM cpu WHERE host = 'b' AND time >= 20 "
                "ORDER BY time DESC LIMIT 1")
        self.assertEqual([row["v"] for row in self.rows(self.series(payload))], [3.0])
        status, payload = self.query(db, "SELECT v FROM cpu WHERE host != 'a'")
        self.assertEqual(len(self.rows(self.series(payload))), 2)

    def test_aggregates(self):
        db = self.new_db("agg")
        self.write(db, "m,host=a v=1.0 10\nm,host=a v=3.0 20\nm,host=b v=5.0 30\n")
        status, payload = self.query(
            db, "SELECT count(v), mean(v), sum(v), min(v), max(v) FROM m")
        row = self.rows(self.series(payload))[0]
        self.assertEqual(row["time"], "1970-01-01T00:00:00Z")
        self.assertEqual((row["count"], row["mean"], row["sum"], row["min"],
                          row["max"]), (3, 3.0, 9.0, 1.0, 5.0))
        status, payload = self.query(db, "SELECT first(v) FROM m")
        row = self.rows(self.series(payload))[0]
        self.assertEqual(row["first"], 1.0)
        self.assertEqual(row["time"], "1970-01-01T00:00:00.00000001Z")
        status, payload = self.query(db, "SELECT last(v) FROM m")
        row = self.rows(self.series(payload))[0]
        self.assertEqual(row["last"], 5.0)

    def test_epoch_parameter(self):
        db = self.new_db("epoch")
        self.write(db, "m v=1 1465839830100400200")
        status, payload = self.query(db, "SELECT v FROM m", epoch="ns")
        row = self.rows(self.series(payload))[0]
        self.assertEqual(row["time"], 1465839830100400200)
        status, payload = self.query(db, "SELECT v FROM m", epoch="s")
        row = self.rows(self.series(payload))[0]
        self.assertEqual(row["time"], 1465839830)

    def test_show_measurements_and_tag_keys(self):
        db = self.new_db("show")
        self.write(db, 'cpu,host=a,region=w v=1 10\nmem,host=a used=2i 20\n')
        status, payload = self.query(db, "SHOW MEASUREMENTS")
        names = [item[0] for item in self.series(payload)["values"]]
        self.assertEqual(names, ["cpu", "mem"])
        status, payload = self.query(db, "SHOW TAG KEYS FROM cpu")
        series = self.series(payload)
        self.assertEqual(series["name"], "cpu")
        self.assertEqual(series["columns"], ["tagKey"])
        self.assertEqual([item[0] for item in series["values"]], ["host", "region"])
        status, payload = self.query(db, 'SHOW TAG VALUES FROM cpu WITH KEY = "host"')
        series = self.series(payload)
        self.assertEqual(series["columns"], ["key", "value"])
        self.assertEqual([tuple(item) for item in series["values"]],
                         [("host", "a")])

    def test_show_databases_contains_db(self):
        db = self.new_db("dbs")
        status, payload = self.query(None, "SHOW DATABASES")
        self.assertIn(db, self.db_names(payload))

    def test_empty_result_shape(self):
        db = self.new_db("empty")
        status, payload = self.query(db, "SELECT * FROM nothing")
        self.assertEqual(status, 200)
        self.assertFalse(payload["results"][0].get("series"))
        status, payload = self.query(db, "SELECT count(v) FROM nothing")
        self.assertEqual(status, 200)
        self.assertFalse(payload["results"][0].get("series"))

    def test_delete_and_drop_measurement(self):
        db = self.new_db("del")
        self.write(db, "m,host=a v=1 10\nm,host=a v=2 20\nm,host=b v=3 30\n")
        status, payload = self.query(db, "DELETE FROM m WHERE host = 'a'")
        self.assertEqual(status, 200, payload)
        status, payload = self.query(db, "SELECT v FROM m")
        rows = self.rows(self.series(payload))
        self.assertEqual(len(rows), 1)
        self.assertEqual(rows[0]["v"], 3.0)
        status, payload = self.query(db, "DROP MEASUREMENT m")
        self.assertEqual(status, 200, payload)
        status, payload = self.query(db, "SELECT v FROM m")
        self.assertFalse(payload["results"][0].get("series"))
        status, payload = self.query(db, "SHOW MEASUREMENTS")
        self.assertFalse(payload["results"][0].get("series"))

    def test_drop_database(self):
        db = self.new_db("drop")
        self.write(db, "m v=1 1")
        status, payload = self.query(None, f"DROP DATABASE {db}")
        self.assertEqual(status, 200, payload)
        status, payload = self.query(None, "SHOW DATABASES")
        self.assertNotIn(db, self.db_names(payload))

    def test_bad_line_returns_400(self):
        db = self.new_db("bad")
        status, payload = self.write(db, "good v=1 1\nbadline\nlater v=2 2\n")
        self.assertEqual(status, 400)
        self.assertIn("unable to parse", payload["error"])
        status, payload = self.query(db, "SELECT v FROM good")
        self.assertEqual(len(self.rows(self.series(payload))), 1)
        status, payload = self.query(db, "SELECT v FROM later")
        self.assertFalse(payload["results"][0].get("series"))

    def test_write_missing_db_is_400(self):
        status, _, raw = self.request("POST", "/write", body="m v=1 1")
        self.assertEqual(status, 400)
        self.assertIn("error", json.loads(raw.decode("utf-8")))

    def test_post_query_form_body(self):
        db = self.new_db("post")
        self.write(db, "m v=1 10")
        status, _, raw = self.request(
            "POST", "/query",
            body=f"q=SELECT+v+FROM+m&db={db}",
            headers={"Content-Type": "application/x-www-form-urlencoded"})
        self.assertEqual(status, 200, raw)
        payload = json.loads(raw.decode("utf-8"))
        self.assertEqual(self.rows(self.series(payload))[0]["v"], 1.0)


if __name__ == "__main__":  # pragma: no cover
    unittest.main()
