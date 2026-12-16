"""Memcached 1.6 文本协议模块（``server/memcached``）。

对外暴露 :class:`MemcachedMiddleware`：``Middleware`` 子类，一个实例监听一个
端口，数据落在 ``<data_dir>/memcached.db``（WAL）。协议解析在 ``protocol.py``，
SQLite 引擎在 ``engine.py``，连接/命令层在 ``core.py``。
"""
from __future__ import annotations

from .core import MemcachedHandler, MemcachedMiddleware, SERVER_VERSION
from .engine import DEFAULT_MAX_VALUE_BYTES, MemcachedEngine
from .protocol import MAX_KEY_BYTES, expiry_at_ms, valid_key

__all__ = [
    "MemcachedMiddleware", "MemcachedHandler", "MemcachedEngine",
    "SERVER_VERSION", "DEFAULT_MAX_VALUE_BYTES", "MAX_KEY_BYTES",
    "expiry_at_ms", "valid_key",
]
