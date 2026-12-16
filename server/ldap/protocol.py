"""LDAP 协议层：过滤器解析/匹配、属性选择与 LDAPMessage 编码。

只处理 RFC 4511 的 BER 结构，不碰 socket 与 SQLite：

- SearchRequest 的 Filter CHOICE：``and[0]`` / ``or[1]`` / ``not[2]`` /
  ``equalityMatch[3]`` / ``substrings[4]`` / ``greaterOrEqual[5]`` /
  ``lessOrEqual[6]`` / ``present[7]``；``approxMatch[8]`` 与 ``extensibleMatch[9]``
  明确不支持（返回 53 unwillingToPerform）；
- 字符串属性按 caseIgnore 语义匹配（属性名与值都大小写不敏感）；
- 属性选择：空列表或 ``*`` 返回全部用户属性，``1.1`` 不返回任何属性，指定列表
  按属性名大小写不敏感过滤；``typesOnly`` 只返回属性名、值集合为空。
"""
from __future__ import annotations

from . import ber
from .ber import Reader
from .errors import LdapError, PROTOCOL_ERROR, UNWILLING_TO_PERFORM

__all__ = [
    "parse_filter", "match_filter", "validate_filter",
    "select_attributes", "encode_entry", "encode_result", "encode_message",
    "Filter", "ROOT_DSE_ATTRS",
]

#: 过滤器 CHOICE 的 context-specific tag
TAG_AND = 0xA0
TAG_OR = 0xA1
TAG_NOT = 0xA2
TAG_EQUALITY = 0xA3
TAG_SUBSTRINGS = 0xA4
TAG_GREATER_OR_EQUAL = 0xA5
TAG_LESS_OR_EQUAL = 0xA6
TAG_PRESENT = 0x87
TAG_APPROX = 0xA8
TAG_EXTENSIBLE = 0xA9


class Filter:
    """解析后的过滤器节点（不可变值对象，方便测试/调试打印）。"""

    __slots__ = ("kind", "attr", "value", "children", "initial", "anys", "final")

    def __init__(self, kind: str, *, attr: str | None = None,
                 value: str | None = None, children: list["Filter"] | None = None,
                 initial: str | None = None, anys: list[str] | None = None,
                 final: str | None = None) -> None:
        self.kind = kind
        self.attr = attr
        self.value = value
        self.children = children or []
        self.initial = initial
        self.anys = anys or []
        self.final = final

    def __repr__(self) -> str:  # pragma: no cover - 调试辅助
        if self.kind in ("and", "or", "not"):
            return f"Filter({self.kind}, {self.children!r})"
        if self.kind == "substrings":
            return (f"Filter(substrings, {self.attr!r}, {self.initial!r}, "
                    f"{self.anys!r}, {self.final!r})")
        return f"Filter({self.kind}, {self.attr!r}, {self.value!r})"


#: 虚拟 Root DSE 的属性（不落库；与条目同结构，键为小写属性名）
ROOT_DSE_ATTRS = {
    "objectclass": {"name": "objectClass", "values": ["top"]},
    "namingcontexts": {"name": "namingContexts", "values": []},
    "supportedldapversion": {"name": "supportedLDAPVersion", "values": ["3"]},
    "supportedsaslmechanisms": {"name": "supportedSASLMechanisms", "values": []},
    "vendorname": {"name": "vendorName", "values": ["SQLiteAnything"]},
    "vendorversion": {"name": "vendorVersion", "values": []},
}


def root_dse_attrs(naming_contexts: str, version: str) -> dict:
    """构造当前配置对应的 Root DSE 属性表（返回副本）。"""
    attrs = {key: {"name": item["name"], "values": list(item["values"])}
             for key, item in ROOT_DSE_ATTRS.items()}
    # namingContexts 允许配置成多个（用 | 分隔，避免和 DN 里的逗号冲突）
    raw = str(naming_contexts or "")
    if "|" in raw:
        contexts = [item.strip() for item in raw.split("|") if item.strip()]
    else:
        contexts = [raw.strip()] if raw.strip() else []
    attrs["namingcontexts"]["values"] = contexts or ["dc=example,dc=com"]
    attrs["vendorversion"]["values"] = [str(version or "")]
    return attrs


# ---------------------------------------------------------------- 过滤器


