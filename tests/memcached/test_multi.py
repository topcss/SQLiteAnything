"""多 key 读取、stats 命名与计数、错误命令与清理。"""
from __future__ import annotations

import unittest

from tests.memcached.helper import MemcachedTestServer


class MultiKeyTest(unittest.TestCase):
    def test_get_multiple_keys_order_and_missing(self):
        with MemcachedTestServer() as srv, srv.client() as c:
            self.assertEqual(c.store("set", "a", b"1", flags=1), b"STORED")
            self.assertEqual(c.store("set", "b", b"22", flags=2), b"STORED")
            self.assertEqual(c.store("set", "c", b"333", flags=3), b"STORED")
            items = c.get_raw("c", "missing", "a", "b", "a")
            self.assertEqual(items, [
                (b"c", 3, b"333", None),
                (b"a", 1, b"1", None),
                (b"b", 2, b"22", None),
                (b"a", 1, b"1", None),
            ])

    def test_gets_multiple_keys_with_cas(self):
        with MemcachedTestServer() as srv, srv.client() as c:
            c.store("set", "x", b"1")
            c.store("set", "y", b"2")
            items = c.get_raw("y", "nope", "x", cas=True)
            self.assertEqual([item[0] for item in items], [b"y", b"x"])
            self.assertTrue(all(item[3] for item in items))

    def test_get_without_keys_and_bad_arity(self):
        with MemcachedTestServer() as srv, srv.client() as c:
            self.assertEqual(c.command("get"), b"ERROR")
            self.assertEqual(c.command("gets"), b"ERROR")
            self.assertEqual(c.command("delete"), b"ERROR")
            self.assertEqual(c.command("incr k"), b"ERROR")
            self.assertEqual(c.command("touch k"), b"ERROR")

    def test_stats_real_names_and_counters(self):
        with MemcachedTestServer() as srv, srv.client() as c:
            info = c.stats()
            required = {
                "pid", "uptime", "time", "version", "pointer_size",
                "curr_connections", "total_connections", "rejected_connections",
                "cmd_get", "cmd_set", "cmd_flush", "cmd_touch",
                "get_hits", "get_misses", "get_expired", "get_flushed",
                "delete_hits", "delete_misses", "incr_hits", "incr_misses",
                "decr_hits", "decr_misses", "cas_hits", "cas_misses", "cas_badval",
                "touch_hits", "touch_misses", "bytes_read", "bytes_written",
                "curr_items", "total_items", "bytes", "limit_maxbytes",
            }
            self.assertTrue(required.issubset(info.keys()),
                            f"缺少 stats 键: {required - set(info.keys())}")
            before = info
            self.assertEqual(c.store("set", "k", b"hello"), b"STORED")
            self.assertEqual(c.get_raw("k"), [(b"k", 0, b"hello", None)])
            self.assertEqual(c.get_raw("missing"), [])
            self.assertEqual(c.command("delete k"), b"DELETED")
            self.assertEqual(c.command("delete k"), b"NOT_FOUND")
            after = c.stats()
            self.assertEqual(int(after["cmd_set"]), int(before["cmd_set"]) + 1)
            self.assertEqual(int(after["cmd_get"]), int(before["cmd_get"]) + 2)
            self.assertEqual(int(after["get_hits"]), int(before["get_hits"]) + 1)
            self.assertEqual(int(after["get_misses"]), int(before["get_misses"]) + 1)
            self.assertEqual(int(after["delete_hits"]), int(before["delete_hits"]) + 1)
            self.assertEqual(int(after["delete_misses"]), int(before["delete_misses"]) + 1)
            self.assertEqual(int(after["curr_items"]), 0)
            self.assertEqual(int(after["bytes"]), 0)
            self.assertGreaterEqual(int(after["total_items"]), 1)

    def test_stats_curr_items_and_bytes(self):
        with MemcachedTestServer() as srv, srv.client() as c:
            c.store("set", "a", b"12345")
            c.store("set", "b", b"678")
            info = c.stats()
            self.assertEqual(int(info["curr_items"]), 2)
            self.assertEqual(int(info["bytes"]), 8)

    def test_stats_reset_and_unsupported_subcommands(self):
        with MemcachedTestServer() as srv, srv.client() as c:
            c.store("set", "k", b"v")
            c.get_raw("k")
            self.assertEqual(c.command("stats reset"), b"RESET")
            info = c.stats()
            self.assertEqual(int(info["cmd_set"]), 0)
            self.assertEqual(int(info["cmd_get"]), 0)
            self.assertEqual(int(info["get_hits"]), 0)
            # 明确不支持 items / slabs / sizes 的细节，不假装返回
            for sub in ("items", "slabs", "sizes", "conns"):
                self.assertEqual(c.command(f"stats {sub}"), b"ERROR")

    def test_delete_noreply_and_legacy_delay_rejected(self):
        with MemcachedTestServer() as srv, srv.client() as c:
            c.store("set", "d", b"v")
            self.assertEqual(c.command("delete d 10"),
                             b"CLIENT_ERROR bad command line format.  Usage: delete <key> [noreply]")
            self.assertEqual(c.get_values("d"), {b"d": (0, b"v")})
            # 1.6 对旧式 `delete key 0` 保持兼容：立即删除
            self.assertEqual(c.command("delete d 0"), b"DELETED")
            c.store("set", "d", b"v")
            self.assertIsNone(c.command("delete d noreply"))
            self.assertEqual(c.read_available(), b"")
            self.assertEqual(c.get_raw("d"), [])

    def test_flush_all_resets_items_and_expired_cleanup(self):
        with MemcachedTestServer() as srv, srv.client() as c:
            for index in range(20):
                c.store("set", f"k{index}", b"x", exptime=0 if index % 2 else 1)
            self.assertEqual(c.command("flush_all 0"), b"OK")
            self.assertEqual(c.stats()["curr_items"], "0")
            self.assertEqual(c.get_raw("k0", "k1"), [])


if __name__ == "__main__":  # pragma: no cover
    unittest.main()
