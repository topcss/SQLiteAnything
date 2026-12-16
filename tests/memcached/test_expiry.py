"""过期语义：相对秒、绝对 unix 时间、30 天分界、touch 与 flush_all。"""
from __future__ import annotations

import time
import unittest

from tests.memcached.helper import MemcachedTestServer


class ExpiryTest(unittest.TestCase):
    def test_relative_expiry_and_zero_never_expires(self):
        with MemcachedTestServer() as srv, srv.client() as c:
            self.assertEqual(c.store("set", "forever", b"v", exptime=0), b"STORED")
            self.assertEqual(c.store("set", "short", b"v", exptime=1), b"STORED")
            self.assertEqual(c.get_values("short"), {b"short": (0, b"v")})
            time.sleep(1.15)
            self.assertEqual(c.get_raw("short"), [])
            self.assertEqual(c.get_values("forever"), {b"forever": (0, b"v")})

    def test_thirty_day_boundary(self):
        with MemcachedTestServer() as srv, srv.client() as c:
            # 正好 30 天（2592000）按相对秒处理（仍在）
            self.assertEqual(c.store("set", "rel", b"v", exptime=30 * 86400), b"STORED")
            self.assertEqual(c.get_values("rel"), {b"rel": (0, b"v")})
            # 超过 30 天按绝对 unix 时间：2592001 是 1970 年，立即过期
            self.assertEqual(c.store("set", "abs-old", b"v", exptime=30 * 86400 + 1),
                             b"STORED")
            self.assertEqual(c.get_raw("abs-old"), [])
            # 未来 1 秒的绝对时间戳
            future = int(time.time()) + 1
            self.assertEqual(c.store("set", "abs-new", b"v", exptime=future), b"STORED")
            self.assertEqual(c.get_values("abs-new"), {b"abs-new": (0, b"v")})
            time.sleep(1.2)
            self.assertEqual(c.get_raw("abs-new"), [])

    def test_negative_exptime_is_immediately_expired(self):
        with MemcachedTestServer() as srv, srv.client() as c:
            self.assertEqual(c.store("set", "neg", b"v", exptime=-1), b"STORED")
            self.assertEqual(c.get_raw("neg"), [])
            # 过期 key 对 add 来说等同于不存在
            self.assertEqual(c.store("add", "neg", b"new"), b"STORED")
            self.assertEqual(c.get_values("neg"), {b"neg": (0, b"new")})

    def test_expired_key_semantics_for_add_replace_incr(self):
        with MemcachedTestServer() as srv, srv.client() as c:
            self.assertEqual(c.store("set", "gone", b"10", exptime=1), b"STORED")
            time.sleep(1.15)
            self.assertEqual(c.store("replace", "gone", b"x"), b"NOT_STORED")
            self.assertEqual(c.command("incr gone 1"), b"NOT_FOUND")
            self.assertEqual(c.store("set", "gone", b"20"), b"STORED")
            self.assertEqual(c.get_values("gone"), {b"gone": (0, b"20")})

    def test_touch_updates_expiry(self):
        with MemcachedTestServer() as srv, srv.client() as c:
            self.assertEqual(c.command("touch missing 10"), b"NOT_FOUND")
            self.assertEqual(c.store("set", "t", b"v", exptime=0), b"STORED")
            info = c.stats()
            before = int(info["touch_hits"])
            self.assertEqual(c.command("touch t 1"), b"TOUCHED")
            self.assertEqual(int(c.stats()["touch_hits"]), before + 1)
            self.assertEqual(c.command("touch t abc"), b"CLIENT_ERROR invalid exptime argument")
            self.assertEqual(c.command("touch t -1"), b"TOUCHED")
            # -1 立即过期
            self.assertEqual(c.get_raw("t"), [])
            self.assertEqual(int(c.stats()["touch_hits"]), before + 2)

    def test_touch_lazy_expiry_and_expired_stats(self):
        with MemcachedTestServer() as srv, srv.client() as c:
            self.assertEqual(c.store("set", "x", b"v", exptime=1), b"STORED")
            self.assertEqual(c.store("set", "y", b"v"), b"STORED")
            self.assertEqual(int(c.stats()["curr_items"]), 2)
            time.sleep(1.15)
            # 惰性过期：没访问前物理行可能还在，但 stats 的 curr_items 不计过期
            info = c.stats()
            self.assertEqual(int(info["curr_items"]), 1)
            self.assertEqual(int(info["bytes"]), 1)
            before = c.stats()
            self.assertEqual(c.get_raw("x"), [])
            after = c.stats()
            self.assertEqual(int(after["get_misses"]), int(before["get_misses"]) + 1)
            self.assertEqual(int(after["get_expired"]), int(before["get_expired"]) + 1)

    def test_flush_all_immediate_and_delayed(self):
        with MemcachedTestServer() as srv, srv.client() as c:
            self.assertEqual(c.store("set", "a", b"1"), b"STORED")
            self.assertEqual(c.store("set", "b", b"2"), b"STORED")
            self.assertEqual(c.command("flush_all"), b"OK")
            self.assertEqual(c.get_raw("a", "b"), [])
            self.assertEqual(c.command("flush_all abc"),
                             b"CLIENT_ERROR invalid exptime argument")
            # 延迟清空：到点前可读，到点后旧数据失效，新写入的数据保留
            self.assertEqual(c.store("set", "old", b"x"), b"STORED")
            self.assertEqual(c.command("flush_all 1"), b"OK")
            self.assertEqual(c.get_values("old"), {b"old": (0, b"x")})
            time.sleep(1.15)
            self.assertEqual(c.get_raw("old"), [])
            self.assertEqual(c.store("set", "fresh", b"y"), b"STORED")
            self.assertEqual(c.get_values("fresh"), {b"fresh": (0, b"y")})

    def test_append_preserves_exptime(self):
        with MemcachedTestServer() as srv, srv.client() as c:
            self.assertEqual(c.store("set", "k", b"a", exptime=1), b"STORED")
            self.assertEqual(c.store("append", "k", b"b", exptime=100), b"STORED")
            self.assertEqual(c.get_values("k"), {b"k": (0, b"ab")})
            time.sleep(1.15)
            # 沿用原有 1 秒过期，而不是 append 命令里的 100
            self.assertEqual(c.get_raw("k"), [])


if __name__ == "__main__":  # pragma: no cover
    unittest.main()
