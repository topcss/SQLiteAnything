"""InfluxDB **line protocol** 解析（纯标准库）。

语法::

    <measurement>[,<tag_key>=<tag_value>...] <field_key>=<field_value>[,...] [<timestamp>]

- measurement：转义 ``,`` 与空格（``\,`` / ``\ ``），反斜杠后的下一个字符按字面处理；
- tag key/value：转义 ``,`` ``=`` 空格；tag value 不能为空；tag set 可以为空；
- field key：转义 ``,`` ``=`` 空格；field value 四种类型：

  ===============  =====================================================
  float            ``1.0`` / ``-1.5`` / ``1e3``（不允许 nan/inf）
  integer          ``42i``（带 ``i`` 后缀）
  unsigned         ``42u``（带 ``u`` 后缀，按整数存，不做范围区分）
  boolean          ``t`` / ``T`` / ``true`` / ``True`` / ``TRUE`` / ``f`` / ``false`` ...
  string           ``"..."``，内部 ``\"`` 与 ``\\`` 转义
  ===============  =====================================================

- timestamp：可选整数（缺省 = 服务器当前时间），按 ``precision`` 换算成纳秒；
- 批量：按 ``\\n`` 切行，空行跳过；**遇到第一条语法错的行就停**——它之前的行照常
  写入，返回错误给调用方（与 InfluxDB 1.8 的「逐行写、遇错即停」一致）；
- 解析出错抛 :class:`LineProtocolError`，文案格式 ``unable to parse '<line>': <原因>``。
"""
from __future__ import annotations

import re
import time
from dataclasses import dataclass, field

from .errors import LineProtocolError

__all__ = [
    "Point",
    "PRECISION_MULTIPLIER",
    "PRECISION_ALIASES",
    "normalize_precision",
    "parse_line",
    "parse_batch",
]

#: 写精度 → 纳秒倍数（``ns`` 是默认值；``n`` / ``us`` 是别名）
PRECISION_MULTIPLIER = {
    "ns": 1,
    "u": 1000,
    "ms": 1000 * 1000,
    "s": 1000 * 1000 * 1000,
    "m": 60 * 1000 * 1000 * 1000,
    "h": 3600 * 1000 * 1000 * 1000,
}
#: 额外接受的别名（真实 1.8 只认 ``ns`` / ``u`` / ``ms`` / ``s`` / ``m`` / ``h``）
PRECISION_ALIASES = {"n": "ns", "us": "u"}

_FLOAT_RE = re.compile(r"^[+-]?(?:\d+\.?\d*|\.\d+)(?:[eE][+-]?\d+)?$")
_INT_RE = re.compile(r"^[+-]?\d+i$")
_UINT_RE = re.compile(r"^\d+u$")
_TS_RE = re.compile(r"^[+-]?\d+$")


@dataclass
class Point:
    """一个解析好的点：measurement + tag set + field set + 纳秒时间戳。"""

    measurement: str
    tags: dict[str, str] = field(default_factory=dict)
    fields: dict[str, object] = field(default_factory=dict)
    time_ns: int = 0


def normalize_precision(raw: str | None) -> str:
    """把 ``/write?precision=`` 规整成 :data:`PRECISION_MULTIPLIER` 的键。"""
    text = (raw or "ns").strip().lower()
    text = PRECISION_ALIASES.get(text, text)
    if text not in PRECISION_MULTIPLIER:
        raise ValueError(raw)
    return text


# ---------------------------------------------------------------- 逐字符扫描


def _split_unescaped(text: str, sep: str) -> list[str]:
    """按未转义的 ``sep`` 切分（``\\x`` 成对消费，不切）。"""
    parts: list[str] = []
    buf: list[str] = []
    index = 0
    length = len(text)
    while index < length:
        char = text[index]
        if char == "\\" and index + 1 < length:
            buf.append(text[index:index + 2])
            index += 2
            continue
        if char == sep:
            parts.append("".join(buf))
            buf = []
            index += 1
            continue
        buf.append(char)
        index += 1
    parts.append("".join(buf))
    return parts


