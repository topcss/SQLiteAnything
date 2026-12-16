"""InfluxDB 测试脚手架：临时目录 + 随机端口的真 HTTP 服务。"""
from __future__ import annotations

import http.client
import json
import os
import shutil
import sys
import tempfile
import time
import urllib.parse

ROOT = os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
if ROOT not in sys.path:
    sys.path.insert(0, ROOT)

from server.daemon import Server  # noqa: E402


class InfluxTestServer:
    """一个临时 InfluxDB 兼容服务（独立 SQLite 文件）。"""

    def __init__(self, **config) -> None:
        from server.influxdb import InfluxDBMiddleware

        self.tmp = tempfile.mkdtemp(prefix="sqliteany_influxdb_")
        options = {"data_dir": self.tmp, "port": 0}
        options.update(config)
        self.middleware = InfluxDBMiddleware(options)
        self.server = Server(self.middleware, bind="127.0.0.1", port=0)
        self.port = self.server.start()
        self.middleware.port = self.port

    @property
    def url(self) -> str:
        return f"http://127.0.0.1:{self.port}"

    def request(self, method: str, path: str, *,
                params: dict | None = None,
                body: bytes | str | None = None,
                headers: dict | None = None,
                timeout: float = 15.0) -> tuple[int, dict, bytes]:
        """发一条请求；``params`` 走 query，``body`` 原样发。"""
        target = path
        if params:
            target += ("&" if "?" in target else "?") + urllib.parse.urlencode(params)
        merged = {"Connection": "close"}
        merged.update(headers or {})
        payload = body.encode("utf-8") if isinstance(body, str) else body
        conn = http.client.HTTPConnection("127.0.0.1", self.port, timeout=timeout)
        try:
            conn.request(method, target, body=payload, headers=merged)
            response = conn.getresponse()
            raw = response.read()
            return (response.status,
                    {key.lower(): value for key, value in response.getheaders()},
                    raw)
        finally:
            conn.close()

    def write(self, db: str, body: bytes | str, *, precision: str | None = None,
              **kwargs) -> tuple[int, dict, bytes]:
        """``POST /write?db=...``。"""
        params = {"db": db}
        if precision is not None:
            params["precision"] = precision
        return self.request("POST", "/write", params=params, body=body, **kwargs)

    def query(self, q: str, db: str | None = None, *, method: str = "GET",
              params: dict | None = None, timeout: float = 15.0):
        """``/query``：返回 ``(status, 解析后的 JSON 或 None)``。"""
        merged = {"q": q}
        if db is not None:
            merged["db"] = db
        merged.update(params or {})
        status, _, body = self.request(method, "/query", params=merged,
                                       timeout=timeout)
        return status, json.loads(body.decode("utf-8")) if body else None

    def stop(self) -> None:
        self.server.shutdown()
        deadline = time.time() + 2.0
        while getattr(self.middleware, "connections", 0) > 0 and time.time() < deadline:
            time.sleep(0.01)
        shutil.rmtree(self.tmp, ignore_errors=True)

    def __enter__(self) -> "InfluxTestServer":
        return self

    def __exit__(self, *exc) -> None:
        self.stop()


def json_of(response: tuple[int, dict, bytes]):
    return json.loads(response[2].decode("utf-8"))


def series_of(payload: dict, index: int = 0) -> dict | None:
    """取 ``results[index]`` 的第一个 series（没有返回 None）。"""
    results = payload.get("results") or []
    if index >= len(results):
        return None
    series = results[index].get("series") or []
    return series[0] if series else None
