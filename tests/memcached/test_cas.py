"""CAS：gets 返回唯一值、cas 成功/冲突/缺失、唯一值递增与修改后变化。"""
from __future__ import annotations

import unittest

from tests.memcached.helper import MemcachedTestServer


class CasTest(unittest.TestCase):
    def test_gets_returns_cas_and_cas_roundtrip(self):
        with MemcachedTestServer() as srv, srv.client() as c:
            self.assertEqual(c.store("set", "k", b"v1"), b"STORED")
            first = c.get_raw("k", cas=True)[0]
            cas1 = first[3]
            self.assertIsInstance(cas1, int)
            self.assertGreater(cas1, 0)
            # get（不带 s）不返回 cas，但数据一致
            self.assertEqual(c.get_raw("k"), [(b"k", 0, b"v1", None)])
            self.assertEqual(c.store("cas", "k", b"v2", cas=cas1), b"STORED")
            second = c.get_raw("k", cas=True)[0]
            self.assertEqual(second[2], b"v2")
            self.assertNotEqual(second[3], cas1)
            self.assertGreater(second[3], cas1)

    def test_cas_mismatch_missing_and_noreply(self):
        with MemcachedTestServer() as srv, srv.client() as c:
            before = c.stats()
            self.assertEqual(c.store("cas", "absent", b"x", cas=1), b"NOT_FOUND")
            self.assertEqual(c.store("set", "k", b"v"), b"STORED")
            cas = c.get_raw("k", cas=True)[0][3]
            self.assertEqual(c.store("cas", "k", b"bad", cas=cas + 99), b"EXISTS")
            self.assertEqual(c.get_values("k"), {b"k": (0, b"v")})
            # 冲突计数与成功计数
            self.assertEqual(c.store("cas", "k", b"ok", cas=cas), b"STORED")
            after = c.stats()
            self.assertEqual(int(after["cas_hits"]), int(before["cas_hits"]) + 1)
            self.assertEqual(int(after["cas_badval"]), int(before["cas_badval"]) + 1)
            self.assertEqual(int(after["cas_misses"]), int(before["cas_misses"]) + 1)
            # noreply 的 cas：不发回复也不影响状态
            cas2 = c.get_raw("k", cas=True)[0][3]
            self.assertIsNone(c.store("cas", "k", b"silent", cas=cas2, noreply=True))
            self.assertEqual(c.read_available(), b"")
            self.assertEqual(c.get_values("k"), {b"k": (0, b"silent")})

    def test_cas_updated_by_mutations(self):
        with MemcachedTestServer() as srv, srv.client() as c:
            self.assertEqual(c.store("set", "n", b"10"), b"STORED")
            cas_set = c.get_raw("n", cas=True)[0][3]
            self.assertEqual(c.command("incr n 1"), b"11")
            cas_incr = c.get_raw("n", cas=True)[0][3]
            self.assertNotEqual(cas_incr, cas_set)
            self.assertEqual(c.store("append", "n", b"2"), b"STORED")
            cas_append = c.get_raw("n", cas=True)[0][3]
            self.assertGreater(cas_append, cas_incr)
            self.assertEqual(c.get_values("n"), {b"n": (0, b"112")})

    def test_cas_unique_values_increase_across_keys(self):
        with MemcachedTestServer() as srv, srv.client() as c:
            tokens = []
            for index in range(5):
                self.assertEqual(c.store("set", f"k{index}", b"v"), b"STORED")
                tokens.append(c.get_raw(f"k{index}", cas=True)[0][3])
            self.assertEqual(tokens, sorted(tokens))
            self.assertEqual(len(set(tokens)), len(tokens))
            # 覆盖写也会换新值
            self.assertEqual(c.store("set", "k0", b"v2"), b"STORED")
            new_token = c.get_raw("k0", cas=True)[0][3]
            self.assertGreater(new_token, tokens[-1])

    def test_touch_keeps_cas(self):
        with MemcachedTestServer() as srv, srv.client() as c:
            self.assertEqual(c.store("set", "t", b"v", exptime=1), b"STORED")
            cas = c.get_raw("t", cas=True)[0][3]
            self.assertEqual(c.command("touch t 100"), b"TOUCHED")
            self.assertEqual(c.get_raw("t", cas=True)[0][3], cas)

    def test_cas_syntax_errors(self):
        with MemcachedTestServer() as srv, srv.client() as c:
            self.assertEqual(c.command("cas k 0 0 1"), b"CLIENT_ERROR bad command line format")
            self.assertEqual(c.command("cas k 0 0 1 abc"), b"CLIENT_ERROR bad command line format")
            self.assertEqual(c.command("cas k 0 0 1 1 extra"),
                             b"CLIENT_ERROR bad command line format")


if __name__ == "__main__":  # pragma: no cover
    unittest.main()