def _unescape(text: str, specials: str) -> str:
    """只反解 ``specials`` 里的转义字符；其它 ``\\x`` 原样保留（与 Influx 一致）。"""
    out: list[str] = []
    index = 0
    length = len(text)
    while index < length:
        char = text[index]
        if char == "\\" and index + 1 < length and text[index + 1] in specials:
            out.append(text[index + 1])
            index += 2
            continue
        out.append(char)
        index += 1
    return "".join(out)


def _unescape_string(text: str) -> str:
    """字符串 field value 的反转义：只认 ``\\"`` 与 ``\\\\``。"""
    out: list[str] = []
    index = 0
    length = len(text)
    while index < length:
        char = text[index]
        if char == "\\" and index + 1 < length and text[index + 1] in ('"', "\\"):
            out.append(text[index + 1])
            index += 2
            continue
        out.append(char)
        index += 1
    return "".join(out)


def _split_sections(line: str) -> tuple[str, str, str | None]:
    """切出 ``(measurement+tags, fields, timestamp)`` 三段。"""
    length = len(line)
    index = 0
    while index < length:
        char = line[index]
        if char == "\\":
            index += 2
            continue
        if char == " ":
            break
        index += 1
    if index >= length:
        raise ValueError("missing fields")
    head = line[:index]
    index += 1  # 跳过空格
    start = index
    in_quote = False
    while index < length:
        char = line[index]
        if char == "\\":
            index += 2
            continue
        if char == '"':
            in_quote = not in_quote
            index += 1
            continue
        if char == " " and not in_quote:
            break
        index += 1
    fields_text = line[start:index]
    rest = line[index:].strip()
    if not rest:
        return head, fields_text, None
    if any(ch.isspace() for ch in rest):
        raise ValueError(f"invalid timestamp {rest!r}")
    return head, fields_text, rest


def _parse_head(head: str) -> tuple[str, dict[str, str]]:
    """解析 measurement + tag set。"""
    if not head:
        raise ValueError("missing measurement")
    chunks = _split_unescaped(head, ",")
    measurement = _unescape(chunks[0], ", ")
    if not measurement.strip():
        raise ValueError("missing measurement")
    tags: dict[str, str] = {}
    for chunk in chunks[1:]:
        if chunk == "":
            raise ValueError("missing tag key")
        key, sep, value = _split_pair(chunk)
        if not sep:
            raise ValueError(f"missing tag value for tag {chunk!r}")
        tag_key = _unescape(key, "=, ")
        if not tag_key:
            raise ValueError("missing tag key")
        tag_value = _unescape(value, "=, ")
        if not tag_value:
            raise ValueError(f"missing tag value for tag {tag_key!r}")
        tags[tag_key] = tag_value
    return measurement, tags


def _split_pair(chunk: str) -> tuple[str, bool, str]:
    """在第一个未转义的 ``=`` 处把 ``key=value`` 切开；返回 ``(key, 有没有=, value)``。"""
    index = 0
    length = len(chunk)
    while index < length:
        char = chunk[index]
        if char == "\\" and index + 1 < length:
            index += 2
            continue
        if char == "=":
            return chunk[:index], True, chunk[index + 1:]
        index += 1
    return chunk, False, ""


def _split_fields(text: str) -> list[str]:
    """按未转义、且不在字符串内的 ``,`` 切 field 对。"""
    parts: list[str] = []
    buf: list[str] = []
    in_quote = False
    index = 0
    length = len(text)
    while index < length:
        char = text[index]
        if char == "\\" and index + 1 < length:
            buf.append(text[index:index + 2])
            index += 2
            continue
        if char == '"':
            in_quote = not in_quote
            buf.append(char)
            index += 1
            continue
        if char == "," and not in_quote:
            parts.append("".join(buf))
            buf = []
            index += 1
            continue
        buf.append(char)
        index += 1
    parts.append("".join(buf))
    return parts


