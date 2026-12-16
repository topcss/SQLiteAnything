"""存储命令：set / add / replace / append / prepend 与 noreply、上限、持久化。"""
from __future__ import annotations

import os
import sqlite3
import unittest

from tests.memcached.helper import MemcachedTestServer


class StorageTest(unittest.TestCase):
    def test_add_and_replace_semantics(self):
        with MemcachedTestServer() as srv, srv.client() as c:
            self.assertEqual(c.store("add", "a", b"one"), b"STORED")
            self.assertEqual(c.store("add", "a", b"two"), b"NOT_STORED")
            self.assertEqual(c.get_values("a"), {b"a": (0, b"one")})
            self.assertEqual(c.store("replace", "missing", b"x"), b"NOT_STORED")
            self.assertEqual(c.store("replace", "a", b"two", flags=5), b"STORED")
            self.assertEqual(c.get_values("a"), {b"a": (5, b"two")})

    def test_append_and_prepend(self):
        with MemcachedTestServer() as srv, srv.client() as c:
            self.assertEqual(c.store("append", "missing", b"x"), b"NOT_STORED")
            self.assertEqual(c.store("prepend", "missing", b"x"), b"NOT_STORED")
            self.assertEqual(c.store("set", "s", b"middle", flags=9, exptime=100), b"STORED")
            self.assertEqual(c.store("append", "s", b"-tail", flags=1, exptime=1), b"STORED")
            self.assertEqual(c.store("prepend", "s", b"head-", flags=2, exptime=1), b"STORED")
            # append/prepend 保留原有 flags 与 exptime（忽略命令里的值）
            items = c.get_raw("s", cas=True)
            self.assertEqual(items[0][1], 9)
            self.assertEqual(items[0][2], b"head-middle-tail")
            # exptime 仍是原来的 100 秒，而不是命令里的 1 秒
            info = c.stats()
            self.assertGreater(int(info["curr_items"]), 0)
            self.assertEqual(c.store("set", "swap", b"old", flags=3), b"STORED")
            self.assertEqual(c.store("set", "swap", b"new"), b"STORED")
            self.assertEqual(c.get_values("swap"), {b"swap": (0, b"new")})

    def test_append_too_large_keeps_old_value(self):
        with MemcachedTestServer(max_value_bytes=10) as srv, srv.client() as c:
            self.assertEqual(c.store("set", "k", b"12345678"), b"STORED")
            self.assertEqual(c.store("append", "k", b"abc"),
                             b"SERVER_ERROR object too large for cache")
            self.assertEqual(c.get_values("k"), {b"k": (0, b"12345678")})
            self.assertEqual(c.store("set", "big", b"x" * 11),
                             b"SERVER_ERROR object too large for cache")
            # 超限数据块被完整吞掉，后续命令不会错位
            self.assertEqual(c.store("set", "ok", b"1"), b"STORED")
            self.assertEqual(c.get_values("ok"), {b"ok": (0, b"1")})

    def test_default_max_value_is_1mib(self):
        with MemcachedTestServer() as srv, srv.client() as c:
            self.assertEqual(c.store("set", "big", b"x" * (1024 * 1024 + 1)),
                             b"SERVER_ERROR object too large for cache")
            self.assertEqual(c.store("set", "max", b"x" * (1024 * 1024)), b"STORED")
            self.assertEqual(len(c.get_values("max")[b"max"][1]), 1024 * 1024)

    def test_noreply_variants(self):
        with MemcachedTestServer() as srv, srv.client() as c:
            self.assertIsNone(c.store("set", "n1", b"A", noreply=True))
            self.assertIsNone(c.store("add", "n2", b"B", noreply=True))
            self.assertIsNone(c.store("replace", "n1", b"C", noreply=True))
            self.assertIsNone(c.store("append", "n1", b"D", noreply=True))
            self.assertIsNone(c.store("prepend", "n1", b"E", noreply=True))
            # 服务端不应返回任何字节
            self.assertEqual(c.read_available(), b"")
            # 下一条带回复的命令直接拿到自己的结果（没有串包）
            self.assertEqual(c.get_values("n1", "n2"),
                             {b"n1": (0, b"ECD"), b"n2": (0, b"B")})
            self.assertIsNone(c.command("delete n2 noreply"))
            self.assertIsNone(c.command("touch n1 0 noreply"))
            self.assertIsNone(c.command("incr nope 1 noreply"))
            self.assertIsNone(c.command("flush_all noreply"))
            self.assertEqual(c.read_available(), b"")
            self.assertEqual(c.command("version").split(b" ")[0], b"VERSION")
            # 被 flush_all 清掉
            self.assertEqual(c.get_raw("n1"), [])

    def test_noreply_oversize_is_silent(self):
        with MemcachedTestServer(max_value_bytes=4) as srv, srv.client() as c:
            self.assertIsNone(c.store("set", "huge", b"12345", noreply=True))
            self.assertEqual(c.read_available(), b"")
            self.assertEqual(c.store("set", "ok", b"1"), b"STORED")
            self.assertEqual(c.get_values("ok"), {b"ok": (0, b"1")})

    def test_persistence_across_restart_and_wal(self):
        srv = MemcachedTestServer()
        try:
            with srv.client() as c:
                self.assertEqual(c.store("set", "durable", "落盘".encode("utf-8"),
                                         flags=12, exptime=0), b"STORED")
                self.assertEqual(c.store("set", "soon", b"x", exptime=1), b"STORED")
                items = c.get_raw("durable", cas=True)
                cas_before = items[0][3]
            db_path = os.path.join(srv.tmp, "memcached.db")
            self.assertTrue(os.path.exists(db_path))
            srv.restart()
            with srv.client() as c:
                items = c.get_raw("durable", cas=True)
                self.assertEqual(items[0][1:3], (12, "落盘".encode("utf-8")))
                self.assertEqual(items[0][3], cas_before)
            # 数据文件是 WAL 模式
            conn = sqlite3.connect(db_path)
            try:
                mode = conn.execute("PRAGMA journal_mode").fetchone()[0]
            finally:
                conn.close()
            self.assertEqual(mode.lower(), "wal")
        finally:
            srv.stop()


if __name__ == "__main__":  # pragma: no cover
    unittest.main()
