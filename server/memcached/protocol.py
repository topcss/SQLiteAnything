"""Memcached 文本协议：行读取、命令分词、参数解析与错误文案。

只做标准库实现；二进制协议（magic 0x80）、UDP、SASL 都不在这里处理，
由 ``core.py`` 明确关闭/拒绝，见 ``docs/memcached.md`` 第 5 节。
"""
from __future__ import annotations

import re

CRLF = b"\r\n"
MAX_KEY_BYTES = 250
#: 非 get/gets 命令的单行上限（真实 memcached 超过 1024 字节无换行即断开）
MAX_COMMAND_LINE = 1024
#: get/gets 多 key 行允许更长一些，但仍设上限防止内存被读爆
MAX_GET_LINE = 16 * 1024
MAX_FLAGS = 0xFFFFFFFF
MAX_UINT64 = (1 << 64) - 1
#: 相对过期秒数与绝对 unix 时间的分界：30 天
EXPTIME_RELATIVE_MAX = 30 * 86400

CLIENT_BAD_LINE = "CLIENT_ERROR bad command line format"
CLIENT_BAD_CHUNK = "CLIENT_ERROR bad data chunk"
CLIENT_BAD_DELTA = "CLIENT_ERROR invalid numeric delta argument"
CLIENT_BAD_EXPTIME = "CLIENT_ERROR invalid exptime argument"
CLIENT_NON_NUMERIC = "CLIENT_ERROR cannot increment or decrement non-numeric value"
CLIENT_DELETE_USAGE = ("CLIENT_ERROR bad command line format.  "
                       "Usage: delete <key> [noreply]")
SERVER_TOO_LARGE = "SERVER_ERROR object too large for cache"
ERROR = "ERROR"

_UINT_RE = re.compile(rb"^[0-9]+$")
_INT_RE = re.compile(rb"^-?[0-9]+$")


class LineTooLong(Exception):
    """命令行超过协议上限：按真实 memcached 行为断开连接。"""


class BinaryProtocol(Exception):
    """收到二进制协议魔数（0x80）：本实现不支持，直接断开。"""


class LineReader:
    """在 socket 上按行/按字节读取，保留缓冲区以支持流水线。"""

    def __init__(self, sock, on_read=None) -> None:
        self.sock = sock
        self.buf = bytearray()
        self.on_read = on_read

    def _recv(self) -> None:
        chunk = self.sock.recv(65536)
        if not chunk:
            raise EOFError
        if self.on_read is not None:
            self.on_read(len(chunk))
        self.buf.extend(chunk)

    def read_line(self) -> bytes:
        """读一行命令（去掉行尾 ``\\r?\\n``）。"""
        if not self.buf:
            self._recv()
            if self.buf and self.buf[0] == 0x80:
                raise BinaryProtocol
        while True:
            index = self.buf.find(b"\n")
            if index >= 0:
                line = bytes(self.buf[:index])
                del self.buf[:index + 1]
                if line.endswith(b"\r"):
                    line = line[:-1]
                return line
            is_get = self.buf.startswith(b"get ") or self.buf.startswith(b"gets ")
            limit = MAX_GET_LINE if is_get else MAX_COMMAND_LINE
            if len(self.buf) > limit:
                raise LineTooLong
            self._recv()

    def read_exact(self, size: int) -> bytes:
        while len(self.buf) < size:
            self._recv()
        data = bytes(self.buf[:size])
        del self.buf[:size]
        return data


def tokenize(line: bytes) -> list[bytes]:
    """按空格分词（连续空格与首尾空格忽略；控制字符留在 token 里由 key 校验拒绝）。"""
    return [token for token in line.split(b" ") if token]


def valid_key(key: bytes) -> bool:
    """key 1..250 字节，不含空格与控制字符（0x00-0x20、0x7F）。"""
    if not key or len(key) > MAX_KEY_BYTES:
        return False
    return not any(byte <= 0x20 or byte == 0x7F for byte in key)


def parse_uint(raw: bytes, max_value: int) -> int | None:
    """解析十进制无符号整数（不接受正负号与空白）。"""
    if not _UINT_RE.match(raw):
        return None
    stripped = raw.lstrip(b"0") or b"0"
    if len(stripped) > 20:
        return None
    value = int(raw)
    if value > max_value:
        return None
    return value


def parse_int32(raw: bytes) -> int | None:
    """解析有符号 32 位整数（exptime 用）。"""
    if not _INT_RE.match(raw):
        return None
    stripped = raw.lstrip(b"-").lstrip(b"0") or b"0"
    if len(stripped) > 10:
        return None
    value = int(raw)
    if value < -(2 ** 31) or value > 2 ** 31 - 1:
        return None
    return value


def expiry_at_ms(exptime: int, now_ms: int) -> int | None:
    """把 memcached 的 exptime 换算成绝对毫秒时间戳；``None`` 表示永不过期。

    - ``0``：永不过期
    - 负数：按已过期处理（与真实 memcached 的 realtime() 一致）
    - ``1 .. 30 天``：相对当前时间的秒数
    - ``> 30 天``：绝对 unix 时间（秒）
    """
    if exptime == 0:
        return None
    if exptime < 0:
        return 0
    if exptime > EXPTIME_RELATIVE_MAX:
        return exptime * 1000
    return now_ms + exptime * 1000