def _ends_with_escaped_quote(raw: str) -> bool:
    """字符串以 ``"`` 结尾但它被反斜杠转义了（没有真正的收尾引号）。"""
    backslashes = 0
    index = len(raw) - 2
    while index >= 0 and raw[index] == "\\":
        backslashes += 1
        index -= 1
    return backslashes % 2 == 1


def parse_field_value(raw: str) -> object:
    """把一个 field value 原文解析成 Python 值（float/int/bool/str）。"""
    if raw == "":
        raise ValueError("missing field value")
    if raw.startswith('"'):
        if len(raw) < 2 or not raw.endswith('"') or _ends_with_escaped_quote(raw):
            raise ValueError("unbalanced quotes in field string")
        return _unescape_string(raw[1:-1])
    lowered = raw.lower()
    if lowered in ("t", "true"):
        return True
    if lowered in ("f", "false"):
        return False
    if raw.endswith("i") or raw.endswith("I"):
        if not _INT_RE.match(raw):
            raise ValueError(f"invalid number {raw!r}")
        return int(raw[:-1])
    if raw.endswith("u"):
        if not _UINT_RE.match(raw):
            raise ValueError(f"invalid number {raw!r}")
        return int(raw[:-1])
    if _FLOAT_RE.match(raw):
        return float(raw)
    raise ValueError(f"invalid field value {raw!r}")


def parse_fields(text: str) -> dict[str, object]:
    """解析 field set；至少一个 field，否则报 ``missing fields``。"""
    if not text.strip():
        raise ValueError("missing fields")
    fields: dict[str, object] = {}
    for chunk in _split_fields(text):
        if chunk == "":
            raise ValueError("missing field key")
        key, sep, raw = _split_pair(chunk)
        if not sep:
            raise ValueError(f"missing field value for field {chunk!r}")
        field_key = _unescape(key, "=, ")
        if not field_key:
            raise ValueError("missing field key")
        fields[field_key] = parse_field_value(raw)
    if not fields:
        raise ValueError("missing fields")
    return fields


def parse_line(line: str, precision: str = "ns", now_ns: int | None = None) -> Point:
    """解析一行 line protocol；语法错抛 :class:`LineProtocolError`。"""
    text = line.rstrip("\r\n")
    try:
        head_text, fields_text, ts_text = _split_sections(text)
        measurement, tags = _parse_head(head_text)
        fields = parse_fields(fields_text)
        if ts_text is None:
            raw_time = int(now_ns if now_ns is not None else time.time_ns())
        else:
            if not _TS_RE.match(ts_text):
                raise ValueError(f"invalid timestamp {ts_text!r}")
            multiplier = PRECISION_MULTIPLIER[normalize_precision(precision)]
            raw_time = int(ts_text) * multiplier
    except ValueError as exc:
        raise LineProtocolError(text, str(exc)) from None
    return Point(measurement=measurement, tags=tags, fields=fields, time_ns=raw_time)


def parse_batch(text: str, precision: str = "ns",
                now_ns: int | None = None) -> tuple[list[Point], LineProtocolError | None]:
    """逐行解析一批点。

    返回 ``(已解析出的点, 第一条错误)``：错误之前解析成功的点仍应写入（真实
    InfluxDB 1.8 在遇到坏行之前的点已经落盘），错误之后的剩余行不再解析。
    空行（含纯空白行）跳过。
    """
    points: list[Point] = []
    if not text:
        return points, None
    stamp = now_ns if now_ns is not None else time.time_ns()
    for raw_line in text.split("\n"):
        line = raw_line.rstrip("\r")
        if not line.strip():
            continue
        try:
            points.append(parse_line(line, precision=precision, now_ns=stamp))
        except LineProtocolError as exc:
            return points, exc
    return points, None
