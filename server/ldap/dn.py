"""LDAP DN（RFC 4514）的子集解析、规范化与格式化。

规则（与文档第 3 节一致）：

- 大小写不敏感：属性类型小写、值 casefold；同一 RDN 内的多值组件排序后比较；
- 反斜杠转义：``\\,``、``\\+``、``\\=``、``\\\\``、``\\ `` 等以及 ``\\XX`` 十六进制字节；
- 属性类型只接受 ``descr``（字母开头，字母/数字/连字符）或数字 OID；
- 空字符串表示 Root DSE 的空 DN；非法语法抛 :class:`DNError`（协议层回 34）。

显示用 DN（``format_dn``）保留输入的大小写与属性名；比较/存储键用
``canonical_dn``（小写、值 casefold、多值 RDN 组件排序）。
"""
from __future__ import annotations

import re

__all__ = [
    "DNError", "parse_dn", "parse_rdn", "format_dn", "canonical_dn",
    "canonical_from_rdns", "parent_dn",
]

_DESCR_RE = re.compile(r"^[A-Za-z][A-Za-z0-9-]*$")
_OID_RE = re.compile(r"^\d+(?:\.\d+)+$")
_HEX = set("0123456789abcdefABCDEF")
#: 需要反斜杠转义的字符（RFC 4514 §2.4）
_MUST_ESCAPE = set(',+"\\<>;=')
#: 允许单字符反斜杠转义的字符（special + escaped + space + # + =）
_ESCAPABLE = _MUST_ESCAPE | {" ", "#"}


class DNError(ValueError):
    """DN 语法错误（协议层映射为 34 invalidDNSyntax）。"""


def _valid_attr(attr: str) -> bool:
    return bool(_DESCR_RE.match(attr) or _OID_RE.match(attr))


def _split_unescaped(text: str, separator: str) -> list[str]:
    parts: list[str] = []
    current: list[str] = []
    index = 0
    length = len(text)
    while index < length:
        char = text[index]
        if char == "\\":
            if index + 1 >= length:
                raise DNError("DN 以孤立的反斜杠结尾")
            current.append(char)
            current.append(text[index + 1])
            index += 2
            continue
        if char == separator:
            parts.append("".join(current))
            current = []
            index += 1
            continue
        current.append(char)
        index += 1
    parts.append("".join(current))
    return parts


def _split_first_equals(segment: str) -> tuple[str, str]:
    index = 0
    length = len(segment)
    while index < length:
        char = segment[index]
        if char == "\\":
            if index + 1 >= length:
                raise DNError("DN 以孤立的反斜杠结尾")
            index += 2
            continue
        if char == "=":
            return segment[:index], segment[index + 1:]
        index += 1
    raise DNError(f"RDN 缺少 '='：{segment!r}")


def _unescape(raw: str) -> str:
    out = bytearray()
    index = 0
    length = len(raw)
    while index < length:
        char = raw[index]
        if char != "\\":
            out.extend(char.encode("utf-8"))
            index += 1
            continue
        if index + 1 >= length:
            raise DNError("DN 值以孤立的反斜杠结尾")
        if (index + 2 < length and raw[index + 1] in _HEX
                and raw[index + 2] in _HEX):
            out.append(int(raw[index + 1:index + 3], 16))
            index += 3
            continue
        escaped = raw[index + 1]
        if escaped not in _ESCAPABLE:
            raise DNError(f"非法的反斜杠转义：\\{escaped}")
        out.extend(escaped.encode("utf-8"))
        index += 2
    try:
        return out.decode("utf-8")
    except UnicodeDecodeError as exc:
        raise DNError(f"DN 值的十六进制转义不是合法 UTF-8：{raw!r}") from exc


def _escape_value(value: str) -> str:
    out: list[str] = []
    length = len(value)
    for index, char in enumerate(value):
        if char in _MUST_ESCAPE or char == "\x00":
            out.append("\\" + char)
        elif char == "#" and index == 0:
            out.append("\\#")
        elif char == " " and (index == 0 or index == length - 1):
            out.append("\\ ")
        else:
            out.append(char)
    return "".join(out)


def parse_dn(text: str) -> list[list[tuple[str, str]]]:
    """把 DN 文本解析成 ``[[(attr, value), ...], ...]``（每项一个 RDN 的组件）。

    空字符串返回 ``[]``（Root DSE）；语法错误抛 :class:`DNError`。
    """
    if text is None:
        raise DNError("DN 不能为空值")
    if not isinstance(text, str):
        raise DNError("DN 必须是字符串")
    if text == "":
        return []
    rdns: list[list[tuple[str, str]]] = []
    for raw_rdn in _split_unescaped(text, ","):
        if raw_rdn == "":
            raise DNError("DN 含空的 RDN")
        components: list[tuple[str, str]] = []
        for raw_component in _split_unescaped(raw_rdn, "+"):
            if raw_component.strip() == "":
                raise DNError("RDN 含空的多值组件")
            attr_raw, value_raw = _split_first_equals(raw_component)
            attr = attr_raw.strip()
            if not attr:
                raise DNError("RDN 的属性类型为空")
            if not _valid_attr(attr):
                raise DNError(f"非法的属性类型：{attr!r}")
            # 容忍 '=' 后未转义的前导空格（RFC 4514 之外的常见写法）
            value_text = value_raw.lstrip(" ")
            components.append((attr, _unescape(value_text)))
        rdns.append(components)
    return rdns


def parse_rdn(text: str) -> list[tuple[str, str]]:
    """解析单个 RDN（ModifyDN 的 newrdn）：不允许含逗号分隔的多个 RDN。"""
    rdns = parse_dn(text)
    if len(rdns) != 1:
        raise DNError(f"newrdn 必须是单个 RDN：{text!r}")
    return rdns[0]


def format_dn(rdns: list[list[tuple[str, str]]]) -> str:
    """把解析后的 RDN 列表拼回可重新解析的 DN 文本（保留属性名/值大小写）。"""
    parts = []
    for rdn in rdns:
        parts.append("+".join(f"{attr}={_escape_value(value)}"
                              for attr, value in rdn))
    return ",".join(parts)


def canonical_from_rdns(rdns: list[list[tuple[str, str]]]) -> str:
    """规范化键：属性名小写、值 casefold、同一 RDN 内组件排序。"""
    parts = []
    for rdn in rdns:
        components = sorted(f"{attr.lower()}={_escape_value(value.casefold())}"
                            for attr, value in rdn)
        parts.append("+".join(components))
    return ",".join(parts)


def canonical_dn(text: str) -> str:
    """DN 文本 → 比较/存储用的规范键（语法错抛 :class:`DNError`）。"""
    return canonical_from_rdns(parse_dn(text))


def parent_dn(text: str) -> str | None:
    """返回父 DN 的规范键：单 RDN 的父为空串 ``""``，空 DN 返回 ``None``。"""
    rdns = parse_dn(text)
    if not rdns:
        return None
    if len(rdns) == 1:
        return ""
    return canonical_from_rdns(rdns[1:])
