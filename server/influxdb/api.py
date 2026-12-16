"""InfluxDB 1.8 HTTP API 子集：``/ping`` ``/health`` ``/write`` ``/query``。

路由（其余一律 404 JSON，方法不匹配 405 JSON）：

- ``GET|HEAD /ping`` → 204，带 ``X-Influxdb-Version: 1.8.10``；
- ``GET /health`` → 200 JSON（InfluxDB 1.8 的 ``/health`` 形态）；
- ``POST /write?db=<db>[&precision=ns|u|ms|s|m|h]`` → 204 / 400
  body 是 line protocol，支持 ``Content-Encoding: gzip``；``u`` ``p`` ``rp``
  ``consistency`` 参数接受但忽略（无鉴权、无 retention policy）；
- ``GET|POST /query?db=<db>&q=<InfluxQL>[&epoch=ns|u|ms|s|m|h]`` → 200 / 400
  POST 的 body 可以是 ``application/x-www-form-urlencoded``（``q=...&db=...``）。

错误响应统一 ``{"error": "..."}`` + HTTP 400（含语法错、不支持的语法/函数、库不存在）。
帧层错误（坏请求行 / body 超限 / 头部超限）由 :func:`error_response` 转成同样形态。
"""
from __future__ import annotations

import gzip
import json
from urllib.parse import parse_qs

from ..s3.http import HttpResponse, Request
from .engine import InfluxEngine, normalize_epoch
from .errors import InfluxError
from .lineprotocol import normalize_precision, parse_batch
from .query import parse_query

__all__ = ["VERSION", "dispatch", "error_response", "json_response"]

#: 对外声明的 InfluxDB 版本（客户端用它判断能力；``influxdb`` Python 客户端 5.x 认 1.8）
VERSION = "1.8.10"
#: 产品名（与真实 InfluxDB 1.8 OSS 的 ``X-Influxdb-Build`` 对齐）
BUILD = "OSS"

_JSON_TYPE = "application/json"
_VERSION_HEADERS = {
    "X-Influxdb-Version": VERSION,
    "X-Influxdb-Build": BUILD,
}


# ---------------------------------------------------------------- 响应辅助


def json_response(status: int, payload, *, headers: dict | None = None) -> HttpResponse:
    """JSON 响应：恒带版本头。"""
    body = json.dumps(payload, ensure_ascii=False,
                      separators=(",", ":")).encode("utf-8")
    merged = dict(_VERSION_HEADERS)
    merged.update(headers or {})
    return HttpResponse(status=status, body=body, content_type=_JSON_TYPE,
                        headers=merged)


def empty_response(status: int, *, headers: dict | None = None) -> HttpResponse:
    """无 body 响应（204）：不带 Content-Type，只带版本头。"""
    merged = dict(_VERSION_HEADERS)
    merged.update(headers or {})
    return HttpResponse(status=status, body=b"", content_type="", headers=merged)


def error_response(exc, *, status: int | None = None) -> HttpResponse:
    """业务错误 / 帧错误 → 400 JSON ``{"error": "..."}``。"""
    code = int(status if status is not None else getattr(exc, "status", 400) or 400)
    message = getattr(exc, "message", None) or getattr(exc, "reason", None) or str(exc)
    return json_response(code, {"error": message})


# ---------------------------------------------------------------- 路由


def dispatch(engine: InfluxEngine, middleware, request: Request) -> HttpResponse:
    """一条 HTTP 请求 → 一个响应。"""
    path = request.path or "/"
    method = (request.method or "").upper()
    if path == "/ping":
        if method not in ("GET", "HEAD"):
            return _method_not_allowed("GET, HEAD")
        return empty_response(204)
    if path == "/health":
        if method != "GET":
            return _method_not_allowed("GET")
        return json_response(200, {
            "name": "influxdb",
            "message": "ready for queries and writes",
            "status": "pass",
            "checks": [],
            "version": VERSION,
            "commit": "sqliteanything",
        })
    if path == "/write":
        if method != "POST":
            return _method_not_allowed("POST")
        return _handle_write(engine, middleware, request)
    if path == "/query":
        if method not in ("GET", "POST"):
            return _method_not_allowed("GET, POST")
        return _handle_query(engine, middleware, request)
    return json_response(404, {"error": f"not found: {path}"})


