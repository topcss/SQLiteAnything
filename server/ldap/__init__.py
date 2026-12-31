"""LDAP v3 子集（RFC 4511）：最小 BER 编解码、DN 规范化、SQLite 存储与协议处理器。

服务端零第三方依赖（Python 标准库 + sqlite3）；只实现文档第 4 节列出的操作。
对外导出 :class:`LdapMiddleware`（``Middleware`` 子类，一个实例监听一个端口，
数据落在 ``<data_dir>/ldap.db``）。
"""
from __future__ import annotations

from .core import LdapHandler, LdapMiddleware, find_live_ldap
from .engine import LdapEngine
from .errors import LdapError

__all__ = ["LdapMiddleware", "LdapHandler", "LdapEngine", "find_live_ldap",
           "LdapError"]
