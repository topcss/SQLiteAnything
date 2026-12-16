"""控制台 API：只读概览 / KV 列表 / 过期过滤 / 只读约束 / 静态页面。"""
from __future__ import annotations

import base64
import json
import unittest
from types import SimpleNamespace

from server.console.base import ApiError
from server.console.memcached import handle
from server.s3.http import Request
from tests.console.helper import ConsoleTestServer
from tests.memcached.helper import MemcachedTestServer


def make_request(method: str, path: str, *, query: str = "", body=None) -> Request:
    raw_body = b"" if body is None else json.dumps(body).encode("utf-8")
    return Request(method=method, target=path + (f"?{query}" if query else ""),
                   raw_path=path, path=path, raw_query=query, body=raw_body)


def payload_of(response):
    return json.loads(response.body.decode("utf-8"))["data"]


class ConsoleMemcachedTests(unittest.TestCase):
    def setUp(self) -> None:
        self.server = MemcachedTestServer()
        self.console = SimpleNamespace(data_dir=self.server.tmp,
                                       targets={"memcached": self.server.port})

    def tearDown(self) -> None:
        self.server.stop()

    def test_overview_and_items(self):
        with self.server.client() as client:
            client.store("set", "alpha", b"hello", flags=7)
            client.store("set", "beta", b"world", exptime=100)
        overview = payload_of(handle(
            self.console, make_request("GET", "/api/memcached/overview")))
        self.assertTrue(overview["readOnly"])
        self.assertEqual(overview["items"], 2)
        self.assertEqual(overview["bytes"], 10)
        self.assertEqual(overview["port"], self.server.port)
        self.assertEqual(overview["maxValueBytes"], 1024 * 1024)
        listing = payload_of(handle(
            self.console, make_request("GET", "/api/memcached/items")))
        self.assertEqual(listing["total"], 2)
        self.assertEqual([item["key"] for item in listing["items"]], ["alpha", "beta"])
        alpha = listing["items"][0]
        self.assertEqual(alpha["flags"], 7)
        self.assertEqual(alpha["bytes"], 5)
        self.assertEqual(alpha["value"]["text"], "hello")
        self.assertEqual(alpha["ttl"], -1)
        self.assertGreater(listing["items"][1]["ttl"], 0)

    def test_prefix_binary_and_preview_truncation(self):
        binary_value = b"\xff\x00\x01" * 500
        with self.server.client() as client:
            client.store("set", "demo:one", b"12345")
            client.store("set", "other", binary_value, flags=9)
        listing = payload_of(handle(
            self.console, make_request("GET", "/api/memcached/items",
                                       query="prefix=demo:")))
        self.assertEqual(listing["returned"], 1)
        self.assertEqual(listing["items"][0]["key"], "demo:one")
        self.assertEqual(listing["total"], 2)
        all_items = payload_of(handle(
            self.console, make_request("GET", "/api/memcached/items")))["items"]
        binary = next(item for item in all_items if item["key"] == "other")
        self.assertTrue(binary["value"]["binary"])
        self.assertTrue(binary["value"]["truncated"])
        self.assertEqual(binary["bytes"], 1500)
        self.assertEqual(
            base64.b64decode(binary["value"]["base64"]), binary_value[:1024])
        # 超过 limit 时按 limit 截断
        limited = payload_of(handle(
            self.console, make_request("GET", "/api/memcached/items", query="limit=1")))
        self.assertEqual(limited["returned"], 1)

    def test_expired_items_hidden(self):
        with self.server.client() as client:
            client.store("set", "gone", b"x", exptime=1)
            client.store("set", "stay", b"y")
        import time
        time.sleep(1.15)
        overview = payload_of(handle(
            self.console, make_request("GET", "/api/memcached/overview")))
        self.assertEqual(overview["items"], 1)
        listing = payload_of(handle(
            self.console, make_request("GET", "/api/memcached/items")))
        self.assertEqual([item["key"] for item in listing["items"]], ["stay"])

    def test_read_only_contract(self):
        with self.assertRaises(ApiError) as ctx:
            handle(self.console, make_request("POST", "/api/memcached/items",
                                              body={"key": "x"}))
        self.assertEqual(ctx.exception.status, 405)
        with self.assertRaises(ApiError) as ctx:
            handle(self.console, make_request("DELETE", "/api/memcached/key"))
        self.assertEqual(ctx.exception.status, 405)
        with self.assertRaises(ApiError) as ctx:
            handle(self.console, make_request("GET", "/api/memcached/unknown"))
        self.assertEqual(ctx.exception.status, 404)

    def test_http_static_page_and_api(self):
        with ConsoleTestServer() as server:
            status, headers, body = server.request("GET", "/memcached/index.js")
            self.assertEqual(status, 200)
            self.assertIn("text/javascript", headers["content-type"])
            self.assertIn(b"/api/memcached/overview", body)
            status, payload = server.api("GET", "/api/memcached/overview")
            self.assertEqual(status, 200, payload)
            self.assertTrue(payload["data"]["readOnly"])
            status, payload = server.api("GET", "/api/memcached/items")
            self.assertEqual(status, 200, payload)
            self.assertEqual(payload["data"]["items"], [])


if __name__ == "__main__":  # pragma: no cover
    unittest.main()
