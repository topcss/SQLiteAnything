"""LDAP v3 子集服务端：连接层（TCP + BER 分帧）与操作分发。

与 MQTT 一样不是 RESP 协议，``LdapHandler`` 自己实现 ``serve_loop``：

1. 用 :class:`_FrameReader` 按 BER 外层 SEQUENCE 的长度字段读完整 LDAPMessage，
   天然处理 TCP 分包 / 粘包与长格式长度；
2. 解出 messageID、protocolOp（可选 controls[0]，只解析不解释）；
3. 按 protocolOp 分发：Bind / Search / Add / Del / Modify / ModifyDN / Compare /
   Extended / Abandon / Unbind；
4. 每个请求按 RFC 回对应 response；搜索先逐条 SearchResultEntry 再 SearchResultDone；
5. 连接到关闭时统一收尾（Unbind、EOF、协议错误、服务停止）。

写操作在配置了 ``admin_password`` 时需要先以 admin DN simple bind（否则 50
insufficientAccessRights）；未配置密码时为开放模式（匿名可读写，与其它中间件的空
auth 同口径）。只读的 Search / Compare / Root DSE 不受限制。
"""
from __future__ import annotations

import hmac
import os
import socket
import sqlite3
import threading
import traceback

from ..daemon import Handler, Middleware
from ..log import log
from ..version import __version__
from . import ber, protocol
from .ber import MAX_MESSAGE_BYTES, Reader
from .dn import (
    DNError, canonical_dn, canonical_from_rdns, format_dn, parse_dn, parse_rdn,
)
from .engine import LdapEngine
from .errors import (
    AUTH_METHOD_NOT_SUPPORTED, COMPARE_FALSE, COMPARE_TRUE,
    ENTRY_ALREADY_EXISTS, INSUFFICIENT_ACCESS_RIGHTS, INVALID_CREDENTIALS,
    INVALID_DN_SYNTAX, LdapError, NAMING_VIOLATION, NO_SUCH_ATTRIBUTE,
    NO_SUCH_OBJECT, NOT_ALLOWED_ON_NON_LEAF, OBJECT_CLASS_VIOLATION,
    OPERATIONS_ERROR, OTHER, PROTOCOL_ERROR, SIZE_LIMIT_EXCEEDED, SUCCESS,
    UNWILLING_TO_PERFORM,
)

__all__ = ["LdapMiddleware", "LdapHandler", "find_live_ldap"]

#: 默认 admin DN；只有配置了 admin_password 才启用鉴权
DEFAULT_ADMIN_DN = "cn=admin,dc=example,dc=com"
DEFAULT_NAMING_CONTEXTS = "dc=example,dc=com"

# Protocol-op tags（RFC 4511 §4.2–§4.14）与 response 对应关系
OP_BIND_REQUEST = 0x60
OP_BIND_RESPONSE = 0x61
OP_UNBIND_REQUEST = 0x42
OP_SEARCH_REQUEST = 0x63
OP_SEARCH_ENTRY = 0x64
OP_SEARCH_DONE = 0x65
OP_MODIFY_REQUEST = 0x66
OP_MODIFY_RESPONSE = 0x67
OP_ADD_REQUEST = 0x68
OP_ADD_RESPONSE = 0x69
OP_DEL_REQUEST = 0x4A
OP_DEL_RESPONSE = 0x6B
OP_MODIFY_DN_REQUEST = 0x6C
OP_MODIFY_DN_RESPONSE = 0x6D
OP_COMPARE_REQUEST = 0x6E
OP_COMPARE_RESPONSE = 0x6F
OP_ABANDON_REQUEST = 0x50
OP_EXTENDED_REQUEST = 0x77
OP_EXTENDED_RESPONSE = 0x78

_RESPONSE_TAG = {
    OP_BIND_REQUEST: OP_BIND_RESPONSE,
    OP_SEARCH_REQUEST: OP_SEARCH_DONE,
    OP_ADD_REQUEST: OP_ADD_RESPONSE,
    OP_DEL_REQUEST: OP_DEL_RESPONSE,
    OP_MODIFY_REQUEST: OP_MODIFY_RESPONSE,
    OP_MODIFY_DN_REQUEST: OP_MODIFY_DN_RESPONSE,
    OP_COMPARE_REQUEST: OP_COMPARE_RESPONSE,
    OP_EXTENDED_REQUEST: OP_EXTENDED_RESPONSE,
}

#: 进程内「数据文件路径 → 运行中的 LDAP 实例」，控制台可用来判断在线/复用引擎
_LIVE: dict[str, "LdapMiddleware"] = {}
_LIVE_LOCK = threading.Lock()


