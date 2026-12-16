"""控制台的 LDAP 只读条目浏览 API。

控制台直接复用运行中 LDAP 服务的引擎（同进程 ``find_live_ldap``），服务不在时
临时打开 ``ldap.db`` 只读式查看；不提供写入接口（写操作只走 389 端口的 LDAP 协议）。

路径::

    GET /api/ldap/overview
    GET /api/ldap/entries?base=&limit=200
"""
from __future__ import annotations

import os
from contextlib import contextmanager

from ..ldap.core import find_live_ldap
from ..ldap.dn import DNError, canonical_dn
from ..ldap.engine import LdapEngine
from ..s3.http import HttpResponse, Request
from .base import ApiError, ok, query, query_int

__all__ = ["handle"]


def handle(middleware, request: Request) -> HttpResponse:
    path = request.path or ""
    parts = [part for part in path.strip("/").split("/") if part]
    if len(parts) < 2 or parts[0] != "api" or parts[1] != "ldap":
        raise ApiError("未知 LDAP 接口", status=404, code="NotFound")
    action = "/".join(parts[2:])
    method = (request.method or "GET").upper()
    if action == "overview" and method == "GET":
        return _overview(middleware)
    if action == "entries" and method == "GET":
        return _entries(middleware, request)
    raise ApiError(f"未知 LDAP 接口：{method} {path}", status=404, code="NotFound")


def _path(middleware) -> str:
    return os.path.join(os.path.abspath(middleware.data_dir), "ldap.db")


def _live(middleware):
    return find_live_ldap(_path(middleware))


@contextmanager
def _engine(middleware):
    live = _live(middleware)
    if live is not None:
        yield live.engine
        return
    engine = LdapEngine(_path(middleware))
    try:
        yield engine
    finally:
        engine.close()


def _entry_view(entry: dict) -> dict:
    attributes = {item["name"]: list(item["values"])
                  for item in entry["attrs"].values()}
    return {
        "dn": entry["dn"],
        "parent": entry["parent"],
        "attributes": attributes,
        "created": entry["created"],
        "updated": entry["updated"],
    }


def _overview(middleware) -> HttpResponse:
    live = _live(middleware)
    with _engine(middleware) as engine:
        stats = engine.stats()
    targets = getattr(middleware, "targets", {}) or {}
    port = int(getattr(live, "port", 0) or targets.get("ldap") or 389)
    return ok({
        "running": live is not None,
        "port": port,
        "bind": str(getattr(live, "bind", "") or targets.get("bind") or "127.0.0.1"),
        "entries": stats["entries"],
        "dataSize": stats["bytes"],
        "dataFile": os.path.basename(_path(middleware)),
        "connections": live.online_count() if live is not None else 0,
        "accepted": int(getattr(live, "accepted", 0) or 0),
        "requests": int(getattr(live, "requests", 0) or 0),
        "adminDn": getattr(live, "admin_dn", ""),
        "namingContexts": getattr(live, "naming_contexts", ""),
    })


def _entries(middleware, request: Request) -> HttpResponse:
    base = query(request, "base", "").strip()
    limit = max(1, min(query_int(request, "limit", 200), 1000))
    base_key = ""
    if base:
        try:
            base_key = canonical_dn(base)
        except DNError as exc:
            raise ApiError(f"base DN 不合法：{exc}", status=400,
                           code="InvalidDNSyntax") from None
    with _engine(middleware) as engine:
        if base_key:
            rows = engine.search_scope(base_key, 2)
        else:
            rows = engine.list_all()
        stats = engine.stats()
    total = len(rows)
    entries = [_entry_view(entry) for entry in rows[:limit]]
    return ok({
        "entries": entries,
        "total": total,
        "limit": limit,
        "base": base,
        "dataSize": stats["bytes"],
    })