def _read_ava(content: bytes, *, allow_empty_value: bool = True) -> tuple[str, str]:
    reader = Reader(content)
    attr = reader.read_text().strip()
    if not attr:
        raise LdapError(PROTOCOL_ERROR, "过滤器属性名为空")
    value = reader.read_text()
    if not reader.eof():
        raise LdapError(PROTOCOL_ERROR, "AttributeValueAssertion 有多余字段")
    if not allow_empty_value and value == "":
        raise LdapError(PROTOCOL_ERROR, "过滤器的值不能为空")
    return attr.lower(), value


def _parse_filter_reader(reader: Reader) -> Filter:
    tag, content = reader.read()
    if tag == TAG_AND or tag == TAG_OR:
        kind = "and" if tag == TAG_AND else "or"
        inner = Reader(content)
        children = []
        while not inner.eof():
            children.append(_parse_filter_reader(inner))
        return Filter(kind, children=children)
    if tag == TAG_NOT:
        inner = Reader(content)
        child = _parse_filter_reader(inner)
        if not inner.eof():
            raise LdapError(PROTOCOL_ERROR, "not 过滤器只能包含一个子过滤器")
        return Filter("not", children=[child])
    if tag in (TAG_EQUALITY, TAG_GREATER_OR_EQUAL, TAG_LESS_OR_EQUAL):
        attr, value = _read_ava(content)
        kind = {TAG_EQUALITY: "equality",
                TAG_GREATER_OR_EQUAL: "greaterOrEqual",
                TAG_LESS_OR_EQUAL: "lessOrEqual"}[tag]
        return Filter(kind, attr=attr, value=value)
    if tag == TAG_PRESENT:
        attr = content.decode("utf-8", "replace").strip()
        if not attr:
            raise LdapError(PROTOCOL_ERROR, "present 过滤器属性名为空")
        return Filter("present", attr=attr.lower())
    if tag == TAG_SUBSTRINGS:
        inner = Reader(content)
        attr = inner.read_text().strip()
        if not attr:
            raise LdapError(PROTOCOL_ERROR, "substrings 过滤器属性名为空")
        attr = attr.lower()
        seq_content = inner.read_tag(ber.TAG_SEQUENCE, "substrings 片段序列")
        if not inner.eof():
            raise LdapError(PROTOCOL_ERROR, "substrings 过滤器有多余字段")
        parts = Reader(seq_content)
        initial: str | None = None
        final: str | None = None
        anys: list[str] = []
        while not parts.eof():
            part_tag, part_content = parts.read()
            text = part_content.decode("utf-8", "replace")
            if part_tag == 0x80:
                if initial is not None:
                    raise LdapError(PROTOCOL_ERROR, "substrings 只能有一个 initial")
                initial = text
            elif part_tag == 0x81:
                anys.append(text)
            elif part_tag == 0x82:
                if final is not None:
                    raise LdapError(PROTOCOL_ERROR, "substrings 只能有一个 final")
                final = text
            else:
                raise LdapError(UNWILLING_TO_PERFORM,
                                f"不支持的 substrings 片段 tag 0x{part_tag:02x}")
        return Filter("substrings", attr=attr, initial=initial, anys=anys,
                      final=final)
    if tag in (TAG_APPROX, TAG_EXTENSIBLE):
        raise LdapError(UNWILLING_TO_PERFORM,
                        f"不支持的过滤器类型 0x{tag:02x}（approx/extensibleMatch）")
    raise LdapError(UNWILLING_TO_PERFORM, f"不支持的过滤器类型 0x{tag:02x}")


def parse_filter(data: bytes) -> Filter:
    """从 BER 字节解析一个 Filter（语法错抛 :class:`LdapError`）。"""
    try:
        reader = Reader(data)
        node = _parse_filter_reader(reader)
        if not reader.eof():
            raise LdapError(PROTOCOL_ERROR, "过滤器后有多余字节")
        return node
    except ber.BerError as exc:
        raise LdapError(PROTOCOL_ERROR, f"过滤器 BER 解码失败：{exc}") from exc