def _method_not_allowed(allow: str) -> HttpResponse:
    return json_response(405, {"error": "method not allowed"},
                         headers={"Allow": allow})


def _query_params(request: Request) -> dict[str, str]:
    """query string → 单值字典（重复 key 取第一个）。"""
    out: dict[str, str] = {}
    for key, values in request.query().items():
        if values:
            out[key] = values[0]
    return out


def _form_params(request: Request) -> dict[str, str]:
    """POST body 是表单时解析成字典；不是表单/解不开就返回空。"""
    body = request.body or b""
    if not body:
        return {}
    content_type = (request.header("content-type") or "").lower()
    if "json" in content_type:
        return {}
    try:
        text = body.decode("utf-8")
    except UnicodeDecodeError:
        return {}
    out: dict[str, str] = {}
    for key, values in parse_qs(text, keep_blank_values=True).items():
        if values:
            out[key] = values[0]
    return out


# ---------------------------------------------------------------- /write


def _decode_body(request: Request) -> bytes:
    """按 ``Content-Encoding`` 解请求体；只支持 gzip / identity。"""
    body = request.body or b""
    encoding = (request.header("content-encoding") or "").strip().lower()
    if encoding in ("", "identity"):
        return body
    if encoding == "gzip":
        try:
            return gzip.decompress(body)
        except (OSError, EOFError) as exc:
            raise InfluxError(f"unable to decode gzip body: {exc}") from None
    raise InfluxError(f"unsupported content encoding: {encoding}")


def _handle_write(engine: InfluxEngine, middleware, request: Request) -> HttpResponse:
    params = _query_params(request)
    db = params.get("db") or ""
    if not db:
        return json_response(400, {"error": "database is required"})
    try:
        precision = normalize_precision(params.get("precision"))
    except ValueError:
        return json_response(
            400, {"error": f'invalid precision "{params.get("precision")}"'})
    points = []
    try:
        body = _decode_body(request)
        try:
            text = body.decode("utf-8")
        except UnicodeDecodeError as exc:
            raise InfluxError(f"unable to parse: body is not valid UTF-8: {exc}") from None
        # 库不存在自动建（即使这一批 0 个点 / 后续语法错，InfluxDB 1.8 也是先建库）
        engine.ensure_database(db)
        points, error = parse_batch(text, precision=precision)
        if points:
            engine.write(db, points)
        if error is not None:
            # 坏行之前的点已写入（与真实 InfluxDB 1.8 的逐行行为一致）
            return error_response(error)
    except InfluxError as exc:
        return error_response(exc)
    if middleware is not None:
        middleware.writes += len(points)
    return empty_response(204)


# ---------------------------------------------------------------- /query


def _handle_query(engine: InfluxEngine, middleware, request: Request) -> HttpResponse:
    params = _query_params(request)
    if request.method == "POST":
        # Go 的 FormValue 语义：POST 表单参数优先于 query string
        params.update(_form_params(request))
    q = params.get("q")
    if q is None or not q.strip():
        return json_response(400, {"error": 'missing required parameter "q"'})
    db = params.get("db") or None
    try:
        epoch = normalize_epoch(params.get("epoch"))
    except ValueError:
        return json_response(400, {"error": f'invalid epoch "{params.get("epoch")}"'})
    try:
        statements = parse_query(q)
    except InfluxError as exc:
        return error_response(exc)
    results: list[dict] = []
    for index, statement in enumerate(statements):
        try:
            result = engine.execute_statement(db, statement, epoch=epoch)
        except InfluxError as exc:
            results.append({"statement_id": index, "error": exc.message})
            return json_response(400, {"error": exc.message, "results": results})
        entry = {"statement_id": index}
        entry.update(result)
        results.append(entry)
    if middleware is not None:
        middleware.queries += 1
    return json_response(200, {"results": results})
