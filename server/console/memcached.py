"""控制台的 Memcached API：只读概览与 KV 列表。

控制台只读 ``data/memcached.db``（WAL 下不阻塞业务写），不提供写入接口——
写入请走 Memcached 协议端口（set/add/...）。列表过滤已过期与延迟 flush
生效的旧数据，二进制 key/value 同时给出 base64。
"""
from __future__ import annotations

import base64
import os

from ..memcached.engine import MemcachedEngine, now_ms
from ..s3.http import HttpResponse, Request
from .base import ApiError, fail, ok, query, query_int

__all__ = ["handle"]

#: 一次最多列多少条（只读预览）
MAX_ITEMS = 1000
#: 单条 value 预览字节数（避免大对象把控制台响应撑爆）
MAX_PREVIEW = 1024
#: 与 MemcachedMiddleware.default_port 一致
DEFAULT_MEMCACHED_PORT = 11211


def handle(middleware, request: Request) -> HttpResponse:
    path = request.path or ""
    parts = [part for part in path.strip("/").split("/") if part]
    if len(parts) < 2 or parts[0] != "api" or parts[1] != "memcached":
        raise ApiError("未知 Memcached 接口", status=404, code="NotFound")
    try:
        return _route(middleware, request, parts[2:])
    except (ValueError, TypeError) as exc:
        return fail(str(exc), status=400, code="InvalidArgument")


def _route(middleware, request: Request, parts: list[str]) -> HttpResponse:
    action = "/".join(parts)
    method = request.method
    if action == "overview" and method == "GET":
        return _overview(middleware)
    if action == "items" and method == "GET":
        return _items(middleware, request)
    # 只读控制台：不支持写/删除接口，明确 404/405
    if parts and parts[0] in ("items", "key") and method != "GET":
        raise ApiError("Memcached 控制台只提供只读接口；写操作请走 11211 协议端口",
                       status=405, code="MethodNotAllowed")
    raise ApiError("未知 Memcached 接口", status=404, code="NotFound")


def _path(middleware) -> str:
    return os.path.join(os.path.abspath(middleware.data_dir), "memcached.db")


def _config(middleware) -> tuple[int, int]:
    """返回 (port, max_value_bytes)：优先读当前项目的服务配置，否则用默认值。"""
    port = DEFAULT_MEMCACHED_PORT
    max_value = 1024 * 1024
    supervisor = getattr(middleware, "supervisor", None)
    if supervisor is not None:
        try:
            project = supervisor.active_project()
            service = project.service("memcached") if project is not None else None
            if service is not None:
                port = int(service.port or port)
                value = service.options.get("max_value_bytes")
                if value:
                    max_value = int(value)
        except Exception:  # noqa: BLE001 - 配置读取失败时退回默认展示
            pass
    else:
        targets = getattr(middleware, "targets", {}) or {}
        if targets.get("memcached"):
            port = int(targets["memcached"])
    return port, max_value


def _text_view(raw: bytes, *, truncate: bool = False) -> dict:
    total = len(raw)
    data = raw[:MAX_PREVIEW] if truncate else raw
    try:
        text = data.decode("utf-8")
        binary = False
        encoded = ""
    except UnicodeDecodeError:
        text = data.decode("utf-8", "replace")
        binary = True
        encoded = base64.b64encode(data).decode("ascii")
    return {"text": text, "binary": binary, "base64": encoded,
            "bytes": total, "truncated": truncate and total > len(data)}


def _overview(middleware) -> HttpResponse:
    path = _path(middleware)
    port, max_value = _config(middleware)
    items = 0
    total_bytes = 0
    if os.path.exists(path):
        engine = MemcachedEngine(path)
        try:
            state = engine.stats_state()
            items = state["curr_items"]
            total_bytes = state["bytes"]
        finally:
            engine.close()
    data_size = os.path.getsize(path) if os.path.exists(path) else 0
    return ok({
        "items": items,
        "bytes": total_bytes,
        "dataSize": data_size,
        "dataFile": os.path.basename(path),
        "maxValueBytes": max_value,
        "port": port,
        "readOnly": True,
        "path": path,
    })


def _items(middleware, request: Request) -> HttpResponse:
    limit = max(1, min(MAX_ITEMS, query_int(request, "limit", 200)))
    prefix = query(request, "prefix", "") or ""
    path = _path(middleware)
    now = now_ms()
    rows: list[dict] = []
    total = 0
    if os.path.exists(path):
        engine = MemcachedEngine(path)
        try:
            total = engine.stats_state(now)["curr_items"]
            rows = engine.list_items(limit=MAX_ITEMS, now=now)
        finally:
            engine.close()
    if prefix:
        prefix_bytes = prefix.encode("utf-8")
        rows = [row for row in rows if row["key"].startswith(prefix_bytes)]
    rows = rows[:limit]
    items = []
    for row in rows:
        raw_key = row["key"]
        key_view = _text_view(raw_key)
        expire_at = row["expire_at"]
        if expire_at is None:
            ttl = -1
        else:
            ttl = max(0, (int(expire_at) - now + 999) // 1000)
        items.append({
            "key": key_view["text"],
            "keyBinary": key_view["binary"],
            "keyBase64": key_view["base64"],
            "value": _text_view(row["value"], truncate=True),
            "flags": row["flags"],
            "bytes": len(row["value"]),
            "cas": row["cas"],
            "ttl": ttl,
            "expireAt": expire_at,
        })
    return ok({
        "items": items,
        "returned": len(items),
        "total": total,
        "limit": limit,
        "prefix": prefix,
    })
