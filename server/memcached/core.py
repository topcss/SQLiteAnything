"""Memcached 中间件：文本协议连接层、命令分发与进程内统计。

与 MQTT/Mongo 一样，Memcached 不是 RESP 协议，``MemcachedHandler`` 自己实现
``serve_loop``：

1. 按行读命令（接受 ``\\r\\n`` 与裸 ``\\n``；超长行 / 二进制魔数直接断开）；
2. 存储命令读完 ``<bytes>`` 数据块和结尾 ``\\r\\n``，超限时吞掉数据块；
3. 每个连接一条线程，SQLite 数据通过 :class:`MemcachedEngine` 读写；
4. ``quit`` 直接关闭，不发回复；``noreply`` 命令不发任何回复。
"""
from __future__ import annotations

import os
import socket
import struct
import threading
import time
import traceback
from typing import Any

from ..daemon import Handler, Middleware
from ..log import log
from .engine import (
    DEFAULT_MAX_VALUE_BYTES, EXISTS, NOT_FOUND, NOT_STORED, STORED, TOO_LARGE,
    MemcachedEngine, now_ms,
)
from .protocol import (
    CLIENT_BAD_CHUNK, CLIENT_BAD_DELTA, CLIENT_BAD_EXPTIME, CLIENT_BAD_LINE,
    CLIENT_DELETE_USAGE, CLIENT_NON_NUMERIC, CRLF, ERROR, MAX_FLAGS, MAX_UINT64,
    SERVER_TOO_LARGE, BinaryProtocol, LineReader, LineTooLong, expiry_at_ms,
    parse_int32, parse_uint, tokenize, valid_key,
)

SERVER_VERSION = "1.6.0-sqlite"

#: 存储命令集合
_STORAGE_COMMANDS = {b"set", b"add", b"replace", b"append", b"prepend", b"cas"}

#: 中间件内存里维护的计数（stats 输出的真实键名）
_STAT_FIELDS = (
    "cmd_get", "cmd_set", "cmd_flush", "cmd_touch",
    "get_hits", "get_misses", "get_expired", "get_flushed",
    "delete_misses", "delete_hits", "incr_misses", "incr_hits",
    "decr_misses", "decr_hits", "cas_misses", "cas_hits", "cas_badval",
    "touch_hits", "touch_misses", "store_too_large", "total_items",
    "bytes_read", "bytes_written",
)


