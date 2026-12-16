"""测试用：进程内起一个真实的 Memcached 文本协议服务 + 手写报文客户端。

不依赖 pymemcache：所有报文按 Memcached 文本协议的线上格式手工拼，
这样命令分词、数据块边界、noreply 与错误文案都在测试里显式可见。
"""
from __future__ import annotations

import os
import shutil
import socket
import sys
import tempfile

ROOT = os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
if ROOT not in sys.path:
    sys.path.insert(0, ROOT)

from server.daemon import Server  # noqa: E402
from server.memcached import MemcachedMiddleware  # noqa: E402


class RawMemcached:
    """最小的 Memcached 文本协议客户端：直接收发原始字节。"""

    def __init__(self, host: str, port: int, timeout: float = 5.0) -> None:
        self.sock = socket.create_connection((host, port), timeout=timeout)
        self.sock.settimeout(timeout)
        self.buf = bytearray()

    # ------------------------------------------------------------ 原始收发

    def send(self, data: bytes) -> None:
        self.sock.sendall(data)

    def send_line(self, line: str | bytes) -> None:
        raw = line.encode("utf-8") if isinstance(line, str) else line
        self.send(raw + b"\r\n")

    def _fill(self) -> None:
        chunk = self.sock.recv(65536)
        if not chunk:
            raise EOFError("连接已被对端关闭")
        self.buf.extend(chunk)

    def read_exact(self, size: int) -> bytes:
        while len(self.buf) < size:
            self._fill()
        data = bytes(self.buf[:size])
        del self.buf[:size]
        return data

    def read_line(self) -> bytes:
        while b"\r\n" not in self.buf:
            self._fill()
        index = self.buf.index(b"\r\n")
        line = bytes(self.buf[:index])
        del self.buf[:index + 2]
        return line

    def read_until_close(self, timeout: float = 5.0) -> bytes:
        """读到对端关闭连接，返回剩余字节（断言服务端确实断开了）。"""
        self.sock.settimeout(timeout)
        data = bytes(self.buf)
        self.buf.clear()
        try:
            while True:
                chunk = self.sock.recv(65536)
                if not chunk:
                    return data
                data += chunk
        except socket.timeout as exc:  # pragma: no cover - 失败时给出明确信息
            raise AssertionError(f"连接没有在 {timeout}s 内关闭，已收到 {data!r}") from exc

    def read_available(self, timeout: float = 0.25) -> bytes:
        """在 timeout 内能读到的字节（用于断言 noreply 没有回复）。"""
        self.sock.settimeout(timeout)
        data = bytes(self.buf)
        self.buf.clear()
        try:
            chunk = self.sock.recv(65536)
            if chunk:
                data += chunk
        except socket.timeout:
            pass
        finally:
            self.sock.settimeout(5.0)
        return data

    def closed_by_peer(self, timeout: float = 2.0) -> bool:
        """对端已关闭（recv 返回 EOF）返回 True。"""
        self.sock.settimeout(timeout)
        try:
            chunk = self.sock.recv(4096)
            return chunk == b""
        except (ConnectionError, OSError):
            return True
        except socket.timeout:
            return False
        finally:
            self.sock.settimeout(5.0)

    # ------------------------------------------------------------ 命令封装

    def command(self, line: str | bytes, *args) -> bytes | None:
        if args:
            text = line if isinstance(line, bytes) else line.encode("utf-8")
            parts = [text] + [a if isinstance(a, bytes) else str(a).encode("utf-8")
                              for a in args]
            self.send_line(b" ".join(parts))
        else:
            self.send_line(line)
        raw = line if isinstance(line, bytes) else line.encode("utf-8")
        if raw.rstrip().endswith(b" noreply") or raw.rstrip() == b"noreply":
            return None
        return self.read_line()

    def store(self, cmd: str, key, value: bytes = b"", *, flags=0, exptime=0,
              cas: int | None = None, noreply: bool = False) -> bytes | None:
        """发一条存储命令（含数据块），默认返回响应行。"""
        key_bytes = key if isinstance(key, bytes) else str(key).encode("utf-8")
        parts = [cmd.encode("ascii"), key_bytes, str(flags).encode(),
                 str(exptime).encode(), str(len(value)).encode()]
        if cas is not None:
            parts.append(str(cas).encode())
        if noreply:
            parts.append(b"noreply")
        self.send_line(b" ".join(parts))
        self.send(value + b"\r\n")
        if noreply:
            return None
        return self.read_line()

    def get_raw(self, *keys, cas: bool = False):
        """执行 get/gets，返回 [(key, flags, value, cas_or_None), ...]。"""
        key_bytes = [k if isinstance(k, bytes) else str(k).encode("utf-8")
                     for k in keys]
        prefix = b"gets" if cas else b"get"
        self.send_line(b" ".join([prefix, *key_bytes]))
        items = []
        while True:
            line = self.read_line()
            if line == b"END":
                return items
            if not line.startswith(b"VALUE "):
                raise AssertionError(f"期望 VALUE 或 END，收到 {line!r}")
            parts = line.split(b" ")
            key = parts[1]
            flags = int(parts[2])
            size = int(parts[3])
            unique = int(parts[4]) if cas else None
            data = self.read_exact(size)
            trailer = self.read_exact(2)
            if trailer != b"\r\n":
                raise AssertionError(f"VALUE 数据后不是 CRLF：{trailer!r}")
            items.append((key, flags, data, unique))

    def get_values(self, *keys, cas: bool = False) -> dict[bytes, tuple[int, bytes]]:
        return {key: (flags, data)
                for key, flags, data, _ in self.get_raw(*keys, cas=cas)}

    def stats(self) -> dict[str, str]:
        line = self.command("stats")
        if not line.startswith(b"STAT "):
            raise AssertionError(f"stats 首行不是 STAT：{line!r}")
        result: dict[str, str] = {}
        # 第一行已经读了，继续读到 END
        while True:
            parts = line.split(b" ", 2)
            if len(parts) >= 3:
                result[parts[1].decode()] = parts[2].decode()
            line = self.read_line()
            if line == b"END":
                return result

    def close(self) -> None:
        try:
            self.sock.close()
        except OSError:
            pass

    def __enter__(self) -> "RawMemcached":
        return self

    def __exit__(self, *exc) -> None:
        self.close()


class MemcachedTestServer:
    """临时目录 + 随机端口，退出时自动清理。"""

    def __init__(self, **config) -> None:
        self.tmp = tempfile.mkdtemp(prefix="sqliteany_memcached_")
        self.config = {"data_dir": self.tmp, "port": 0}
        self.config.update(config)
        self.middleware = None
        self.server = None
        self._start()

    def _start(self) -> None:
        self.middleware = MemcachedMiddleware(dict(self.config))
        self.server = Server(self.middleware, bind="127.0.0.1", port=0)
        self.port = self.server.start()
        self.middleware.port = self.port

    def client(self, timeout: float = 5.0) -> RawMemcached:
        return RawMemcached("127.0.0.1", self.port, timeout=timeout)

    def restart(self) -> None:
        """停掉服务再在同一个数据目录上重建（验证 SQLite 落盘）。"""
        self.server.shutdown()
        self.server = None
        self.middleware = None
        self._start()

    def stop(self) -> None:
        if self.server is not None:
            self.server.shutdown()
            self.server = None
        self.middleware = None
        shutil.rmtree(self.tmp, ignore_errors=True)

    def __enter__(self) -> "MemcachedTestServer":
        return self

    def __exit__(self, *exc) -> None:
        self.stop()