def _register_live(middleware: "LdapMiddleware") -> None:
    with _LIVE_LOCK:
        _LIVE[middleware.path] = middleware


def _unregister_live(middleware: "LdapMiddleware") -> None:
    with _LIVE_LOCK:
        if _LIVE.get(middleware.path) is middleware:
            _LIVE.pop(middleware.path, None)


def find_live_ldap(path: str) -> "LdapMiddleware | None":
    """按 ``ldap.db`` 的绝对路径找同进程内运行中的 LDAP 服务；没有返回 ``None``。"""
    key = os.path.abspath(path)
    with _LIVE_LOCK:
        return _LIVE.get(key)


# ---------------------------------------------------------------- TCP 分帧


class _FrameReader:
    """带缓冲的 BER 帧读取器：每次读够外层 SEQUENCE 的长度再返回一整帧。"""

    def __init__(self, sock: socket.socket,
                 max_bytes: int = MAX_MESSAGE_BYTES) -> None:
        self.sock = sock
        self.max_bytes = max_bytes
        self.buf = bytearray()

    def _fill(self, needed: int) -> bool:
        """确保缓冲区至少 ``needed`` 字节；对端 EOF 返回 ``False``。"""
        while len(self.buf) < needed:
            chunk = self.sock.recv(65536)
            if not chunk:
                return False
            self.buf.extend(chunk)
        return True

    def read_frame(self) -> bytes | None:
        """读一条完整 LDAPMessage；在帧边界 EOF 返回 ``None``。"""
        if not self._fill(1):
            if self.buf:
                raise ConnectionError("连接在帧边界前被关闭")
            return None
        if self.buf[0] != 0x30:
            raise ber.BerError(
                f"LDAPMessage 外层必须是 SEQUENCE(0x30)，收到 0x{self.buf[0]:02x}")
        if not self._fill(2):
            raise ConnectionError("读取长度字段时连接被关闭")
        first = self.buf[1]
        if first == 0x80:
            raise ber.BerError("LDAP BER 不允许不定长编码")
        if first & 0x80:
            count = first & 0x7F
            if count > 4:
                raise ber.BerError(f"长度字段 {count} 字节过多")
            header_len = 2 + count
            if not self._fill(header_len):
                raise ConnectionError("读取长格式长度时连接被关闭")
            length = int.from_bytes(self.buf[2:header_len], "big")
        else:
            header_len = 2
            length = first
        if length > self.max_bytes:
            raise ber.BerError(f"报文长度 {length} 超过上限 {self.max_bytes}")
        total = header_len + length
        if not self._fill(total):
            raise ConnectionError("报文体被截断")
        raw = bytes(self.buf[:total])
        del self.buf[:total]
        return raw


# ---------------------------------------------------------------- 报文解析


def _parse_controls(content: bytes) -> list[tuple[str, bool, bytes | None]]:
    """解析 controls [0] ::= SEQUENCE OF Control；只解析不解释语义。"""
    reader = Reader(content)
    controls: list[tuple[str, bool, bytes | None]] = []
    while not reader.eof():
        tag, item = reader.read()
        if tag != ber.TAG_SEQUENCE:
            raise ber.BerError("Control 必须是 SEQUENCE")
        inner = Reader(item)
        oid = inner.read_text()
        critical = False
        value: bytes | None = None
        if not inner.eof() and inner.peek_tag() == ber.TAG_BOOLEAN:
            critical = inner.read_bool()
        if not inner.eof():
            value = inner.read_octet()
        if not inner.eof():
            raise ber.BerError("Control 有多余字段")
        controls.append((oid, critical, value))
    return controls


def _parse_message(raw: bytes):
    """解出 ``(messageID, protocolOp tag, protocolOp content, controls)``。"""
    reader = Reader(raw)
    tag, content = reader.read()
    if tag != ber.TAG_SEQUENCE:
        raise ber.BerError("LDAPMessage 外层必须是 SEQUENCE")
    if not reader.eof():
        raise ber.BerError("LDAPMessage 外层 SEQUENCE 后有多余字节")
    inner = Reader(content)
    message_id = inner.read_int()
    if message_id < 0:
        raise ber.BerError("messageID 不能为负数")
    op_tag, op_content = inner.read()
    controls: list[tuple[str, bool, bytes | None]] = []
    if not inner.eof():
        ctrl_tag, ctrl_content = inner.read()
        if ctrl_tag != 0xA0:
            raise ber.BerError(f"可选的 controls 应使用 [0] (0xA0)，收到 0x{ctrl_tag:02x}")
        controls = _parse_controls(ctrl_content)
        if not inner.eof():
            raise ber.BerError("LDAPMessage 在 controls 后有多余字节")
    return message_id, op_tag, op_content, controls