class MemcachedHandler(Handler):
    """一条 Memcached 文本协议连接。"""

    def __init__(self, middleware: "MemcachedMiddleware", sock: socket.socket,
                 addr) -> None:
        super().__init__(sock, addr)
        self.mw = middleware

    # ------------------------------------------------------------ 发送

    def send(self, data: bytes) -> None:
        """发原始字节（Memcached 文本协议不是 RESP，直接写 socket）。"""
        if not data or self.closed:
            return
        with self._lock:
            if self.closed:
                return
            try:
                self.sock.sendall(data)
            except OSError:
                self.closed = True
                return
        self.mw.bump("bytes_written", len(data))

    push = send

    def close(self) -> None:
        self.mw.forget(self)
        super().close()

    # ------------------------------------------------------------ 连接循环

    def serve_loop(self) -> None:
        reader = LineReader(self.sock, on_read=lambda size: self.mw.bump("bytes_read", size))
        try:
            while not self.closed:
                try:
                    line = reader.read_line()
                except (EOFError, ConnectionError, OSError):
                    break
                except (LineTooLong, BinaryProtocol) as exc:
                    if self.mw.verbose:
                        log("INFO", f"[memcached] {self.addr} 断开：{type(exc).__name__}")
                    break
                self.mw.requests += 1
                try:
                    keep_going = self.handle_line(line, reader)
                except (EOFError, ConnectionError, OSError):
                    break
                except Exception:
                    log("ERROR", f"[memcached] 命令异常: {traceback.format_exc()}")
                    self.send(b"SERVER_ERROR internal error\r\n")
                    continue
                if not keep_going:
                    break
        finally:
            self.close()

    # ------------------------------------------------------------ 命令分发

    def handle_line(self, line: bytes, reader: LineReader) -> bool:
        tokens = tokenize(line)
        if not tokens:
            self.send(b"ERROR\r\n")
            return True
        cmd = tokens[0]
        if self.mw.verbose:
            preview = cmd.decode("latin-1")
            if len(tokens) > 1:
                preview += " " + tokens[1][:40].decode("latin-1")
            log("INFO", f"[memcached] {preview}")
        if cmd in _STORAGE_COMMANDS:
            return self._handle_storage(tokens, cmd, reader)
        if cmd in (b"get", b"gets"):
            return self._handle_get(tokens, with_cas=(cmd == b"gets"))
        if cmd == b"delete":
            return self._handle_delete(tokens)
        if cmd in (b"incr", b"decr"):
            return self._handle_arithmetic(tokens, cmd)
        if cmd == b"touch":
            return self._handle_touch(tokens)
        if cmd == b"flush_all":
            return self._handle_flush_all(tokens)
        if cmd == b"version":
            if len(tokens) != 1:
                self.send(b"ERROR\r\n")
            else:
                self.send(f"VERSION {SERVER_VERSION}\r\n".encode("ascii"))
            return True
        if cmd == b"stats":
            return self._handle_stats(tokens)
        if cmd == b"quit":
            if len(tokens) != 1:
                self.send(b"ERROR\r\n")
                return True
            return False
        self.send(b"ERROR\r\n")
        return True

    # ------------------------------------------------------------ 小工具

    def _reply(self, text: str, noreply: bool = False) -> None:
        if not noreply:
            self.send(text.encode("utf-8") + b"\r\n")

    def _split_noreply(self, tokens: list[bytes]) -> tuple[list[bytes], bool]:
        if len(tokens) > 1 and tokens[-1] == b"noreply":
            return tokens[1:-1], True
        return tokens[1:], False

    # ------------------------------------------------------------ 存储命令

    def _handle_storage(self, tokens: list[bytes], cmd: bytes,
                        reader: LineReader) -> bool:
        args, noreply = self._split_noreply(tokens)
        expected = 5 if cmd == b"cas" else 4
        if len(args) != expected:
            self._reply(CLIENT_BAD_LINE, noreply)
            return True
        key = args[0]
        flags = parse_uint(args[1], MAX_FLAGS)
        exptime = parse_int32(args[2])
        vlen = parse_int32(args[3])
        cas_expected = None
        if cmd == b"cas":
            cas_expected = parse_uint(args[4], MAX_UINT64)
        if (not valid_key(key) or flags is None or exptime is None
                or vlen is None or vlen < 0
                or (cmd == b"cas" and cas_expected is None)):
            self._reply(CLIENT_BAD_LINE, noreply)
            return True
        self.mw.bump("cmd_set")
        if vlen > self.mw.max_value_bytes:
            # 超限对象：把数据块吞掉保持连接同步，再回 SERVER_ERROR
            reader.read_exact(vlen + 2)
            self.mw.bump("store_too_large")
            self._reply(SERVER_TOO_LARGE, noreply)
            return True
        data = reader.read_exact(vlen)
        trailer = reader.read_exact(2)
        if trailer != CRLF:
            self._reply(CLIENT_BAD_CHUNK, noreply)
            return True
        expire_at = expiry_at_ms(exptime, now_ms())
        result = self.mw.engine.store(
            cmd.decode("ascii"), key, data, flags, expire_at, cas_expected)
        if result == STORED:
            self.mw.bump("total_items")
            if cmd == b"cas":
                self.mw.bump("cas_hits")
        elif result == EXISTS and cmd == b"cas":
            self.mw.bump("cas_badval")
        elif result == NOT_FOUND and cmd == b"cas":
            self.mw.bump("cas_misses")
        elif result == TOO_LARGE:
            self.mw.bump("store_too_large")
        texts = {
            STORED: "STORED",
            NOT_STORED: "NOT_STORED",
            EXISTS: "EXISTS",
            NOT_FOUND: "NOT_FOUND",
            TOO_LARGE: SERVER_TOO_LARGE,
        }
        self._reply(texts[result], noreply)
        return True

    # ------------------------------------------------------------ 读取命令

    def _handle_get(self, tokens: list[bytes], with_cas: bool) -> bool:
        if len(tokens) < 2:
            self.send(b"ERROR\r\n")
            return True
        keys = tokens[1:]
        for key in keys:
            if not valid_key(key):
                self._reply(CLIENT_BAD_LINE)
                return True
        self.mw.bump("cmd_get")
        for key in keys:
            status, item = self.mw.engine.lookup(key)
            if status == "hit":
                self.mw.bump("get_hits")
                head = (b"VALUE " + key + b" "
                        + str(item["flags"]).encode("ascii") + b" "
                        + str(len(item["value"])).encode("ascii"))
                if with_cas:
                    head += b" " + str(item["cas"]).encode("ascii")
                self.send(head + CRLF + item["value"] + CRLF)
            else:
                self.mw.bump("get_misses")
                if status == "expired":
                    self.mw.bump("get_expired")
        self.send(b"END\r\n")
        return True

    # ------------------------------------------------------------ 删除 / 计数 / touch

    def _handle_delete(self, tokens: list[bytes]) -> bool:
        if len(tokens) < 2:
            self.send(b"ERROR\r\n")
            return True
        args, noreply = self._split_noreply(tokens)
        # 1.6 已移除延迟删除，仅为兼容旧客户端接受 `delete key 0`；其它时间参数报用法错误
        if len(args) == 2 and args[1] == b"0":
            args = args[:1]
        if len(args) != 1:
            self._reply(CLIENT_DELETE_USAGE, noreply)
            return True
        key = args[0]
        if not valid_key(key):
            self._reply(CLIENT_BAD_LINE, noreply)
            return True
        if self.mw.engine.delete(key):
            self.mw.bump("delete_hits")
            self._reply("DELETED", noreply)
        else:
            self.mw.bump("delete_misses")
            self._reply("NOT_FOUND", noreply)
        return True

    def _handle_arithmetic(self, tokens: list[bytes], cmd: bytes) -> bool:
        args, noreply = self._split_noreply(tokens)
        if len(args) != 2:
            self._reply(ERROR, noreply)
            return True
        key, raw_delta = args
        if not valid_key(key):
            self._reply(CLIENT_BAD_LINE, noreply)
            return True
        delta = parse_uint(raw_delta, MAX_UINT64)
        if delta is None:
            self._reply(CLIENT_BAD_DELTA, noreply)
            return True
        increment = cmd == b"incr"
        status, value = self.mw.engine.incr_decr(key, delta, increment)
        prefix = "incr" if increment else "decr"
        if status == "OK":
            self.mw.bump(prefix + "_hits")
            if noreply:
                return True
            self.send(value + CRLF)
        elif status == "NOT_FOUND":
            self.mw.bump(prefix + "_misses")
            self._reply("NOT_FOUND", noreply)
        else:
            self._reply(CLIENT_NON_NUMERIC, noreply)
        return True

    def _handle_touch(self, tokens: list[bytes]) -> bool:
        args, noreply = self._split_noreply(tokens)
        if len(args) != 2:
            self._reply(ERROR, noreply)
            return True
        key, raw_exptime = args
        if not valid_key(key):
            self._reply(CLIENT_BAD_LINE, noreply)
            return True
        exptime = parse_int32(raw_exptime)
        if exptime is None:
            self._reply(CLIENT_BAD_EXPTIME, noreply)
            return True
        self.mw.bump("cmd_touch")
        expire_at = expiry_at_ms(exptime, now_ms())
        if self.mw.engine.touch(key, expire_at):
            self.mw.bump("touch_hits")
            self._reply("TOUCHED", noreply)
        else:
            self.mw.bump("touch_misses")
            self._reply("NOT_FOUND", noreply)
        return True

    # ------------------------------------------------------------ 全局命令

    def _handle_flush_all(self, tokens: list[bytes]) -> bool:
        args, noreply = self._split_noreply(tokens)
        if len(args) > 1:
            self._reply(ERROR, noreply)
            return True
        delay = 0
        if args:
            parsed = parse_int32(args[0])
            if parsed is None or parsed < 0:
                self._reply(CLIENT_BAD_EXPTIME, noreply)
                return True
            delay = parsed
        self.mw.engine.flush_all(delay)
        self.mw.bump("cmd_flush")
        self._reply("OK", noreply)
        return True

    def _handle_stats(self, tokens: list[bytes]) -> bool:
        if len(tokens) == 1:
            lines = []
            for key, value in self.mw.stats_snapshot().items():
                lines.append(f"STAT {key} {value}\r\n")
            lines.append("END\r\n")
            self.send("".join(lines).encode("utf-8"))
            return True
        if len(tokens) == 2 and tokens[1] == b"reset":
            self.mw.reset_stats()
            self.send(b"RESET\r\n")
            return True
        # stats items / slabs / sizes 等细节不在支持范围：明确报错，不假装支持
        self.send(b"ERROR\r\n")
        return True


