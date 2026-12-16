"""协议层：文本命令、分词、数据块、长行、quit、version 与错误路径。"""
from __future__ import annotations

import socket
import unittest

from tests.memcached.helper import MemcachedTestServer


class ProtocolTest(unittest.TestCase):
    def test_set_get_roundtrip_and_flags(self):
        with MemcachedTestServer() as srv, srv.client() as c:
            self.assertEqual(c.store("set", "greeting", b"hello"), b"STORED")
            self.assertEqual(c.get_raw("greeting"), [(b"greeting", 0, b"hello", None)])
            self.assertEqual(c.store("set", "flagged", b"x", flags=4294967295), b"STORED")
            self.assertEqual(c.get_raw("flagged"),
                             [(b"flagged", 4294967295, b"x", None)])
            self.assertEqual(c.store("set", "zero", b"", flags=7), b"STORED")
            self.assertEqual(c.get_raw("zero"), [(b"zero", 7, b"", None)])

    def test_binary_value_and_key_survive(self):
        with MemcachedTestServer() as srv, srv.client() as c:
            payload = b"line1\r\nline2\x00\xff" + bytes(range(256))
            self.assertEqual(c.store("set", b"bin-key", payload, flags=42), b"STORED")
            self.assertEqual(c.get_raw(b"bin-key"),
                             [(b"bin-key", 42, payload, None)])
            # 高字节 key 也允许（只禁止空格/控制字符）
            high_key = "键-é".encode("utf-8")
            self.assertEqual(c.store("set", high_key, b"v"), b"STORED")
            self.assertEqual(c.get_values(high_key), {high_key: (0, b"v")})

    def test_version_and_quit(self):
        with MemcachedTestServer() as srv, srv.client() as c:
            line = c.command("version")
            self.assertTrue(line.startswith(b"VERSION "), line)
            self.assertIn(b"sqlite", line.lower())
            # version 不接受多余参数
            self.assertEqual(c.command("version extra"), b"ERROR")
            # quit 直接断开，不回包
            c.send_line("quit")
            self.assertTrue(c.closed_by_peer())
            self.assertEqual(bytes(c.buf), b"")

    def test_unknown_and_empty_lines(self):
        with MemcachedTestServer() as srv, srv.client() as c:
            self.assertEqual(c.command("bogus"), b"ERROR")
            self.assertEqual(c.command(""), b"ERROR")
            # 命令名大小写敏感（与真实 memcached 一致）
            self.assertEqual(c.command("GET foo"), b"ERROR")
            self.assertEqual(c.command("SET foo 0 0 1"), b"ERROR")

    def test_pipeline_and_lf_only_line(self):
        with MemcachedTestServer() as srv, srv.client() as c:
            # 流水线：一次写入两条命令，按序返回
            c.send(b"set p1 0 0 1\r\nA\r\nset p2 0 0 1\r\nB\r\n")
            self.assertEqual(c.read_line(), b"STORED")
            self.assertEqual(c.read_line(), b"STORED")
            self.assertEqual(c.get_values("p1", "p2"),
                             {b"p1": (0, b"A"), b"p2": (0, b"B")})
            # 行结束可以是裸 LF（真实 memcached 接受）
            c.send(b"get p1\n")
            self.assertEqual(c.read_line(), b"VALUE p1 0 1")
            self.assertEqual(c.read_exact(1), b"A")
            self.assertEqual(c.read_exact(2), b"\r\n")
            self.assertEqual(c.read_line(), b"END")

    def test_key_validation(self):
        with MemcachedTestServer() as srv, srv.client() as c:
            long_key = b"k" * 250
            self.assertEqual(c.store("set", long_key, b"1"), b"STORED")
            self.assertEqual(c.get_values(long_key), {long_key: (0, b"1")})
            # 头部校验失败不会消费数据块，这里只发命令行（与真实 memcached 一致）
            self.assertEqual(c.command("set " + "k" * 251 + " 0 0 1"),
                             b"CLIENT_ERROR bad command line format")
            # 控制字符（tab）不允许出现在 key 里
            self.assertEqual(c.command("set bad\tkey 0 0 1"), b"CLIENT_ERROR bad command line format")
            # 上面的错误命令没有数据块；后续命令仍能对齐
            self.assertEqual(c.store("set", "ok", b"1"), b"STORED")
            self.assertEqual(c.command("get " + "k" * 251),
                             b"CLIENT_ERROR bad command line format")

    def test_bad_header_and_data_chunk(self):
        with MemcachedTestServer() as srv, srv.client() as c:
            self.assertEqual(c.command("set k abc 0 1"), b"CLIENT_ERROR bad command line format")
            self.assertEqual(c.command("set k 0 abc 1"), b"CLIENT_ERROR bad command line format")
            self.assertEqual(c.command("set k 0 0 abc"), b"CLIENT_ERROR bad command line format")
            self.assertEqual(c.command("set k -1 0 1"), b"CLIENT_ERROR bad command line format")
            self.assertEqual(c.command("set k 4294967296 0 1"), b"CLIENT_ERROR bad command line format")
            self.assertEqual(c.command("set k 0 0 -1"), b"CLIENT_ERROR bad command line format")
            self.assertEqual(c.command("set k 0 0"), b"CLIENT_ERROR bad command line format")
            # 数据块结尾不是 CRLF → CLIENT_ERROR bad data chunk
            c.send_line(b"set bad 0 0 3")
            c.send(b"abcXX")
            self.assertEqual(c.read_line(), b"CLIENT_ERROR bad data chunk")
            # 连接仍可用
            self.assertEqual(c.store("set", "after", b"ok"), b"STORED")
            self.assertEqual(c.get_values("after"), {b"after": (0, b"ok")})

    def test_overlong_command_line_closes_connection(self):
        with MemcachedTestServer() as srv, srv.client() as c:
            # 非 get/gets 命令行超过 1024 字节还没有换行：真实 memcached 直接断开
            c.send(b"set " + b"x" * 2000)
            self.assertTrue(c.closed_by_peer())
            self.assertEqual(bytes(c.buf), b"")

    def test_binary_protocol_is_not_supported(self):
        with MemcachedTestServer() as srv:
            with socket.create_connection(("127.0.0.1", srv.port), timeout=3) as sock:
                sock.sendall(b"\x80\x00\x00\x00\x00\x00\x00\x00")
                sock.settimeout(2)
                self.assertEqual(sock.recv(16), b"")


if __name__ == "__main__":  # pragma: no cover
    unittest.main()