def _copy_attrs(attrs: dict) -> dict:
    return {key: {"name": item["name"], "values": list(item["values"])}
            for key, item in attrs.items()}


def _dedupe_add(attrs: dict, name: str, values: list[str]) -> None:
    key = name.lower()
    item = attrs.get(key)
    if item is None:
        attrs[key] = {"name": name, "values": []}
        item = attrs[key]
    for value in values:
        if not any(existing.casefold() == value.casefold()
                   for existing in item["values"]):
            item["values"].append(value)


def _parse_attribute_list(content: bytes) -> dict:
    """解析 AttributeList（SEQUENCE OF SEQUENCE { type, SET OF value }）。"""
    reader = Reader(content)
    attrs: dict = {}
    while not reader.eof():
        tag, item = reader.read()
        if tag != ber.TAG_SEQUENCE:
            raise ber.BerError("Attribute 必须是 SEQUENCE")
        inner = Reader(item)
        name = inner.read_text().strip()
        if not name:
            raise LdapError(PROTOCOL_ERROR, "属性名为空")
        tag, values_content = inner.read()
        if tag != ber.TAG_SET:
            raise ber.BerError("Attribute 的值集合必须是 SET")
        if not inner.eof():
            raise ber.BerError("Attribute 有多余字段")
        values_reader = Reader(values_content)
        values = []
        while not values_reader.eof():
            values.append(values_reader.read_text())
        _dedupe_add(attrs, name, values)
    return attrs


# ---------------------------------------------------------------- 连接处理器


