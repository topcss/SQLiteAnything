"""Memcached E2E：真 ``serve`` 子进程 + 真端口 + ``pymemcache`` 客户端。

与 ``tests/memcached/`` 的区别：那边进程内起 ``Server`` 并手写原始报文；
这里走 ``python main.py serve`` 子进程，验证「装个 pymemcache 就能连」，
并覆盖重启后数据仍在（SQLite 落盘）。
"""
from __future__ import annotations

import contextlib
import importlib.util
import time
import unittest

from tests.e2e.harness import SingleServeCase

_MISSING = importlib.util.find_spec("pymemcache") is None
MISSING = "缺少 pymemcache 客户端（pip install pymemcache==4.0.0）"

if not _MISSING:  # pragma: no branch
    from pymemcache.client.base import Client


@unittest.skipIf(_MISSING, MISSING)
class MemcachedE2E(SingleServeCase):
    """pymemcache 4.0.0 连接、读写、计数、CAS、重启持久化。"""

    KIND = "memcached"

    def client(self, **kwargs):
        params = {"timeout": 5, "connect_timeout": 5, "default_noreply": False}
        params.update(kwargs)
        return Client(("127.0.0.1", self.port), **params)

    @staticmethod
    def close_client(client) -> None:
        with contextlib.suppress(Exception):
            client.close()

    @staticmethod
    def stats_dict(client) -> dict[str, str]:
        raw = client.stats()
        return {key.decode() if isinstance(key, bytes) else str(key):
                value.decode() if isinstance(value, bytes) else str(value)
                for key, value in raw.items()}

    def test_c01_connect_set_get_delete(self):
        client = self.client()
        try:
            key = f"{self.prefix}:greeting"
            self.assertTrue(client.set(key, b"hello"))
            self.assertEqual(client.get(key), b"hello")
            # set/add/replace 语义
            self.assertFalse(client.add(key, b"other"))
            self.assertTrue(client.add(f"{self.prefix}:new", b"one"))
            self.assertFalse(client.replace(f"{self.prefix}:absent", b"x"))
            self.assertTrue(client.replace(key, b"world"))
            self.assertEqual(client.get(key), b"world")
            self.assertTrue(client.delete(key))
            self.assertIsNone(client.get(key))
            self.assertFalse(client.delete(key))
            # 中文与二进制值
            self.assertTrue(client.set(f"{self.prefix}:utf8", "张三".encode("utf-8")))
            self.assertEqual(client.get(f"{self.prefix}:utf8"), "张三".encode("utf-8"))
            self.assertTrue(client.set(f"{self.prefix}:bin", b"\x00\xff\r\n"))
            self.assertEqual(client.get(f"{self.prefix}:bin"), b"\x00\xff\r\n")
        finally:
            self.close_client(client)
        self.assert_alive()

    def test_c02_get_many_append_prepend(self):
        client = self.client()
        try:
            k1 = f"{self.prefix}:m1"
            k2 = f"{self.prefix}:m2"
            self.assertTrue(client.set(k1, b"a"))
            self.assertTrue(client.set(k2, b"b"))
            self.assertEqual(client.get_many([k1, k2, f"{self.prefix}:none"]),
                             {k1: b"a", k2: b"b"})
            self.assertTrue(client.append(k1, b"-tail"))
            self.assertTrue(client.prepend(k1, b"head-"))
            self.assertEqual(client.get(k1), b"head-a-tail")
            self.assertFalse(client.append(f"{self.prefix}:none", b"x"))
        finally:
            self.close_client(client)

    def test_c03_incr_decr_touch_expiry(self):
        client = self.client()
        try:
            key = f"{self.prefix}:counter"
            self.assertTrue(client.set(key, b"10"))
            self.assertEqual(client.incr(key, 5), 15)
            self.assertEqual(client.decr(key, 3), 12)
            self.assertEqual(client.get(key), b"12")
            self.assertIsNone(client.incr(f"{self.prefix}:missing", 1))
            self.assertTrue(client.touch(key, 100))
            short = f"{self.prefix}:short"
            self.assertTrue(client.set(short, b"v", expire=1))
            self.assertEqual(client.get(short), b"v")
            time.sleep(1.15)
            self.assertIsNone(client.get(short))
        finally:
            self.close_client(client)

    def test_c04_cas_roundtrip_and_conflict(self):
        client = self.client()
        try:
            key = f"{self.prefix}:cas"
            self.assertTrue(client.set(key, b"v1"))
            value, cas = client.gets(key)
            self.assertEqual(value, b"v1")
            self.assertTrue(cas)
            self.assertTrue(client.cas(key, b"v2", cas))
            value2, cas2 = client.gets(key)
            self.assertEqual(value2, b"v2")
            self.assertNotEqual(cas2, cas)
            # 旧 CAS 冲突：不应覆盖
            self.assertFalse(client.cas(key, b"stale", cas))
            self.assertEqual(client.get(key), b"v2")
        finally:
            self.close_client(client)

    def test_c05_noreply_version_and_stats(self):
        client = self.client()
        try:
            # 显式 noreply 的写：之后的普通命令仍能正确对齐
            key = f"{self.prefix}:noreply"
            client.set(key, b"silent", noreply=True)
            self.assertEqual(client.get(key), b"silent")
            client.delete(key, noreply=True)
            self.assertIsNone(client.get(key))
            version = client.version()
            self.assertIn(b"1.6.0-sqlite", version)
            self.assertTrue(client.set(f"{self.prefix}:stats", b"12345"))
            info = self.stats_dict(client)
            self.assertIn("curr_items", info)
            self.assertIn("cmd_get", info)
            self.assertIn("get_hits", info)
            self.assertGreaterEqual(int(info["curr_items"]), 1)
        finally:
            self.close_client(client)

    def test_c06_flush_all(self):
        client = self.client()
        try:
            a = f"{self.prefix}:flush-a"
            b = f"{self.prefix}:flush-b"
            self.assertTrue(client.set(a, b"1"))
            self.assertTrue(client.set(b, b"2"))
            self.assertTrue(client.flush_all())
            self.assertIsNone(client.get(a))
            self.assertIsNone(client.get(b))
            self.assertTrue(client.set(a, b"3"))
            self.assertEqual(client.get(a), b"3")
        finally:
            self.close_client(client)

    def test_c07_persistence_across_restart(self):
        client = self.client()
        key = f"{self.prefix}:durable"
        try:
            self.assertTrue(client.set(key, b"saved", flags=9))
        finally:
            self.close_client(client)
        self.serve.restart()
        self.port = self.serve.port(self.KIND)
        client = self.client()
        try:
            self.assertEqual(client.get(key), b"saved")
            value, cas = client.gets(key)
            self.assertEqual(value, b"saved")
            self.assertTrue(cas)
        finally:
            self.close_client(client)
        self.assert_alive()


if __name__ == "__main__":  # pragma: no cover
    unittest.main()
