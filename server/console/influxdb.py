"""控制台的 InfluxDB（时序库）只读 API：库 → measurement → 原始点浏览。

控制台直接读项目数据目录下的 ``influxdb.db``（与 ``--influxdb`` 服务同一个文件），
只做只读浏览，不提供写入/删除（写走 HTTP ``/write``，管理语句走 ``/query``）。

路径：

    GET /api/influxdb/overview
    GET /api/influxdb/measurements?db=<db>
    GET /api/influxdb/points?db=<db>&measurement=<m>&limit=50&offset=0&order=asc|desc
"""
from __future__ import annotations

import os

from ..influxdb.engine import InfluxEngine
from ..influxdb.errors import InfluxError
from ..s3.http import HttpResponse, Request
from .base import ApiError, fail, ok, query, query_int

__all__ = ["handle"]


def handle(middleware, request: Request) -> HttpResponse:
    path = request.path or ""
    parts = [part for part in path.strip("/").split("/") if part]
    if len(parts) < 2 or parts[0] != "api" or parts[1] != "influxdb":
        raise ApiError("未知 InfluxDB 接口", status=404, code="NotFound")
    method = (request.method or "GET").upper()
    if method != "GET":
        raise ApiError("InfluxDB 控制台只读，只支持 GET", status=405,
                       code="MethodNotAllowed")
    action = "/".join(parts[2:])
    try:
        if action == "overview":
            return _overview(middleware)
        if action == "measurements":
            return _measurements(middleware, query(request, "db", ""))
        if action == "points":
            return _points(middleware, request)
    except InfluxError as exc:
        return fail(exc.message, status=exc.status, code="InfluxError")
    raise ApiError("未知 InfluxDB 接口", status=404, code="NotFound")


def _db_path(middleware) -> str:
    return os.path.join(os.path.abspath(middleware.data_dir), "influxdb.db")


def _open(middleware) -> InfluxEngine | None:
    path = _db_path(middleware)
    if not os.path.exists(path):
        return None
    return InfluxEngine(path, create=False)


def _overview(middleware) -> HttpResponse:
    path = _db_path(middleware)
    size = os.path.getsize(path) if os.path.exists(path) else 0
    engine = _open(middleware)
    if engine is None:
        return ok({"databases": [], "measurements": 0, "points": 0,
                   "dataFile": "influxdb.db", "dataSize": 0})
    try:
        data = engine.overview()
    finally:
        engine.close()
    data.update({"dataFile": "influxdb.db", "dataSize": size})
    return ok(data)


def _measurements(middleware, db: str) -> HttpResponse:
    engine = _open(middleware)
    if engine is None:
        return ok({"db": db, "measurements": []})
    try:
        databases = engine.list_databases()
        target = db or (databases[0] if databases else "")
        items = engine.measurements(target) if target else []
    finally:
        engine.close()
    return ok({"db": target, "databases": databases, "measurements": items})


def _points(middleware, request: Request) -> HttpResponse:
    db = query(request, "db", "")
    measurement = query(request, "measurement", "")
    limit = max(1, min(500, query_int(request, "limit", 50)))
    offset = max(0, query_int(request, "offset", 0))
    order = query(request, "order", "asc").lower()
    if not measurement:
        raise ApiError("缺少 measurement 参数", status=400, code="InvalidArgument")
    engine = _open(middleware)
    if engine is None:
        raise ApiError(f"数据库不存在：{db}", status=404, code="NotFound")
    try:
        databases = engine.list_databases()
        target = db or (databases[0] if databases else "")
        data = engine.read_points(target, measurement, limit=limit,
                                  offset=offset, desc=order == "desc")
    finally:
        engine.close()
    data.update({"db": target, "measurement": measurement})
    return ok(data)