class LdapHandler(Handler):
    """一条 LDAP 客户端连接。"""

    def __init__(self, sock: socket.socket, addr, middleware: "LdapMiddleware") -> None:
        super().__init__(sock, addr)
        self.mw = middleware
        self.peer = f"{addr[0]}:{addr[1]}" if addr else "-"
        self.bound_admin = False
        self.bound_dn = ""
        self.reason = "连接结束"

    # ------------------------------------------------------------ 发送

    def _send_frame(self, data: bytes) -> bool:
        if not data or self.closed:
            return False
        with self._lock:
            if self.closed:
                return False
            try:
                self.sock.sendall(data)
            except OSError:
                self.closed = True
                return False
        return True

    def _send_result(self, message_id: int, response_tag: int, code: int,
                     matched_dn: str = "", diagnostic: str = "") -> None:
        self._send_frame(protocol.encode_message(
            message_id, response_tag,
            protocol.encode_result(code, matched_dn, diagnostic)))

    def _send_error(self, message_id: int, request_tag: int,
                    exc: LdapError) -> None:
        response_tag = _RESPONSE_TAG.get(request_tag, OP_EXTENDED_RESPONSE)
        self._send_result(message_id, response_tag, exc.code,
                          exc.matched_dn, exc.message)

    # ------------------------------------------------------------ 连接循环

    def serve_loop(self) -> None:
        reader = _FrameReader(self.sock, MAX_MESSAGE_BYTES)
        try:
            while not self.closed and not self.mw.closed:
                raw = reader.read_frame()
                if raw is None:
                    self.reason = "对端关闭"
                    break
                action = self._handle_frame(raw)
                if action == "close":
                    break
        except ber.BerError as exc:
            self.reason = f"协议错误：{exc}"
            log("WARN", f"[ldap] {self.peer} BER 错误：{exc}，断开连接")
        except (ConnectionError, OSError) as exc:
            self.reason = f"连接异常：{exc}"
        except Exception:  # noqa: BLE001 - 连接线程兜底
            self.reason = "服务端内部异常"
            log("ERROR", f"[ldap] {self.peer} 处理异常：{traceback.format_exc()}")
        finally:
            try:
                self.close()
            except Exception:  # noqa: BLE001
                pass
            if self.mw.verbose:
                log("INFO", f"[ldap] {self.peer} 断开（{self.reason}）")

    def close(self) -> None:
        self.closed = True
        self.mw._discard(self)
        try:
            super().close()
        except Exception:  # noqa: BLE001
            pass

    # ------------------------------------------------------------ 报文分发

    def _handle_frame(self, raw: bytes) -> str | None:
        try:
            message_id, op_tag, op_content, controls = _parse_message(raw)
        except ber.BerError as exc:
            self.reason = f"LDAPMessage 解码失败：{exc}"
            log("WARN", f"[ldap] {self.peer} 报文解码失败：{exc}，断开连接")
            return "close"
        self.mw.requests += 1
        if self.mw.verbose:
            log("INFO", f"[ldap] {self.peer} messageID={message_id} "
                        f"op=0x{op_tag:02x} controls={len(controls)}")
        if op_tag == OP_UNBIND_REQUEST:
            self.reason = "客户端 Unbind"
            return "close"
        if op_tag == OP_ABANDON_REQUEST:
            # 单连接顺序处理，没有在途请求可取消；尽力而为：忽略并保持连接。
            return None
        try:
            result = self._dispatch(message_id, op_tag, op_content)
        except LdapError as exc:
            self._send_error(message_id, op_tag, exc)
            return None
        except ber.BerError as exc:
            self._send_error(message_id, op_tag,
                             LdapError(PROTOCOL_ERROR, f"BER 解码失败：{exc}"))
            return None
        except Exception:  # noqa: BLE001 - 协议边界兜底
            log("ERROR", f"[ldap] {self.peer} 操作异常：{traceback.format_exc()}")
            self._send_error(message_id, op_tag,
                             LdapError(OTHER, "internal server error"))
            return None
        if result is not None:
            response_tag, content = result
            self._send_frame(protocol.encode_message(
                message_id, response_tag, content))
        return None

    def _dispatch(self, message_id: int, op_tag: int, content: bytes):
        if op_tag == OP_BIND_REQUEST:
            return OP_BIND_RESPONSE, self._bind(content)
        if op_tag == OP_SEARCH_REQUEST:
            self._search(message_id, content)
            return None
        if op_tag == OP_ADD_REQUEST:
            return OP_ADD_RESPONSE, self._add(content)
        if op_tag == OP_DEL_REQUEST:
            return OP_DEL_RESPONSE, self._delete(content)
        if op_tag == OP_MODIFY_REQUEST:
            return OP_MODIFY_RESPONSE, self._modify(content)
        if op_tag == OP_MODIFY_DN_REQUEST:
            return OP_MODIFY_DN_RESPONSE, self._modify_dn(content)
        if op_tag == OP_COMPARE_REQUEST:
            return OP_COMPARE_RESPONSE, self._compare(content)
        if op_tag == OP_EXTENDED_REQUEST:
            self._extended(content)
            return OP_EXTENDED_RESPONSE, protocol.encode_result(
                UNWILLING_TO_PERFORM, "",
                "extended operations (StartTLS/WhoAmI) are not supported")
        raise LdapError(OTHER, f"unsupported protocol operation 0x{op_tag:02x}")

    # ------------------------------------------------------------ Bind

    def _bind(self, content: bytes) -> bytes:
        reader = Reader(content)
        version = reader.read_int()
        name = reader.read_text()
        auth_tag, auth_content = reader.read()
        if not reader.eof():
            raise LdapError(PROTOCOL_ERROR, "BindRequest 有多余字段")
        self.bound_admin = False
        self.bound_dn = ""
        if version != 3:
            return protocol.encode_result(
                PROTOCOL_ERROR, "", f"unsupported LDAP version {version} (only 3)")
        if auth_tag == 0x80:  # simple [0]
            password = auth_content
            if name == "":
                if password == b"":
                    self.bound_dn = ""
                    return protocol.encode_result(SUCCESS)
                return protocol.encode_result(
                    INVALID_CREDENTIALS, "", "anonymous bind with a password is not allowed")
            try:
                key = canonical_dn(name)
            except DNError as exc:
                return protocol.encode_result(
                    INVALID_DN_SYNTAX, "", f"invalid bind DN: {exc}")
            if (self.mw.admin_password is not None
                    and hmac.compare_digest(key.encode("utf-8"),
                                            self.mw.admin_key.encode("utf-8"))
                    and hmac.compare_digest(password, self.mw.admin_password)):
                self.bound_admin = True
                self.bound_dn = name
                return protocol.encode_result(SUCCESS)
            return protocol.encode_result(INVALID_CREDENTIALS, "", "invalid credentials")
        if auth_tag == 0xA3:  # sasl [3]
            return protocol.encode_result(
                AUTH_METHOD_NOT_SUPPORTED, "",
                "SASL authentication is not supported; use simple bind")
        return protocol.encode_result(
            AUTH_METHOD_NOT_SUPPORTED, "",
            f"unsupported authentication choice 0x{auth_tag:02x}")

    # ------------------------------------------------------------ Search

    def _search(self, message_id: int, content: bytes) -> None:
        reader = Reader(content)
        base = reader.read_text()
        scope = reader.read_int(ber.TAG_ENUMERATED)
        _deref = reader.read_int(ber.TAG_ENUMERATED)
        size_limit = reader.read_int()
        _time_limit = reader.read_int()
        types_only = reader.read_bool()
        filter_tag, filter_content = reader.read()
        attrs_tag, attrs_content = reader.read()
        if not reader.eof():
            raise LdapError(PROTOCOL_ERROR, "SearchRequest 有多余字段")
        if attrs_tag != ber.TAG_SEQUENCE:
            raise LdapError(PROTOCOL_ERROR, "SearchRequest.attributes 必须是 SEQUENCE")
        if scope not in (0, 1, 2):
            raise LdapError(PROTOCOL_ERROR, f"invalid search scope {scope}")
        if size_limit < 0:
            raise LdapError(PROTOCOL_ERROR, "sizeLimit 不能为负数")
        requested: list[str] = []
        attrs_reader = Reader(attrs_content)
        while not attrs_reader.eof():
            requested.append(attrs_reader.read_text())
        try:
            base_key = canonical_dn(base)
        except DNError as exc:
            raise LdapError(INVALID_DN_SYNTAX, f"invalid base DN: {exc}") from exc
        node = protocol.parse_filter(ber.encode_tlv(filter_tag, filter_content))

        # Root DSE：base="" + scope=base 返回虚拟条目（不落库）
        if base_key == "" and scope == 0:
            root_attrs = protocol.root_dse_attrs(self.mw.naming_contexts, __version__)
            matched = [{"dn": "", "attrs": root_attrs}] \
                if protocol.match_filter(node, root_attrs) else []
            self._send_search_entries(message_id, matched, requested, types_only)
            self._send_result(message_id, OP_SEARCH_DONE, SUCCESS)
            return

        if base_key != "" and not self.mw.engine.exists(base_key):
            raise LdapError(NO_SUCH_OBJECT, f"base DN does not exist: {base}")

        candidates = self.mw.engine.search_scope(base_key, scope)
        matched: list[dict] = []
        exceeded = False
        for entry in candidates:
            if not protocol.match_filter(node, entry["attrs"]):
                continue
            if size_limit and len(matched) >= size_limit:
                exceeded = True
                break
            matched.append(entry)

        self._send_search_entries(message_id, matched, requested, types_only)
        if exceeded:
            self._send_result(message_id, OP_SEARCH_DONE, SIZE_LIMIT_EXCEEDED, "",
                              f"size limit {size_limit} exceeded")
        else:
            self._send_result(message_id, OP_SEARCH_DONE, SUCCESS)

    def _send_search_entries(self, message_id: int, entries: list[dict],
                             requested: list[str], types_only: bool) -> None:
        for entry in entries:
            attributes = protocol.select_attributes(
                entry["attrs"], requested, types_only)
            frame = ber.encode_sequence(
                ber.encode_int(message_id),
                protocol.encode_entry(entry["dn"], attributes))
            if not self._send_frame(frame):
                return

    # ------------------------------------------------------------ 写操作公共检查

    def _require_write(self) -> None:
        if self.mw.admin_password is not None and not self.bound_admin:
            raise LdapError(
                INSUFFICIENT_ACCESS_RIGHTS,
                "insufficient access rights: bind as the configured admin DN first")

    # ------------------------------------------------------------ Add

    def _add(self, content: bytes) -> bytes:
        reader = Reader(content)
        dn = reader.read_text()
        attrs_tag, attrs_content = reader.read()
        if not reader.eof():
            raise LdapError(PROTOCOL_ERROR, "AddRequest 有多余字段")
        if attrs_tag != ber.TAG_SEQUENCE:
            raise LdapError(PROTOCOL_ERROR, "AddRequest.attributes 必须是 SEQUENCE")
        try:
            rdns = parse_dn(dn)
        except DNError as exc:
            raise LdapError(INVALID_DN_SYNTAX, f"invalid DN: {exc}") from exc
        self._require_write()
        if not rdns:
            raise LdapError(NAMING_VIOLATION, "cannot add an empty DN")
        key = canonical_from_rdns(rdns)
        attrs = _parse_attribute_list(attrs_content)
        object_class = attrs.get("objectclass")
        if not object_class or not object_class["values"]:
            raise LdapError(OBJECT_CLASS_VIOLATION,
                            "attribute objectClass is required and must have a value")
        parent = canonical_from_rdns(rdns[1:]) if len(rdns) > 1 else ""
        if parent != "" and not self.mw.engine.exists(parent):
            raise LdapError(NO_SUCH_OBJECT,
                            "parent entry does not exist")
        display = format_dn(rdns)
        try:
            self.mw.engine.add(display, key, parent, attrs)
        except KeyError:
            raise LdapError(ENTRY_ALREADY_EXISTS,
                            "entry already exists") from None
        return protocol.encode_result(SUCCESS)

    # ------------------------------------------------------------ Del

    def _delete(self, content: bytes) -> bytes:
        dn = content.decode("utf-8", "replace")
        try:
            rdns = parse_dn(dn)
        except DNError as exc:
            raise LdapError(INVALID_DN_SYNTAX, f"invalid DN: {exc}") from exc
        self._require_write()
        if not rdns:
            raise LdapError(INVALID_DN_SYNTAX, "cannot delete the root DSE")
        key = canonical_from_rdns(rdns)
        if self.mw.engine.get(key) is None:
            raise LdapError(NO_SUCH_OBJECT, "entry does not exist")
        if self.mw.engine.count_children(key) > 0:
            raise LdapError(NOT_ALLOWED_ON_NON_LEAF,
                            "entry has child entries; delete them first")
        self.mw.engine.delete(key)
        return protocol.encode_result(SUCCESS)

    # ------------------------------------------------------------ Modify

    def _modify(self, content: bytes) -> bytes:
        reader = Reader(content)
        dn = reader.read_text()
        changes_tag, changes_content = reader.read()
        if not reader.eof():
            raise LdapError(PROTOCOL_ERROR, "ModifyRequest 有多余字段")
        if changes_tag != ber.TAG_SEQUENCE:
            raise LdapError(PROTOCOL_ERROR, "ModifyRequest.changes 必须是 SEQUENCE")
        try:
            rdns = parse_dn(dn)
        except DNError as exc:
            raise LdapError(INVALID_DN_SYNTAX, f"invalid DN: {exc}") from exc
        self._require_write()
        if not rdns:
            raise LdapError(INVALID_DN_SYNTAX, "cannot modify the root DSE")
        key = canonical_from_rdns(rdns)
        entry = self.mw.engine.get(key)
        if entry is None:
            raise LdapError(NO_SUCH_OBJECT, "entry does not exist")
        attrs = _copy_attrs(entry["attrs"])

        changes_reader = Reader(changes_content)
        while not changes_reader.eof():
            tag, change = changes_reader.read()
            if tag != ber.TAG_SEQUENCE:
                raise ber.BerError("change 必须是 SEQUENCE")
            change_reader = Reader(change)
            operation = change_reader.read_int(ber.TAG_ENUMERATED)
            mod_tag, mod_content = change_reader.read()
            if not change_reader.eof():
                raise ber.BerError("change 有多余字段")
            if mod_tag != ber.TAG_SEQUENCE:
                raise ber.BerError("modification 必须是 SEQUENCE")
            mod_reader = Reader(mod_content)
            name = mod_reader.read_text().strip()
            if not name:
                raise LdapError(PROTOCOL_ERROR, "修改的属性名为空")
            values_tag, values_content = mod_reader.read()
            if values_tag != ber.TAG_SET:
                raise ber.BerError("修改的值集合必须是 SET")
            if not mod_reader.eof():
                raise ber.BerError("modification 有多余字段")
            values: list[str] = []
            values_reader = Reader(values_content)
            while not values_reader.eof():
                values.append(values_reader.read_text())
            attr_key = name.lower()
            if operation == 0:  # add
                _dedupe_add(attrs, name, values)
            elif operation == 1:  # delete
                item = attrs.get(attr_key)
                if item is None:
                    raise LdapError(NO_SUCH_ATTRIBUTE,
                                    f"attribute {name} does not exist")
                if not values:
                    attrs.pop(attr_key, None)
                else:
                    for value in values:
                        match = next((existing for existing in item["values"]
                                      if existing.casefold() == value.casefold()), None)
                        if match is None:
                            raise LdapError(
                                NO_SUCH_ATTRIBUTE,
                                f"attribute {name} has no value {value!r}")
                        item["values"].remove(match)
                    if not item["values"]:
                        attrs.pop(attr_key, None)
            elif operation == 2:  # replace
                if not values:
                    attrs.pop(attr_key, None)
                else:
                    stored_name = attrs.get(attr_key, {}).get("name", name)
                    attrs[attr_key] = {"name": stored_name, "values": []}
                    _dedupe_add(attrs, stored_name, values)
            else:
                raise LdapError(PROTOCOL_ERROR, f"invalid modify operation {operation}")

        object_class = attrs.get("objectclass")
        if not object_class or not object_class["values"]:
            raise LdapError(OBJECT_CLASS_VIOLATION,
                            "objectClass attribute cannot be removed")
        self.mw.engine.update_attrs(key, attrs)
        return protocol.encode_result(SUCCESS)

    # ------------------------------------------------------------ ModifyDN

    def _modify_dn(self, content: bytes) -> bytes:
        reader = Reader(content)
        dn = reader.read_text()
        new_rdn_text = reader.read_text()
        delete_old = reader.read_bool()
        new_superior: str | None = None
        if not reader.eof():
            tag, raw = reader.read()
            if tag != 0x80:
                raise LdapError(PROTOCOL_ERROR,
                                f"ModifyDNRequest 未知的可选 tag 0x{tag:02x}")
            new_superior = raw.decode("utf-8", "replace")
            if not reader.eof():
                raise LdapError(PROTOCOL_ERROR, "ModifyDNRequest 有多余字段")
        try:
            old_rdns = parse_dn(dn)
            new_rdn = parse_rdn(new_rdn_text)
        except DNError as exc:
            raise LdapError(INVALID_DN_SYNTAX, f"invalid DN: {exc}") from exc
        self._require_write()
        if not old_rdns:
            raise LdapError(NAMING_VIOLATION, "cannot rename the root DSE")
        old_key = canonical_from_rdns(old_rdns)
        entry = self.mw.engine.get(old_key)
        if entry is None:
            raise LdapError(NO_SUCH_OBJECT, "entry does not exist")
        old_display_rdns = parse_dn(entry["dn"])

        if new_superior is None:
            parent_key = entry["parent"]
            parent_rdns: list = []
            if parent_key:
                parent_entry = self.mw.engine.get(parent_key)
                if parent_entry is None:
                    raise LdapError(NO_SUCH_OBJECT,
                                    "parent entry no longer exists")
                parent_rdns = parse_dn(parent_entry["dn"])
        else:
            try:
                superior_rdns = parse_dn(new_superior)
            except DNError as exc:
                raise LdapError(INVALID_DN_SYNTAX,
                                f"invalid newSuperior DN: {exc}") from exc
            parent_key = canonical_from_rdns(superior_rdns)
            if parent_key == "":
                parent_rdns = []
            else:
                parent_entry = self.mw.engine.get(parent_key)
                if parent_entry is None:
                    raise LdapError(NO_SUCH_OBJECT,
                                    "newSuperior entry does not exist")
                parent_rdns = parse_dn(parent_entry["dn"])

        if old_key and (parent_key == old_key
                        or parent_key.endswith("," + old_key)):
            raise LdapError(OPERATIONS_ERROR,
                            "cannot move an entry into its own subtree")

        new_full_rdns = [new_rdn] + parent_rdns
        new_dn = format_dn(new_full_rdns)
        new_key = canonical_from_rdns(new_full_rdns)
        existing = self.mw.engine.get(new_key)
        if existing is not None and new_key != old_key:
            raise LdapError(ENTRY_ALREADY_EXISTS, "target entry already exists")

        attrs = _copy_attrs(entry["attrs"])
        if delete_old:
            for attr_name, value in old_display_rdns[0]:
                attr_key = attr_name.lower()
                item = attrs.get(attr_key)
                if item is None:
                    continue
                remaining = [item_value for item_value in item["values"]
                             if item_value.casefold() != value.casefold()]
                if remaining:
                    item["values"] = remaining
                else:
                    attrs.pop(attr_key, None)
        for attr_name, value in new_rdn:
            _dedupe_add(attrs, attr_name, [value])
        object_class = attrs.get("objectclass")
        if not object_class or not object_class["values"]:
            raise LdapError(OBJECT_CLASS_VIOLATION,
                            "objectClass attribute cannot be removed by ModifyDN")

        # 后代条目的 DN 前缀变更：相对 RDN 保留，后缀换成新的条目 RDN 列表
        depth = len(old_display_rdns)
        replacements = []
        for descendant in self.mw.engine.search_scope(old_key, 2):
            if descendant["dn_lower"] == old_key:
                continue
            desc_rdns = parse_dn(descendant["dn"])
            relative = desc_rdns[:len(desc_rdns) - depth]
            new_desc_rdns = relative + new_full_rdns
            new_desc_dn = format_dn(new_desc_rdns)
            new_desc_key = canonical_from_rdns(new_desc_rdns)
            new_desc_parent = canonical_from_rdns(new_desc_rdns[1:])
            replacements.append((descendant["dn_lower"], new_desc_dn,
                                 new_desc_key, new_desc_parent,
                                 descendant["attrs"]))

        try:
            self.mw.engine.rename(old_key, new_dn, new_key, parent_key,
                                  attrs, replacements)
        except KeyError:
            raise LdapError(ENTRY_ALREADY_EXISTS,
                            "target entry already exists") from None
        except sqlite3.IntegrityError:
            raise LdapError(ENTRY_ALREADY_EXISTS,
                            "target entry already exists") from None
        return protocol.encode_result(SUCCESS)

    # ------------------------------------------------------------ Compare

    def _compare(self, content: bytes) -> bytes:
        reader = Reader(content)
        dn = reader.read_text()
        ava_tag, ava_content = reader.read()
        if not reader.eof():
            raise LdapError(PROTOCOL_ERROR, "CompareRequest 有多余字段")
        if ava_tag != ber.TAG_SEQUENCE:
            raise LdapError(PROTOCOL_ERROR, "CompareRequest.ava 必须是 SEQUENCE")
        try:
            rdns = parse_dn(dn)
        except DNError as exc:
            raise LdapError(INVALID_DN_SYNTAX, f"invalid DN: {exc}") from exc
        if not rdns:
            raise LdapError(INVALID_DN_SYNTAX, "cannot compare the root DSE")
        key = canonical_from_rdns(rdns)
        entry = self.mw.engine.get(key)
        if entry is None:
            raise LdapError(NO_SUCH_OBJECT, "entry does not exist")
        ava_reader = Reader(ava_content)
        attr_name = ava_reader.read_text().strip()
        value = ava_reader.read_text()
        if not attr_name:
            raise LdapError(PROTOCOL_ERROR, "CompareRequest 的属性名为空")
        if not ava_reader.eof():
            raise LdapError(PROTOCOL_ERROR, "CompareRequest.ava 有多余字段")
        item = entry["attrs"].get(attr_name.lower())
        matched = bool(item) and any(
            existing.casefold() == value.casefold() for existing in item["values"])
        return protocol.encode_result(COMPARE_TRUE if matched else COMPARE_FALSE)

    # ------------------------------------------------------------ Extended

    def _extended(self, content: bytes) -> None:
        # 只校验结构；所有扩展操作（StartTLS / WhoAmI / 其它）统一回 53
        reader = Reader(content)
        tag, _oid = reader.read()
        if tag != 0x80:
            raise LdapError(PROTOCOL_ERROR,
                            f"ExtendedRequest 缺少 requestName [0]，收到 0x{tag:02x}")
        if not reader.eof():
            tag, _value = reader.read()
            if tag != 0x81:
                raise LdapError(PROTOCOL_ERROR,
                                f"ExtendedRequest 未知的可选 tag 0x{tag:02x}")
        if not reader.eof():
            raise LdapError(PROTOCOL_ERROR, "ExtendedRequest 有多余字段")


