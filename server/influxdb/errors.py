"""InfluxDB 1.8 HTTP 子集的错误类型。

InfluxDB 的错误响应形态很简单：非 2xx 时 JSON 体形如 ``{"error": "..."}``。
本模块只负责给「业务错误」带上 HTTP 状态码与可读文案，具体怎么写响应体由
:mod:`server.influxdb.api` 决定。

约定：

- ``status`` 是 HTTP 状态码（本实现一律用 400，不假装成功）；
- fix 真实 InfluxDB 有时把语句级错误塞进 ``results[].error`` 且 HTTP 仍是 200，
  这里统一改成 400 + 顶层 ``error``，客户端 ``influxdb`` 会直接抛异常（见 docs）。
"""
from __future__ import annotations


class InfluxError(Exception):
    """InfluxDB 业务错误：HTTP 状态码 + 可读消息。"""

    def __init__(self, message: str, *, status: int = 400) -> None:
        super().__init__(message)
        self.status = int(status)
        self.message = message


class QueryError(InfluxError):
    """InfluxQL 语法/不支持语句错误（文案对齐真实 Influx 的 ``error parsing query``）。"""

    def __init__(self, detail: str) -> None:
        super().__init__(f"error parsing query: {detail}", status=400)


class LineProtocolError(InfluxError):
    """line protocol 单行解析错误（文案对齐真实 Influx 的 ``unable to parse '...'``）。"""

    def __init__(self, line: str, detail: str) -> None:
        super().__init__(f"unable to parse '{line}': {detail}", status=400)
