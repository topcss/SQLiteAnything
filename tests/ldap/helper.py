"""测试用：进程内起一个 LDAP v3 服务 + 手写 BER 报文的原始 socket 客户端。

不依赖 ldap3：所有请求报文按 RFC 4511 的 BER 线上格式手工拼（测试侧独立实现，
不复用 ``server/ldap/ber.py``），这样长度编码、tag、过滤器结构都在测试里显式可见。
"""
from __future__ import annotations

import os
import shutil
import socket
import sys
import tempfile
import time

ROOT = os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
if ROOT not in sys.path:
    sys.path.insert(0, ROOT)

from server.daemon import Server  # noqa: E402
from server.ldap import LdapMiddleware  # noqa: E402

# ---------------------------------------------------------------- 结果码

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

# ---------------------------------------------------------------- BER 编码


def enc_len(length: int) -> bytes:
    """BER 长度编码：<128 短格式，否则长格式（测试侧独立实现）。"""
    if length < 0x80:
        return bytes([length])
    raw = length.to_bytes((length.bit_length() + 7) // 8, "big")
    return bytes([0x80 | len(raw)]) + raw


def tlv(tag: int, body: bytes) -> bytes:
    return bytes([tag]) + enc_len(len(body)) + body


def enc_int(value: int, tag: int = 0x02) -> bytes:
    if value == 0:
        raw = b"\x00"
    else:
        length = (value.bit_length() + 8) // 8
        raw = value.to_bytes(length, "big", signed=True)
        while len(raw) > 1 and raw[0] == 0 and not raw[1] & 0x80:
            raw = raw[1:]
    return tlv(tag, raw)


def enc_enum(value: int) -> bytes:
    return enc_int(value, tag=0x0A)


def enc_bool(value: bool) -> bytes:
    return tlv(0x01, b"\xff" if value else b"\x00")


def enc_octet(value) -> bytes:
    raw = value.encode("utf-8") if isinstance(value, str) else bytes(value)
    return tlv(0x04, raw)


def enc_null() -> bytes:
    return tlv(0x05, b"")


def enc_seq(*items: bytes) -> bytes:
    return tlv(0x30, b"".join(items))


def enc_set(*items: bytes) -> bytes:
    return tlv(0x31, b"".join(items))


# ---------------------------------------------------------------- 请求报文


def message(message_id: int, op: bytes, controls: bytes = b"") -> bytes:
    """LDAPMessage ::= SEQUENCE { messageID, protocolOp, controls [0] OPTIONAL }。"""
    body = enc_int(message_id) + op + controls
    return enc_seq(body)


def bind_op(dn: str = "", password: str = "", *, version: int = 3) -> bytes:
    auth = tlv(0x80, password.encode("utf-8"))  # simple [0] OCTET STRING
    return tlv(0x60, enc_int(version) + enc_octet(dn) + auth)


def bind_sasl_op(dn: str = "", mechanism: str = "DIGEST-MD5",
                 credentials: bytes | None = None) -> bytes:
    body = enc_octet(mechanism)
    if credentials is not None:
        body += enc_octet(credentials)
    return tlv(0x60, enc_int(3) + enc_octet(dn) + tlv(0xA3, body))


# ---- 过滤器


def f_and(*filters: bytes) -> bytes:
    return tlv(0xA0, b"".join(filters))


def f_or(*filters: bytes) -> bytes:
    return tlv(0xA1, b"".join(filters))


def f_not(inner: bytes) -> bytes:
    return tlv(0xA2, inner)


def f_eq(attr: str, value: str) -> bytes:
    return tlv(0xA3, enc_octet(attr) + enc_octet(value))


def f_ge(attr: str, value: str) -> bytes:
    return tlv(0xA5, enc_octet(attr) + enc_octet(value))


def f_le(attr: str, value: str) -> bytes:
    return tlv(0xA6, enc_octet(attr) + enc_octet(value))


def f_present(attr: str) -> bytes:
    return tlv(0x87, attr.encode("utf-8"))


def f_sub(attr: str, *, initial: str | None = None, any_: list[str] | None = None,
          final: str | None = None) -> bytes:
    parts = b""
    if initial is not None:
        parts += tlv(0x80, initial.encode("utf-8"))
    for item in any_ or []:
        parts += tlv(0x81, item.encode("utf-8"))
    if final is not None:
        parts += tlv(0x82, final.encode("utf-8"))
    return tlv(0xA4, enc_octet(attr) + tlv(0x30, parts))


def f_approx(attr: str, value: str) -> bytes:
    return tlv(0xA8, enc_octet(attr) + enc_octet(value))


def search_op(base: str = "", scope: int = 2, filt: bytes | None = None,
              attrs: list[str] | None = None, *, size_limit: int = 0,
              time_limit: int = 0, types_only: bool = False,
              deref: int = 0) -> bytes:
    if filt is None:
        filt = f_present("objectClass")
    attr_seq = enc_seq(*[enc_octet(item) for item in (attrs or [])])
    body = (enc_octet(base) + enc_enum(scope) + enc_enum(deref)
            + enc_int(size_limit) + enc_int(time_limit) + enc_bool(types_only)
            + filt + attr_seq)
    return tlv(0x63, body)


def _attr_list(attrs) -> bytes:
    """attrs 可以是 dict {attr: [values]} 或 [(attr, [values]), ...]。"""
    items = attrs.items() if isinstance(attrs, dict) else attrs
    out = []
    for name, values in items:
        if isinstance(values, (str, bytes)):
            values = [values]
        out.append(enc_seq(enc_octet(name),
                           enc_set(*[enc_octet(v) for v in values])))
    return enc_seq(*out)


def add_op(dn: str, attrs) -> bytes:
    return tlv(0x68, enc_octet(dn) + _attr_list(attrs))


def del_op(dn: str) -> bytes:
    return tlv(0x4A, dn.encode("utf-8"))


def modify_op(dn: str, changes) -> bytes:
    """changes: [(op, attr, values), ...]；op 0=add 1=delete 2=replace。"""
    encoded = []
    for op, attr, values in changes:
        if isinstance(values, (str, bytes)):
            values = [values]
        mod = enc_seq(enc_octet(attr),
                      enc_set(*[enc_octet(v) for v in values]))
        encoded.append(enc_seq(enc_enum(op), mod))
    return tlv(0x66, enc_octet(dn) + enc_seq(*encoded))


def modify_dn_op(dn: str, newrdn: str, *, delete_old: bool = True,
                 new_superior: str | None = None) -> bytes:
    body = enc_octet(dn) + enc_octet(newrdn) + enc_bool(delete_old)
    if new_superior is not None:
        body += tlv(0x80, new_superior.encode("utf-8"))
    return tlv(0x6C, body)


def compare_op(dn: str, attr: str, value: str) -> bytes:
    return tlv(0x6E, enc_octet(dn) + enc_seq(enc_octet(attr), enc_octet(value)))


def abandon_op(message_id: int) -> bytes:
    return tlv(0x50, enc_int(message_id)[2:])


def unbind_op() -> bytes:
    return tlv(0x42, b"")


def extended_op(oid: str, value: bytes | None = None) -> bytes:
    body = tlv(0x80, oid.encode("utf-8"))
    if value is not None:
        body += tlv(0x81, value)
    return tlv(0x77, body)


def control(oid: str, critical: bool = False, value: bytes | None = None) -> bytes:
    body = enc_octet(oid)
    if critical:
        body += enc_bool(True)
    if value is not None:
        body += enc_octet(value)
    return enc_seq(body)


def controls(*items: bytes) -> bytes:
    return tlv(0xA0, b"".join(items))


# ---------------------------------------------------------------- BER 解码


class Node:
    def __init__(self, tag: int, content: bytes, children: list["Node"] | None):
        self.tag = tag
        self.content = content
        self.children = children

    def __repr__(self) -> str:
        return f"Node(0x{self.tag:02x}, len={len(self.content)})"


def parse_one(data: bytes, offset: int = 0) -> tuple[Node, int]:
    if offset + 2 > len(data):
        raise ValueError("BER 数据被截断")
    tag = data[offset]
    offset += 1
    first = data[offset]
    offset += 1
    if first & 0x80:
        count = first & 0x7F
        length = int.from_bytes(data[offset:offset + count], "big")
        offset += count
    else:
        length = first
    content = data[offset:offset + length]
    if len(content) != length:
        raise ValueError("BER 内容长度不足")
    offset += length
    children = None
    if tag & 0x20:
        children = []
        pos = 0
        while pos < len(content):
            child, pos = parse_one(content, pos)
            children.append(child)
    return Node(tag, content, children), offset


def parse_all(data: bytes) -> list[Node]:
    nodes = []
    pos = 0
    while pos < len(data):
        node, pos = parse_one(data, pos)
        nodes.append(node)
    return nodes


def _int(node: Node) -> int:
    return int.from_bytes(node.content, "big", signed=True)


class Response:
    """一条已解码的 LDAPMessage。"""

    def __init__(self, raw: bytes, message_id: int, op: Node) -> None:
        self.raw = raw
        self.message_id = message_id
        self.op = op
        self.op_tag = op.tag

    @property
    def result_code(self) -> int:
        return _int(self.op.children[0])

    @property
    def matched_dn(self) -> str:
        return self.op.children[1].content.decode("utf-8")

    @property
    def diagnostic(self) -> str:
        return self.op.children[2].content.decode("utf-8")

    # ---- SearchResultEntry (0x64) ----
    @property
    def dn(self) -> str:
        return self.op.children[0].content.decode("utf-8")

    @property
    def attrs(self) -> dict[str, list[str]]:
        result: dict[str, list[str]] = {}
        attr_list = self.op.children[1]
        for partial in attr_list.children or []:
            name = partial.children[0].content.decode("utf-8")
            values = [item.content.decode("utf-8")
                      for item in (partial.children[1].children or [])]
            result[name] = values
        return result

    @property
    def attrs_lower(self) -> dict[str, list[str]]:
        return {key.lower(): value for key, value in self.attrs.items()}

    def __repr__(self) -> str:
        return (f"Response(id={self.message_id}, op=0x{self.op_tag:02x}, "
                f"code={self.result_code if self.op_tag not in (0x64,) else '-'})")


def decode_message(raw: bytes) -> Response:
    outer = parse_one(raw)[0]
    assert outer.tag == 0x30, f"LDAPMessage 外层应为 SEQUENCE，收到 0x{outer.tag:02x}"
    message_id = _int(outer.children[0])
    return Response(raw, message_id, outer.children[1])


# ---------------------------------------------------------------- 测试客户端


def recv_exact(sock: socket.socket, size: int) -> bytes:
    chunks: list[bytes] = []
    remaining = size
    while remaining:
        chunk = sock.recv(remaining)
        if not chunk:
            raise EOFError("连接已被对端关闭")
        chunks.append(chunk)
        remaining -= len(chunk)
    return b"".join(chunks)


def read_frame(sock: socket.socket) -> bytes:
    """读一条完整 LDAPMessage 的原始字节（含 tag + length）。"""
    head = recv_exact(sock, 1)
    first = recv_exact(sock, 1)[0]
    prefix = head + bytes([first])
    if first & 0x80:
        count = first & 0x7F
        length_bytes = recv_exact(sock, count)
        length = int.from_bytes(length_bytes, "big")
        prefix += length_bytes
    else:
        length = first
    body = recv_exact(sock, length) if length else b""
    return prefix + body


class LdapTestClient:
    """原始 socket 的 LDAP 客户端：发什么、收什么都在测试里写清楚。"""

    def __init__(self, port: int, timeout: float = 5.0) -> None:
        self.port = port
        self.timeout = timeout
        self.sock = socket.create_connection(("127.0.0.1", port), timeout=timeout)
        self.sock.settimeout(timeout)
        self._mid = 0
        self.closed = False

    def next_id(self) -> int:
        self._mid += 1
        return self._mid

    # ---- 收发

    def sendraw(self, data: bytes) -> None:
        self.sock.sendall(data)

    def read_frame(self, timeout: float | None = None) -> bytes:
        self.sock.settimeout(self.timeout if timeout is None else timeout)
        try:
            return read_frame(self.sock)
        finally:
            self.sock.settimeout(self.timeout)

    def read_message(self, timeout: float | None = None) -> Response:
        return decode_message(self.read_frame(timeout))

    def send_op(self, op: bytes, message_id: int | None = None,
                *, expect_id: bool = True, controls_bytes: bytes = b"") -> int:
        mid = self.next_id() if message_id is None else message_id
        self.sendraw(message(mid, op, controls_bytes))
        return mid

    def request(self, op: bytes, message_id: int | None = None, *,
                controls_bytes: bytes = b"") -> Response:
        mid = self.send_op(op, message_id, controls_bytes=controls_bytes)
        response = self.read_message()
        if message_id is None:
            assert response.message_id == mid, (
                f"响应 messageID {response.message_id} != 请求 {mid}")
        return response

    # ---- 便捷操作

    def bind(self, dn: str = "", password: str = "", **kwargs) -> Response:
        return self.request(bind_op(dn, password, **kwargs))

    def search(self, base: str = "", scope: int = 2, filt: bytes | None = None,
               attrs: list[str] | None = None, **kwargs) -> tuple[list[Response], Response]:
        mid = self.send_op(search_op(base, scope, filt, attrs, **kwargs))
        entries: list[Response] = []
        while True:
            response = self.read_message()
            assert response.message_id == mid
            if response.op_tag == 0x64:
                entries.append(response)
                continue
            assert response.op_tag == 0x65, f"期望 SearchResultDone，收到 {response!r}"
            return entries, response

    def add(self, dn: str, attrs) -> Response:
        resp = self.request(add_op(dn, attrs))
        assert resp.op_tag == 0x69, resp
        return resp

    def delete(self, dn: str) -> Response:
        resp = self.request(del_op(dn))
        assert resp.op_tag == 0x6B, resp
        return resp

    def modify(self, dn: str, changes) -> Response:
        resp = self.request(modify_op(dn, changes))
        assert resp.op_tag == 0x67, resp
        return resp

    def modify_dn(self, dn: str, newrdn: str, **kwargs) -> Response:
        resp = self.request(modify_dn_op(dn, newrdn, **kwargs))
        assert resp.op_tag == 0x6D, resp
        return resp

    def compare(self, dn: str, attr: str, value: str) -> Response:
        resp = self.request(compare_op(dn, attr, value))
        assert resp.op_tag == 0x6F, resp
        return resp

    def extended(self, oid: str, value: bytes | None = None) -> Response:
        resp = self.request(extended_op(oid, value))
        assert resp.op_tag == 0x78, resp
        return resp

    def abandon(self, target_id: int) -> int:
        return self.send_op(abandon_op(target_id))

    def unbind(self) -> None:
        try:
            self.sendraw(message(self.next_id(), unbind_op()))
        except OSError:
            pass
        self.close()

    # ---- 边界断言辅助

    def expect_no_message(self, timeout: float = 0.35) -> bool:
        try:
            self.read_message(timeout)
        except (TimeoutError, socket.timeout):
            return True
        return False

    def expect_closed(self, timeout: float = 3.0) -> bool:
        deadline = time.monotonic() + timeout
        self.sock.settimeout(0.2)
        try:
            while time.monotonic() < deadline:
                try:
                    data = self.sock.recv(1)
                except TimeoutError:
                    continue
                except OSError:
                    return True
                if not data:
                    return True
        finally:
            try:
                self.sock.settimeout(self.timeout)
            except OSError:
                pass
        return False

    def close(self) -> None:
        if self.closed:
            return
        self.closed = True
        try:
            self.sock.shutdown(socket.SHUT_RDWR)
        except OSError:
            pass
        try:
            self.sock.close()
        except OSError:
            pass

    def __enter__(self) -> "LdapTestClient":
        return self

    def __exit__(self, *exc) -> None:
        self.close()


# ---------------------------------------------------------------- 测试服务


class LdapTestServer:
    """临时目录 + 随机端口，退出时自动清理。"""

    def __init__(self, **config) -> None:
        self.tmp = tempfile.mkdtemp(prefix="sqliteany_ldap_")
        self.options = {"data_dir": self.tmp, "port": 0}
        self.options.update(config)
        self.middleware = LdapMiddleware(self.options)
        self.server = Server(self.middleware, bind="127.0.0.1", port=0)
        self.port = self.server.start()
        self.middleware.port = self.port

    def client(self, **kwargs) -> LdapTestClient:
        return LdapTestClient(self.port, **kwargs)

    def restart(self) -> None:
        """用同一个数据文件重启服务（验证持久化）。"""
        self.server.shutdown()
        self.middleware = LdapMiddleware(dict(self.options))
        self.server = Server(self.middleware, bind="127.0.0.1", port=0)
        self.port = self.server.start()
        self.middleware.port = self.port

    def stop(self) -> None:
        try:
            self.server.shutdown()
        finally:
            shutil.rmtree(self.tmp, ignore_errors=True)

    def __enter__(self) -> "LdapTestServer":
        return self

    def __exit__(self, *exc) -> None:
        self.stop()