class MemcachedMiddleware(Middleware):
    """一个 TCP 端口上的 Memcached 文本协议服务，数据落在单个 SQLite 文件。"""

    name = "memcached"
    default_port = 11211

    def __init__(self, config: dict) -> None:
        super().__init__(config)
        data_dir = config.get("data_dir") or os.path.join(
            os.path.dirname(os.path.dirname(os.path.dirname(
                os.path.abspath(__file__)))), "data")
        self.path = config.get("path") or os.path.join(data_dir, "memcached.db")
        parent = os.path.dirname(self.path)
        if parent:
            os.makedirs(parent, exist_ok=True)
        max_value = config.get("max_value_bytes", DEFAULT_MAX_VALUE_BYTES)
        self.max_value_bytes = int(max_value if max_value else DEFAULT_MAX_VALUE_BYTES)
        if self.max_value_bytes <= 0:
            raise ValueError("memcached max_value_bytes 必须是正整数")
        self.bind = config.get("bind") or "127.0.0.1"
        self.port = int(config.get("port") or 0)
        self.started = time.time()
        self.engine = MemcachedEngine(self.path,
                                      max_value_bytes=self.max_value_bytes)
        self.accepted = 0
        self._clients: set[MemcachedHandler] = set()
        self._lock = threading.RLock()
        self._stats_lock = threading.Lock()
        self._stats: dict[str, int] = {name: 0 for name in _STAT_FIELDS}
        self._closed = False

    # ------------------------------------------------------------ 生命周期

    def create_handler(self, sock: socket.socket, addr) -> MemcachedHandler:
        handler = MemcachedHandler(self, sock, addr)
        with self._lock:
            self._clients.add(handler)
            self.accepted += 1
        return handler

    def forget(self, handler: MemcachedHandler) -> None:
        with self._lock:
            self._clients.discard(handler)

    def client_count(self) -> int:
        with self._lock:
            return len(self._clients)

    def close(self) -> None:
        if self._closed:
            return
        self._closed = True
        with self._lock:
            handlers = list(self._clients)
            self._clients.clear()
        for handler in handlers:
            try:
                handler.close()
            except Exception:  # noqa: BLE001
                pass
        self.engine.close()

    # ------------------------------------------------------------ 统计

    def bump(self, name: str, amount: int = 1) -> None:
        with self._stats_lock:
            self._stats[name] = self._stats.get(name, 0) + int(amount)

    def reset_stats(self) -> None:
        with self._stats_lock:
            for name in _STAT_FIELDS:
                self._stats[name] = 0

    def stats_snapshot(self) -> dict[str, Any]:
        with self._stats_lock:
            counters = dict(self._stats)
        state = self.engine.stats_state()
        now = time.time()
        return {
            "pid": os.getpid(),
            "uptime": max(0, int(now - self.started)),
            "time": int(now),
            "version": SERVER_VERSION,
            "pointer_size": struct.calcsize("P") * 8,
            "rusage_user": f"{time.process_time():.6f}",
            "rusage_system": "0.000000",
            "max_connections": 1024,
            "curr_connections": self.client_count(),
            "total_connections": self.accepted,
            "rejected_connections": 0,
            "connection_structures": self.accepted,
            "cmd_get": counters["cmd_get"],
            "cmd_set": counters["cmd_set"],
            "cmd_flush": counters["cmd_flush"],
            "cmd_touch": counters["cmd_touch"],
            "get_hits": counters["get_hits"],
            "get_misses": counters["get_misses"],
            "get_expired": counters["get_expired"],
            "get_flushed": counters["get_flushed"],
            "delete_misses": counters["delete_misses"],
            "delete_hits": counters["delete_hits"],
            "incr_misses": counters["incr_misses"],
            "incr_hits": counters["incr_hits"],
            "decr_misses": counters["decr_misses"],
            "decr_hits": counters["decr_hits"],
            "cas_misses": counters["cas_misses"],
            "cas_hits": counters["cas_hits"],
            "cas_badval": counters["cas_badval"],
            "touch_hits": counters["touch_hits"],
            "touch_misses": counters["touch_misses"],
            "store_too_large": counters["store_too_large"],
            "bytes_read": counters["bytes_read"],
            "bytes_written": counters["bytes_written"],
            "curr_items": state["curr_items"],
            "total_items": counters["total_items"],
            "bytes": state["bytes"],
            "limit_maxbytes": 0,
            "threads": threading.active_count(),
            "accepting_conns": 0 if self._closed else 1,
            "auth_cmds": 0,
            "auth_errors": 0,
        }
