"""LDAP 用到的最小 BER 子集（ITU-T X.690）：只处理单字节 tag、定长编码。

LDAP 的 BER 约束（RFC 4511 §5.1）：

- 只允许定长（definite length），不允许不定长（``0x80``）；
- 长度支持短格式（0–127）与长格式（>127，最多 4 字节，与消息大小上限一致）；
- tag 在 LDAP 里都是单字节（universal / application / context-specific），
  不接受多字节 tag 号（``tag & 0x1F == 0x1F``）。

错误统一抛 :class:`BerError`，由连接循环决定关连接或回 protocolError。
"""
from __future__ import annotations

__all__ = [
    "BerError", "MAX_MESSAGE_BYTES", "encode_length", "encode_tlv",
    "encode_int", "encode_enum", "encode_bool", "encode_octet", "encode_null",
    "encode_sequence", "encode_set", "Reader", "decode_int",
]

#: 单条 LDAPMessage 的默认上限（防止畸形长度字段把内存吃光）
MAX_MESSAGE_BYTES = 8 * 1024 * 1024

TAG_BOOLEAN = 0x01
TAG_INTEGER = 0x02
TAG_OCTET_STRING = 0x04
TAG_NULL = 0x05
TAG_ENUMERATED = 0x0A
TAG_SEQUENCE = 0x30
TAG_SET = 0x31


class BerError(ValueError):
    """BER 编码/解码错误（畸形长度、截断、非定长、非法 tag 等）。"""


# ---------------------------------------------------------------- 编码


def encode_length(length: int) -> bytes:
    """BER 长度：<128 用短格式，否则长格式（0x80 | 字节数 + 大端长度）。"""
    if length < 0:
        raise BerError(f"负数长度：{length}")
    if length < 0x80:
        return bytes([length])
    raw = length.to_bytes((length.bit_length() + 7) // 8, "big")
    if len(raw) > 4:
        raise BerError(f"长度 {length} 超过 4 字节长格式上限")
    return bytes([0x80 | len(raw)]) + raw


def encode_tlv(tag: int, body: bytes) -> bytes:
    if not 0 <= tag <= 0xFF:
        raise BerError(f"非法 tag：{tag}")
    return bytes([tag]) + encode_length(len(body)) + body


def encode_int(value: int, tag: int = TAG_INTEGER) -> bytes:
    """补码最短编码（正整数前补 0x00 避免被当成负数）。"""
    value = int(value)
    if value == 0:
        raw = b"\x00"
    elif value > 0:
        raw = value.to_bytes((value.bit_length() + 7) // 8, "big")
        if raw[0] & 0x80:
            raw = b"\x00" + raw
    else:
        length = (value.bit_length() + 8) // 8
        raw = value.to_bytes(length, "big", signed=True)
        while len(raw) > 1 and raw[0] == 0xFF and raw[1] & 0x80:
            raw = raw[1:]
    return encode_tlv(tag, raw)


def encode_enum(value: int) -> bytes:
    return encode_int(value, tag=TAG_ENUMERATED)


def encode_bool(value: bool) -> bytes:
    return encode_tlv(TAG_BOOLEAN, b"\xff" if value else b"\x00")


def encode_octet(value) -> bytes:
    raw = value.encode("utf-8") if isinstance(value, str) else bytes(value)
    return encode_tlv(TAG_OCTET_STRING, raw)


def encode_null() -> bytes:
    return encode_tlv(TAG_NULL, b"")


def encode_sequence(*items: bytes) -> bytes:
    return encode_tlv(TAG_SEQUENCE, b"".join(items))


def encode_set(*items: bytes) -> bytes:
    return encode_tlv(TAG_SET, b"".join(items))


# ---------------------------------------------------------------- 解码


def decode_int(content: bytes) -> int:
    if not content:
        raise BerError("INTEGER 内容为空")
    return int.from_bytes(content, "big", signed=True)


class Reader:
    """在一段 BER 字节上顺序读取 TLV（tag, content）。"""

    def __init__(self, data: bytes, *, max_bytes: int = MAX_MESSAGE_BYTES) -> None:
        self.data = data
        self.pos = 0
        self.max_bytes = max_bytes

    def __bool__(self) -> bool:
        return self.pos < len(self.data)

    @property
    def remaining(self) -> int:
        return len(self.data) - self.pos

    def eof(self) -> bool:
        return self.pos >= len(self.data)

    def peek_tag(self) -> int:
        if self.eof():
            raise BerError("读取 tag 时数据已结束")
        return self.data[self.pos]

    def read(self) -> tuple[int, bytes]:
        """读一个 TLV，返回 ``(tag, content)``；越界/畸形抛 :class:`BerError`。"""
        data = self.data
        if self.pos + 2 > len(data):
            raise BerError("BER 数据被截断（tag/length 不完整）")
        tag = data[self.pos]
        self.pos += 1
        if tag & 0x1F == 0x1F:
            raise BerError("不支持多字节 tag（LDAP 只用单字节 tag）")
        first = data[self.pos]
        self.pos += 1
        if first == 0x80:
            raise BerError("LDAP BER 不允许不定长编码")
        if first & 0x80:
            count = first & 0x7F
            if count > 4:
                raise BerError(f"长度字段 {count} 字节过多")
            if self.pos + count > len(data):
                raise BerError("长度字段被截断")
            length = int.from_bytes(data[self.pos:self.pos + count], "big")
            self.pos += count
        else:
            length = first
        if length > self.max_bytes:
            raise BerError(f"单个 TLV 长度 {length} 超过上限 {self.max_bytes}")
        if self.pos + length > len(data):
            raise BerError("TLV 内容被截断")
        content = data[self.pos:self.pos + length]
        self.pos += length
        return tag, content

    def read_tag(self, expected: int | tuple[int, ...], what: str = "") -> bytes:
        tag, content = self.read()
        allowed = expected if isinstance(expected, tuple) else (expected,)
        if tag not in allowed:
            want = "/".join(f"0x{item:02x}" for item in allowed)
            raise BerError(f"{what or '字段'} 的 tag 应为 {want}，收到 0x{tag:02x}")
        return content

    def read_int(self, expected: int = TAG_INTEGER) -> int:
        return decode_int(self.read_tag(expected, "INTEGER"))

    def read_bool(self) -> bool:
        content = self.read_tag(TAG_BOOLEAN, "BOOLEAN")
        if len(content) != 1:
            raise BerError("BOOLEAN 长度必须为 1")
        return content[0] != 0

    def read_octet(self, expected: int = TAG_OCTET_STRING) -> bytes:
        return self.read_tag(expected, "OCTET STRING")

    def read_text(self, expected: int = TAG_OCTET_STRING) -> str:
        return self.read_octet(expected).decode("utf-8", "replace")

    def sub(self, content: bytes) -> "Reader":
        return Reader(content, max_bytes=self.max_bytes)


def split_tlv(data: bytes) -> tuple[int, bytes, int]:
    """读一个 TLV 并返回 ``(tag, content, next_offset)``；给连接层的帧解析用。"""
    reader = Reader(data)
    tag, content = reader.read()
    return tag, content, reader.pos