# ---------------------------------------------------------------- 中间件


class LdapMiddleware(Middleware):
    """一个 LDAP v3 端口：SQLite 条目表 + 运行期连接表。"""

    name = "ldap"
    default_port = 389

    def __init__(self, config: dict) -> None:
        super().__init__(config)
        data_dir = config.get("data_dir") or "data"
        self.path = os.path.abspath(os.path.join(data_dir, "ldap.db"))
        self.bind = config.get("bind") or "127.0.0.1"
        self.port = int(config.get("port") or self.default_port)
        raw_admin = config.get("admin_dn")
        self.admin_dn = (str(raw_admin).strip() if raw_admin not in (None, "")
                         else DEFAULT_ADMIN_DN)
        try:
            self.admin_key = canonical_dn(self.admin_dn)
        except DNError as exc:
            raise ValueError(f"ldap 的 admin_dn 不是合法 DN：{self.admin_dn!r}（{exc}）") from exc
        raw_password = config.get("admin_password")
        if isinstance(raw_password, bytes):
            self.admin_password: bytes | None = raw_password or None
        elif raw_password is None or str(raw_password) == "":
            self.admin_password = None
        else:
            self.admin_password = str(raw_password).encode("utf-8")
        self.naming_contexts = (str(config.get("naming_contexts") or "").strip()
                                or DEFAULT_NAMING_CONTEXTS)
        self.engine = LdapEngine(self.path)
        self._lock = threading.RLock()
        self._handlers: set[LdapHandler] = set()
        self.accepted = 0
        self.closed = False
        _register_live(self)

    # ------------------------------------------------------------ 生命周期

    def create_handler(self, sock: socket.socket, addr) -> LdapHandler:
        self.accepted += 1
        handler = LdapHandler(sock, addr, self)
        with self._lock:
            self._handlers.add(handler)
        return handler

    def _discard(self, handler: LdapHandler) -> None:
        with self._lock:
            self._handlers.discard(handler)

    def online_count(self) -> int:
        with self._lock:
            return len(self._handlers)

    def close(self) -> None:
        if self.closed:
            return
        self.closed = True
        with self._lock:
            handlers = list(self._handlers)
            self._handlers.clear()
        for handler in handlers:
            try:
                handler.close()
            except Exception:  # noqa: BLE001
                pass
        try:
            self.engine.close()
        except Exception:  # noqa: BLE001
            pass
        _unregister_live(self)

    def stats(self) -> dict:
        result = self.engine.stats()
        result["connections"] = self.online_count()
        result["accepted"] = self.accepted
        result["requests"] = self.requests
        result["port"] = self.port
        return result
