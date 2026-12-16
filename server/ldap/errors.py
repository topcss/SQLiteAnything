"""LDAP v3 子集（RFC 4511）的异常类型与结果码。

结果码按 RFC 4511 附录 A 取值；除任务要求的 0/1/32/34/49/53/64/65/68/80 外，
还用到几个标准结果码（2 protocolError、4 sizeLimitExceeded、5/6 compare、
7 authMethodNotSupported、16 noSuchAttribute、50 insufficientAccessRights、
66 notAllowedOnNonLeaf），文档第 3 节有完整对照表。
"""
from __future__ import annotations

__all__ = [
    "SUCCESS", "OPERATIONS_ERROR", "PROTOCOL_ERROR", "SIZE_LIMIT_EXCEEDED",
    "COMPARE_FALSE", "COMPARE_TRUE", "AUTH_METHOD_NOT_SUPPORTED",
    "NO_SUCH_ATTRIBUTE", "NO_SUCH_OBJECT", "INVALID_DN_SYNTAX",
    "INVALID_CREDENTIALS", "INSUFFICIENT_ACCESS_RIGHTS",
    "UNWILLING_TO_PERFORM", "NAMING_VIOLATION", "OBJECT_CLASS_VIOLATION",
    "NOT_ALLOWED_ON_NON_LEAF", "ENTRY_ALREADY_EXISTS", "OTHER",
    "RESULT_TEXT", "result_text", "LdapError",
]

SUCCESS = 0
OPERATIONS_ERROR = 1
PROTOCOL_ERROR = 2
SIZE_LIMIT_EXCEEDED = 4
COMPARE_FALSE = 5
COMPARE_TRUE = 6
AUTH_METHOD_NOT_SUPPORTED = 7
NO_SUCH_ATTRIBUTE = 16
NO_SUCH_OBJECT = 32
INVALID_DN_SYNTAX = 34
INVALID_CREDENTIALS = 49
INSUFFICIENT_ACCESS_RIGHTS = 50
UNWILLING_TO_PERFORM = 53
NAMING_VIOLATION = 64
OBJECT_CLASS_VIOLATION = 65
NOT_ALLOWED_ON_NON_LEAF = 66
ENTRY_ALREADY_EXISTS = 68
OTHER = 80

RESULT_TEXT = {
    SUCCESS: "success",
    OPERATIONS_ERROR: "operationsError",
    PROTOCOL_ERROR: "protocolError",
    SIZE_LIMIT_EXCEEDED: "sizeLimitExceeded",
    COMPARE_FALSE: "compareFalse",
    COMPARE_TRUE: "compareTrue",
    AUTH_METHOD_NOT_SUPPORTED: "authMethodNotSupported",
    NO_SUCH_ATTRIBUTE: "noSuchAttribute",
    NO_SUCH_OBJECT: "noSuchObject",
    INVALID_DN_SYNTAX: "invalidDNSyntax",
    INVALID_CREDENTIALS: "invalidCredentials",
    INSUFFICIENT_ACCESS_RIGHTS: "insufficientAccessRights",
    UNWILLING_TO_PERFORM: "unwillingToPerform",
    NAMING_VIOLATION: "namingViolation",
    OBJECT_CLASS_VIOLATION: "objectClassViolation",
    NOT_ALLOWED_ON_NON_LEAF: "notAllowedOnNonLeaf",
    ENTRY_ALREADY_EXISTS: "entryAlreadyExists",
    OTHER: "other",
}


def result_text(code: int) -> str:
    return RESULT_TEXT.get(int(code), f"unknown({code})")


class LdapError(Exception):
    """一个可以直接回给客户端的 LDAPResult 错误。"""

    def __init__(self, code: int, message: str = "", *,
                 matched_dn: str = "") -> None:
        super().__init__(message or result_text(code))
        self.code = int(code)
        self.message = message or result_text(code)
        self.matched_dn = matched_dn