def validate_filter(node: Filter) -> None:
    """递归校验过滤器（解析阶段已经校验，保留给单元测试/复用）。"""
    if node.kind in ("and", "or"):
        for child in node.children:
            validate_filter(child)
    elif node.kind == "not":
        if len(node.children) != 1:
            raise LdapError(PROTOCOL_ERROR, "not 过滤器必须恰好有一个子过滤器")
        validate_filter(node.children[0])
    elif node.kind not in ("equality", "greaterOrEqual", "lessOrEqual",
                           "present", "substrings"):
        raise LdapError(UNWILLING_TO_PERFORM, f"不支持的过滤器：{node.kind}")


# ---------------------------------------------------------------- 匹配


def _fold(value: str) -> str:
    return value.casefold()


def _values(attrs: dict, attr_key: str) -> list[str] | None:
    item = attrs.get(attr_key)
    if not item:
        return None
    return item.get("values") or []


def _match_substrings(value: str, node: Filter) -> bool:
    text = _fold(value)
    pos = 0
    if node.initial:
        needle = _fold(node.initial)
        if not text.startswith(needle):
            return False
        pos = len(needle)
    end = len(text)
    if node.final:
        needle = _fold(node.final)
        if not text.endswith(needle):
            return False
        end = len(text) - len(needle)
        if end < pos:
            return False
    for part in node.anys:
        needle = _fold(part)
        if not needle:
            continue
        found = text.find(needle, pos, end)
        if found < 0:
            return False
        pos = found + len(needle)
        if pos > end:
            return False
    return pos <= end


def match_filter(node: Filter, attrs: dict) -> bool:
    """判断一个条目（属性表）是否命中过滤器。"""
    if node.kind == "and":
        return all(match_filter(child, attrs) for child in node.children)
    if node.kind == "or":
        return any(match_filter(child, attrs) for child in node.children)
    if node.kind == "not":
        return not match_filter(node.children[0], attrs)
    values = _values(attrs, node.attr or "")
    if node.kind == "present":
        return values is not None and len(values) > 0
    if values is None:
        return False
    if node.kind == "equality":
        target = _fold(node.value or "")
        return any(_fold(item) == target for item in values)
    if node.kind == "greaterOrEqual":
        target = _fold(node.value or "")
        return any(_fold(item) >= target for item in values)
    if node.kind == "lessOrEqual":
        target = _fold(node.value or "")
        return any(_fold(item) <= target for item in values)
    if node.kind == "substrings":
        return any(_match_substrings(item, node) for item in values)
    raise LdapError(UNWILLING_TO_PERFORM, f"不支持的过滤器：{node.kind}")


# ---------------------------------------------------------------- 属性选择/编码


def select_attributes(attrs: dict, requested: list[str],
                      types_only: bool = False) -> list[tuple[str, list[str]]]:
    """按 SearchRequest.attributes 选择要返回的属性（保持条目里的属性顺序）。"""
    names = [str(item).strip().lower() for item in (requested or []) if str(item).strip()]
    if names and set(names) <= {"1.1"}:
        return []
    all_mode = not names or "*" in names or "+" in names
    wanted = set(names)
    selected: list[tuple[str, list[str]]] = []
    for key, item in attrs.items():
        if not all_mode and key.lower() not in wanted:
            continue
        selected.append((item["name"], [] if types_only else list(item["values"])))
    return selected


def encode_result(code: int, matched_dn: str = "", diagnostic: str = "") -> bytes:
    """LDAPResult ::= resultCode ENUM + matchedDN + diagnosticMessage。"""
    return (ber.encode_enum(int(code)) + ber.encode_octet(matched_dn or "")
            + ber.encode_octet(diagnostic or ""))


def encode_entry(dn: str, attributes: list[tuple[str, list[str]]]) -> bytes:
    """SearchResultEntry [APPLICATION 4] ::= SEQUENCE { objectName, attributes }。"""
    partial = []
    for name, values in attributes:
        partial.append(ber.encode_sequence(
            ber.encode_octet(name),
            ber.encode_set(*[ber.encode_octet(item) for item in values])))
    body = ber.encode_octet(dn) + ber.encode_sequence(*partial)
    return ber.encode_tlv(0x64, body)


def encode_message(message_id: int, op_tag: int, op_content: bytes) -> bytes:
    """LDAPMessage ::= SEQUENCE { messageID, protocolOp, controls OPTIONAL }。"""
    return ber.encode_sequence(ber.encode_int(int(message_id)),
                               ber.encode_tlv(op_tag, op_content))
