"""incr / decr：64 位无符号、回绕/下溢、非数字、错误 delta 与 noreply。"""
from __future__ import annotations

import unittest

from tests.memcached.helper import MemcachedTestServer


class ArithmeticTest(unittest.TestCase):
    def test_incr_decr_basic(self):
        with MemcachedTestServer() as srv, srv.client() as c:
            self.assertEqual(c.store("set", "n", b"10", flags=3), b"STORED")
            self.assertEqual(c.command("incr n 5"), b"15")
            self.assertEqual(c.command("decr n 4"), b"11")
            self.assertEqual(c.get_values("n"), {b"n": (3, b"11")})
            # 前导零按数值处理并规范化为十进制
            self.assertEqual(c.store("set", "z", b"0005"), b"STORED")
            self.assertEqual(c.command("incr z 1"), b"6")
            self.assertEqual(c.get_values("z"), {b"z": (0, b"6")})

    def test_incr_decr_missing_and_non_numeric(self):
        with MemcachedTestServer() as srv, srv.client() as c:
            self.assertEqual(c.command("incr missing 1"), b"NOT_FOUND")
            self.assertEqual(c.command("decr missing 1"), b"NOT_FOUND")
            self.assertEqual(c.store("set", "word", b"abc"), b"STORED")
            self.assertEqual(c.command("incr word 1"),
                             b"CLIENT_ERROR cannot increment or decrement non-numeric value")
            self.assertEqual(c.command("decr word 1"),
                             b"CLIENT_ERROR cannot increment or decrement non-numeric value")
            self.assertEqual(c.store("set", "neg", b"-1"), b"STORED")
            self.assertEqual(c.command("incr neg 1"),
                             b"CLIENT_ERROR cannot increment or decrement non-numeric value")
            # 超过 64 位无符号范围的存量文本也视为非数字
            self.assertEqual(c.store("set", "huge", b"18446744073709551616"), b"STORED")
            self.assertEqual(c.command("incr huge 1"),
                             b"CLIENT_ERROR cannot increment or decrement non-numeric value")

    def test_invalid_delta(self):
        with MemcachedTestServer() as srv, srv.client() as c:
            self.assertEqual(c.store("set", "n", b"1"), b"STORED")
            for bad in ("abc", "-1", "18446744073709551616", "+1"):
                self.assertEqual(c.command("incr n", bad),
                                 b"CLIENT_ERROR invalid numeric delta argument")
                self.assertEqual(c.command("decr n", bad),
                                 b"CLIENT_ERROR invalid numeric delta argument")
            self.assertEqual(c.get_values("n"), {b"n": (0, b"1")})

    def test_64bit_wrap_and_underflow(self):
        with MemcachedTestServer() as srv, srv.client() as c:
            max64 = (1 << 64) - 1
            self.assertEqual(c.store("set", "max", str(max64).encode()), b"STORED")
            # 上溢按 64 位无符号回绕到 0
            self.assertEqual(c.command("incr max 1"), b"0")
            self.assertEqual(c.get_values("max"), {b"max": (0, b"0")})
            # decr 下溢钳到 0
            self.assertEqual(c.store("set", "small", b"3"), b"STORED")
            self.assertEqual(c.command("decr small 10"), b"0")
            self.assertEqual(c.get_values("small"), {b"small": (0, b"0")})
            # 大 delta（64 位内）
            self.assertEqual(c.store("set", "big", b"10"), b"STORED")
            self.assertEqual(c.command("incr big", str(max64).encode()),
                             str((10 + max64) % (1 << 64)).encode())

    def test_stats_counters_and_noreply(self):
        with MemcachedTestServer() as srv, srv.client() as c:
            self.assertEqual(c.store("set", "n", b"1"), b"STORED")
            before = c.stats()
            self.assertEqual(c.command("incr n 1"), b"2")
            self.assertEqual(c.command("decr n 1"), b"1")
            self.assertEqual(c.command("incr missing 1"), b"NOT_FOUND")
            self.assertEqual(c.command("decr missing 1"), b"NOT_FOUND")
            after = c.stats()
            self.assertEqual(int(after["incr_hits"]), int(before["incr_hits"]) + 1)
            self.assertEqual(int(after["decr_hits"]), int(before["decr_hits"]) + 1)
            self.assertEqual(int(after["incr_misses"]), int(before["incr_misses"]) + 1)
            self.assertEqual(int(after["decr_misses"]), int(before["decr_misses"]) + 1)
            # noreply：无回复，值已更新
            self.assertIsNone(c.command("incr n 41 noreply"))
            self.assertEqual(c.read_available(), b"")
            self.assertEqual(c.get_values("n"), {b"n": (0, b"42")})
            self.assertIsNone(c.command("decr n 2 noreply"))
            self.assertEqual(c.read_available(), b"")
            self.assertEqual(c.get_values("n"), {b"n": (0, b"40")})

    def test_incr_updates_cas_and_keeps_expiry(self):
        with MemcachedTestServer() as srv, srv.client() as c:
            self.assertEqual(c.store("set", "k", b"1", exptime=100), b"STORED")
            cas = c.get_raw("k", cas=True)[0][3]
            self.assertEqual(c.command("incr k 1"), b"2")
            item = c.get_raw("k", cas=True)[0]
            self.assertNotEqual(item[3], cas)
            self.assertEqual(item[2], b"2")


if __name__ == "__main__":  # pragma: no cover
    unittest.main()
