"""Memcached 真实环境 vs 模拟层对比用例（文本协议 1.6 稳定语义）。

只断言协议/客户端可观察行为；同一份用例必须 ``SQLITEANY_E2E_TARGET=real|sim``
两个目标都通过。二进制协议、UDP、SASL、``stats items/slabs`` 细节属于文档
第 5 节明确不做的能力，不在对比范围内。
"""
from __future__ import annotations

import socket
import time
import unittest

from tests.realenv.harness import ParityCase


class RawMemcached:
    """最小的 Memcached 文本协议客户端（自包含，不依赖被测实现）。"""

    def __init__(self, host: str, port: int, timeout: float = 10.0) -> None:
        self.sock = socket.create_connection((host, port), timeout=timeout)
        self.sock.settimeout(timeout)
        self.buf = bytearray()

    def send_line(self, line: str | bytes) -> None:
        raw = line.encode("utf-8") if isinstance(line, str) else line
        self.sock.sendall(raw + b"\r\n")

    def send(self, data: bytes) -> None:
        self.sock.sendall(data)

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

    def command(self, line: str | bytes) -> bytes | None:
        self.send_line(line)
        raw = line if isinstance(line, bytes) else line.encode("utf-8")
        if raw.rstrip().endswith(b" noreply"):
            return None
        return self.read_line()

    def store(self, cmd: str, key, value: bytes = b"", *, flags=0, exptime=0,
              cas: int | None = None, noreply: bool = False) -> bytes | None:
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
        key_bytes = [k if isinstance(k, bytes) else str(k).encode("utf-8")
                     for k in keys]
        prefix = b"gets" if cas else b"get"
        self.send_line(b" ".join([prefix, *key_bytes]))
        items = []
        while True:
            line = self.read_line()
            if line == b"END":
                return items
            parts = line.split(b" ")
            if not line.startswith(b"VALUE ") or len(parts) < 4:
                raise AssertionError(f"期望 VALUE 或 END，收到 {line!r}")
            key, flags, size = parts[1], int(parts[2]), int(parts[3])
            unique = int(parts[4]) if cas else None
            data = self.read_exact(size)
            trailer = self.read_exact(2)
            if trailer != b"\r\n":
                raise AssertionError(f"VALUE 数据后不是 CRLF：{trailer!r}")
            items.append((key, flags, data, unique))

    def stats(self) -> dict[str, str]:
        line = self.command("stats")
        result: dict[str, str] = {}
        if line.startswith(b"STAT "):
            while True:
                parts = line.split(b" ", 2)
                if len(parts) >= 3:
                    result[parts[1].decode()] = parts[2].decode()
                line = self.read_line()
                if line == b"END":
                    return result
        raise AssertionError(f"stats 首行不是 STAT：{line!r}")

    def closed_by_peer(self, timeout: float = 3.0) -> bool:
        self.sock.settimeout(timeout)
        try:
            return self.sock.recv(4096) == b""
        except (ConnectionError, OSError):
            return True
        except socket.timeout:
            return False
        finally:
            self.sock.settimeout(10.0)

    def close(self) -> None:
        try:
            self.sock.close()
        except OSError:
            pass

    def __enter__(self) -> "RawMemcached":
        return self

    def __exit__(self, *exc) -> None:
        self.close()


class MemcachedParity(ParityCase):
    KINDS = ["memcached"]

    def client(self, timeout: float = 10.0) -> RawMemcached:
        return RawMemcached(self.host(), self.port(), timeout=timeout)

    def key(self, name: str) -> str:
        return f"{self.prefix}:{name}"

    # -------------------------------------------------------- 基础读写

    def test_d01_set_get_flags(self):
        key = self.key("basic")
        with self.client() as c:
            self.assertEqual(c.store("set", key, b"hello", flags=4294967295), b"STORED")
            self.assertEqual(c.get_raw(key),
                             [(key.encode(), 4294967295, b"hello", None)])
            # 二进制值（含 NUL 与 CRLF）
            payload = b"\x00a\r\nb\xff"
            self.assertEqual(c.store("set", self.key("bin"), payload), b"STORED")
            self.assertEqual(c.get_raw(self.key("bin"))[0][2], payload)
            self.assertEqual(c.command(f"delete {key}"), b"DELETED")

    def test_d02_add_replace_semantics(self):
        key = self.key("add")
        with self.client() as c:
            self.assertEqual(c.store("add", key, b"one"), b"STORED")
            self.assertEqual(c.store("add", key, b"two"), b"NOT_STORED")
            self.assertEqual(c.get_raw(key)[0][2], b"one")
            self.assertEqual(c.store("replace", self.key("absent"), b"x"), b"NOT_STORED")
            self.assertEqual(c.store("replace", key, b"two", flags=5), b"STORED")
            self.assertEqual(c.get_raw(key), [(key.encode(), 5, b"two", None)])
            c.command(f"delete {key}")

    def test_d03_append_prepend_preserve_flags_and_expiry(self):
        key = self.key("cat")
        with self.client() as c:
            self.assertEqual(c.store("append", self.key("none"), b"x"), b"NOT_STORED")
            self.assertEqual(c.store("prepend", self.key("none"), b"x"), b"NOT_STORED")
            self.assertEqual(c.store("set", key, b"mid", flags=9, exptime=100), b"STORED")
            self.assertEqual(c.store("append", key, b"-tail", flags=1, exptime=1), b"STORED")
            self.assertEqual(c.store("prepend", key, b"head-", flags=2, exptime=1), b"STORED")
            items = c.get_raw(key, cas=True)
            self.assertEqual(items[0][1], 9)
            self.assertEqual(items[0][2], b"head-mid-tail")
            c.command(f"delete {key}")

    def test_d04_get_multiple_keys(self):
        a, b, ckey = self.key("a"), self.key("b"), self.key("c")
        with self.client() as c:
            c.store("set", a, b"1", flags=1)
            c.store("set", b, b"22", flags=2)
            items = c.get_raw(ckey, a, b)
            self.assertEqual(items, [
                (a.encode(), 1, b"1", None),
                (b.encode(), 2, b"22", None),
            ])
            c.command(f"delete {a}")
            c.command(f"delete {b}")

    def test_d05_noreply_and_next_command_aligned(self):
        key = self.key("noreply")
        with self.client() as c:
            self.assertIsNone(c.store("set", key, b"silent", noreply=True))
            self.assertIsNone(c.command(f"delete {self.key('missing')} noreply"))
            self.assertEqual(c.get_raw(key)[0][2], b"silent")
            self.assertIsNone(c.command(f"incr {self.key('missing')} 1 noreply"))
            self.assertEqual(c.command(f"delete {key}"), b"DELETED")

    # -------------------------------------------------------- CAS / 计数

    def test_d06_cas_roundtrip_conflict_missing(self):
        key = self.key("cas")
        with self.client() as c:
            self.assertEqual(c.store("cas", self.key("none"), b"x", cas=1), b"NOT_FOUND")
            self.assertEqual(c.store("set", key, b"v1"), b"STORED")
            cas1 = c.get_raw(key, cas=True)[0][3]
            self.assertTrue(cas1)
            self.assertEqual(c.store("cas", key, b"v2", cas=cas1 + 999), b"EXISTS")
            self.assertEqual(c.store("cas", key, b"v2", cas=cas1), b"STORED")
            item = c.get_raw(key, cas=True)[0]
            self.assertEqual(item[2], b"v2")
            self.assertGreater(item[3], cas1)
            c.command(f"delete {key}")

    def test_d07_incr_decr_and_errors(self):
        key = self.key("num")
        with self.client() as c:
            self.assertEqual(c.command(f"incr {self.key('none')} 1"), b"NOT_FOUND")
            self.assertEqual(c.store("set", key, b"10", flags=3), b"STORED")
            self.assertEqual(c.command(f"incr {key} 5"), b"15")
            self.assertEqual(c.command(f"decr {key} 4"), b"11")
            self.assertEqual(c.get_raw(key), [(key.encode(), 3, b"11", None)])
            for bad in ("abc", "-1", "18446744073709551616"):
                self.assertEqual(c.command(f"incr {key} {bad}"),
                                 b"CLIENT_ERROR invalid numeric delta argument")
            self.assertEqual(c.store("set", self.key("word"), b"abc"), b"STORED")
            self.assertEqual(c.command(f"incr {self.key('word')} 1"),
                             b"CLIENT_ERROR cannot increment or decrement non-numeric value")
            c.command(f"delete {key}")
            c.command(f"delete {self.key('word')}")

    def test_d08_incr_decr_64bit_bounds(self):
        max64 = (1 << 64) - 1
        with self.client() as c:
            self.assertEqual(c.store("set", self.key("max"), str(max64).encode()),
                             b"STORED")
            self.assertEqual(c.command(f"incr {self.key('max')} 1"), b"0")
            self.assertEqual(c.store("set", self.key("small"), b"3"), b"STORED")
            self.assertEqual(c.command(f"decr {self.key('small')} 10"), b"0")
            c.command(f"delete {self.key('max')}")
            c.command(f"delete {self.key('small')}")

    # -------------------------------------------------------- 过期 / touch

    def test_d09_relative_expiry_and_zero(self):
        short, forever = self.key("short"), self.key("forever")
        with self.client() as c:
            self.assertEqual(c.store("set", short, b"v", exptime=1), b"STORED")
            self.assertEqual(c.store("set", forever, b"v", exptime=0), b"STORED")
            self.assertEqual(c.get_raw(short)[0][2], b"v")
            time.sleep(1.15)
            self.assertEqual(c.get_raw(short), [])
            self.assertEqual(c.get_raw(forever)[0][2], b"v")
            c.command(f"delete {forever}")

    def test_d10_thirty_day_boundary_absolute(self):
        with self.client() as c:
            self.assertEqual(c.store("set", self.key("rel"), b"v", exptime=30 * 86400),
                             b"STORED")
            self.assertEqual(c.get_raw(self.key("rel"))[0][2], b"v")
            # >30 天按绝对 unix 时间：1970 年时间戳立即过期
            self.assertEqual(c.store("set", self.key("abs"), b"v",
                                     exptime=30 * 86400 + 1), b"STORED")
            self.assertEqual(c.get_raw(self.key("abs")), [])
            c.command(f"delete {self.key('rel')}")

    def test_d11_touch(self):
        key = self.key("touch")
        with self.client() as c:
            self.assertEqual(c.command(f"touch {self.key('none')} 10"), b"NOT_FOUND")
            self.assertEqual(c.store("set", key, b"v", exptime=1), b"STORED")
            self.assertEqual(c.command(f"touch {key} 100"), b"TOUCHED")
            self.assertEqual(c.command(f"touch {key} abc"),
                             b"CLIENT_ERROR invalid exptime argument")
            time.sleep(1.1)
            self.assertEqual(c.get_raw(key)[0][2], b"v")
            c.command(f"delete {key}")

    def test_d12_flush_all(self):
        a, b = self.key("fa"), self.key("fb")
        with self.client() as c:
            self.assertEqual(c.store("set", a, b"1"), b"STORED")
            self.assertEqual(c.store("set", b, b"2"), b"STORED")
            self.assertEqual(c.command("flush_all"), b"OK")
            self.assertEqual(c.get_raw(a, b), [])
            self.assertEqual(c.command("flush_all abc"),
                             b"CLIENT_ERROR invalid exptime argument")

    # -------------------------------------------------------- 错误路径 / 元命令

    def test_d13_invalid_key_and_bad_commands(self):
        with self.client() as c:
            self.assertEqual(c.command("set " + "k" * 251 + " 0 0 1"),
                             b"CLIENT_ERROR bad command line format")
            self.assertEqual(c.command("set k abc 0 1"),
                             b"CLIENT_ERROR bad command line format")
            self.assertEqual(c.command("no_such_command"), b"ERROR")
            self.assertEqual(c.command("get"), b"ERROR")
            self.assertEqual(c.command(f"delete {self.key('x')} 10"),
                             b"CLIENT_ERROR bad command line format.  Usage: delete <key> [noreply]")

    def test_d14_bad_data_chunk(self):
        with self.client() as c:
            c.send_line(f"set {self.key('chunk')} 0 0 3")
            c.send(b"abcXX")
            self.assertEqual(c.read_line(), b"CLIENT_ERROR bad data chunk")
            # 连接仍可用
            self.assertEqual(c.store("set", self.key("after"), b"ok"), b"STORED")
            c.command(f"delete {self.key('after')}")

    def test_d15_version_format(self):
        with self.client() as c:
            line = c.command("version")
            self.assertTrue(line.startswith(b"VERSION "), line)
            self.assertEqual(len(line.split(b" ")), 2)

    def test_d16_stats_basic_keys_and_reset(self):
        with self.client() as c:
            info = c.stats()
            for key in ("pid", "uptime", "time", "version", "cmd_get", "cmd_set",
                        "get_hits", "get_misses", "curr_items", "bytes",
                        "total_items", "delete_hits", "delete_misses",
                        "incr_hits", "incr_misses", "cas_hits", "cas_misses",
                        "touch_hits", "touch_misses"):
                self.assertIn(key, info)
            self.assertEqual(c.command("stats reset"), b"RESET")
            after = c.stats()
            self.assertEqual(int(after["cmd_get"]), 0)
            self.assertEqual(int(after["cmd_set"]), 0)

    def test_d17_quit_closes_connection(self):
        with self.client() as c:
            c.send_line("quit")
            self.assertTrue(c.closed_by_peer())

    def test_d18_overlong_line_closes_connection(self):
        with self.client() as c:
            c.send(b"set " + b"x" * 2000)
            self.assertTrue(c.closed_by_peer())

    def test_d19_delete_noreply(self):
        key = self.key("del")
        with self.client() as c:
            c.store("set", key, b"v")
            c.send_line(f"delete {key} noreply")
            self.assertEqual(c.command(f"get {key}"), b"END")
            self.assertEqual(c.command(f"delete {key}"), b"NOT_FOUND")

    def test_d20_get_without_keys_error(self):
        with self.client() as c:
            self.assertEqual(c.command("gets"), b"ERROR")


if __name__ == "__main__":  # pragma: no cover
    unittest.main()
