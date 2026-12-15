"""Redis Stream 命令族测试：XADD / XLEN / XRANGE / XREVRANGE / XREAD / XDEL / XTRIM。

注意：redis-py 8.2 默认按 RESP3 握手，XREAD 的回复在 RESP3 下是 map；
xread() 还会把 nil 统一转成 []，所以"无数据返回 None"用裸 socket 校验线格式。
"""
from __future__ import annotations

import socket
import sqlite3
import unittest

import redis

from tests.redis.helper import RedisTestServer


class RawConn:
    """最小 RESP 客户端：用于校验服务端的原始线格式（RedisTestServer 走真实 TCP）。"""

    def __init__(self, port: int) -> None:
        self.sock = socket.create_connection(("127.0.0.1", port), timeout=5)
        self.buf = b""

    def close(self) -> None:
        self.sock.close()

    def __enter__(self) -> "RawConn":
        return self

    def __exit__(self, *exc) -> None:
        self.close()

    def _fill(self) -> None:
        chunk = self.sock.recv(65536)
        if not chunk:
            raise EOFError
        self.buf += chunk

    def _line(self) -> bytes:
        while b"\r\n" not in self.buf:
            self._fill()
        line, self.buf = self.buf.split(b"\r\n", 1)
        return line

    def _exact(self, size: int) -> bytes:
        while len(self.buf) < size:
            self._fill()
        data, self.buf = self.buf[:size], self.buf[size:]
        return data

    def read(self):
        line = self._line()
        kind, rest = line[:1], line[1:]
        if kind in (b"+", b"-", b":", b",", b"#", b"_"):
            return line
        if kind == b"$":
            size = int(rest)
            return line if size < 0 else self._exact(size + 2)[:-2]
        count = int(rest)
        if kind == b"%":
            return [(self.read(), self.read()) for _ in range(count)]
        if kind in (b"*", b"~", b">"):
            return [self.read() for _ in range(count)]
        raise AssertionError(f"unsupported reply: {line!r}")

    def cmd(self, *args):
        parts = [arg if isinstance(arg, bytes) else str(arg).encode() for arg in args]
        payload = (b"*" + str(len(parts)).encode() + b"\r\n"
                   + b"".join(b"$" + str(len(p)).encode() + b"\r\n" + p + b"\r\n"
                              for p in parts))
        self.sock.sendall(payload)
        return self.read()


class StreamCase(unittest.TestCase):
    def test_xadd_auto_id_increments(self):
        with RedisTestServer() as srv:
            r = srv.client()
            first = r.xadd("s", {"f": "v1"})
            second = r.xadd("s", {"f": "v2"})
            third = r.execute_command("XADD", "s", "*", "f", "v3")
            self.assertIsInstance(first, bytes)
            self.assertGreater(_as_id(second), _as_id(first))
            self.assertGreater(_as_id(third), _as_id(second))
            self.assertEqual(r.xlen("s"), 3)

    def test_xadd_explicit_id(self):
        with RedisTestServer() as srv:
            r = srv.client()
            self.assertEqual(r.execute_command("XADD", "s", "5-5", "f", "v"), b"5-5")
            self.assertEqual(r.xadd("s", {"f": "v2"}, id="5-6"), b"5-6")
            self.assertEqual(r.execute_command("XADD", "s", "5-*", "f", "v3"), b"5-7")
            with self.assertRaises(redis.ResponseError):
                r.xadd("s", {"f": "dup"}, id="5-7")
            self.assertEqual(r.xlen("s"), 3)

    def test_xadd_nomkstream(self):
        with RedisTestServer() as srv:
            r = srv.client()
            self.assertIsNone(r.xadd("nope", {"f": "v"}, nomkstream=True))
            self.assertEqual(r.exists("nope"), 0)
            r.xadd("s", {"f": "v"})
            self.assertIsNotNone(r.xadd("s", {"f": "v2"}, nomkstream=True))
            self.assertEqual(r.xlen("s"), 2)

    def test_xadd_maxlen_truncates(self):
        with RedisTestServer() as srv:
            r = srv.client()
            for index in range(5):
                r.xadd("s", {"i": index})
            self.assertEqual(r.xlen("s"), 5)
            newest = r.xadd("s", {"i": 9}, maxlen=3)
            self.assertEqual(r.xlen("s"), 3)
            self.assertEqual(r.xrange("s")[-1][0], newest)
            r.xadd("s", {"i": 10}, maxlen=1, approximate=False)
            self.assertEqual(r.xlen("s"), 1)

    def test_xlen(self):
        with RedisTestServer() as srv:
            r = srv.client()
            self.assertEqual(r.xlen("missing"), 0)
            r.xadd("s", {"a": "1"})
            r.xadd("s", {"a": "2"})
            self.assertEqual(r.execute_command("XLEN", "s"), 2)

    def test_xrange_bounds_and_count(self):
        with RedisTestServer() as srv:
            r = srv.client()
            for seq in range(1, 4):
                r.execute_command("XADD", "s", f"{seq}-0", "f", f"v{seq}")
            with RawConn(srv.port) as raw:
                self.assertEqual(
                    raw.cmd("XRANGE", "s", "-", "+"),
                    [[b"1-0", [b"f", b"v1"]],
                     [b"2-0", [b"f", b"v2"]],
                     [b"3-0", [b"f", b"v3"]]],
                )
            self.assertEqual(
                r.xrange("s"), [(b"1-0", {b"f": b"v1"}),
                                (b"2-0", {b"f": b"v2"}),
                                (b"3-0", {b"f": b"v3"})])
            self.assertEqual(len(r.xrange("s", count=2)), 2)
            self.assertEqual([entry[0] for entry in r.xrange("s", min="2-0", max="3-0")],
                             [b"2-0", b"3-0"])
            self.assertEqual(r.xrange("missing"), [])

    def test_xrevrange(self):
        with RedisTestServer() as srv:
            r = srv.client()
            for seq in range(1, 4):
                r.execute_command("XADD", "s", f"{seq}-0", "f", f"v{seq}")
            self.assertEqual([entry[0] for entry in r.xrevrange("s")], [b"3-0", b"2-0", b"1-0"])
            self.assertEqual(
                [entry[0] for entry in r.xrevrange("s", count=2)], [b"3-0", b"2-0"])
            with RawConn(srv.port) as raw:
                self.assertEqual(
                    raw.cmd("XREVRANGE", "s", "+", "-", "COUNT", "2"),
                    [[b"3-0", [b"f", b"v3"]], [b"2-0", [b"f", b"v2"]]],
                )

    def test_xread_from_id(self):
        with RedisTestServer() as srv:
            r = srv.client()
            for seq in range(1, 4):
                r.execute_command("XADD", "s", f"{seq}-0", "f", f"v{seq}")
            got = r.xread({"s": "1-0"})
            self.assertEqual(len(got), 1)
            self.assertEqual(got[0][0], b"s")
            self.assertEqual([entry[0] for entry in got[0][1]], [b"2-0", b"3-0"])
            self.assertEqual(len(r.xread({"s": "0"}, count=1)[0][1]), 1)

    def test_xread_multi_stream(self):
        with RedisTestServer() as srv:
            r = srv.client()
            ida = r.xadd("a", {"x": "1"})
            idb = r.xadd("b", {"y": "2"})
            with RawConn(srv.port) as raw:
                self.assertEqual(
                    raw.cmd("XREAD", "STREAMS", "a", "b", "0", "0"),
                    [[b"a", [[ida, [b"x", b"1"]]]],
                     [b"b", [[idb, [b"y", b"2"]]]]],
                )
            got = r.xread({"a": "0", "b": "0"})
            self.assertEqual([pair[0] for pair in got], [b"a", b"b"])
            only_a = r.xread({"a": "0", "missing": "0"})
            self.assertEqual([pair[0] for pair in only_a], [b"a"])

    def test_xread_no_data_returns_none(self):
        with RedisTestServer() as srv:
            r = srv.client()
            r.execute_command("XADD", "s", "5-5", "f", "v")
            self.assertEqual(r.xread({"s": "$"}), [])
            self.assertEqual(r.xread({"s": "$"}, block=10), [])
            with RawConn(srv.port) as raw:
                self.assertEqual(raw.cmd("XREAD", "STREAMS", "s", "$"), b"$-1")
                self.assertEqual(raw.cmd("XREAD", "STREAMS", "s", "5-5"), b"$-1")
                self.assertEqual(raw.cmd("XREAD", "STREAMS", "absent", "0"), b"$-1")
                raw.cmd("HELLO", "3")
                self.assertEqual(raw.cmd("XREAD", "STREAMS", "s", "$"), b"_")

    def test_xdel(self):
        with RedisTestServer() as srv:
            r = srv.client()
            for seq in range(1, 4):
                r.execute_command("XADD", "s", f"{seq}-0", "f", "v")
            self.assertEqual(r.xdel("s", "1-0", "3-0"), 2)
            self.assertEqual(r.xlen("s"), 1)
            self.assertEqual(r.execute_command("XDEL", "s", "3-0"), 0)
            self.assertEqual(r.xdel("missing", "1-0"), 0)

    def test_xtrim(self):
        with RedisTestServer() as srv:
            r = srv.client()
            for seq in range(1, 6):
                r.execute_command("XADD", "s", f"{seq}-0", "f", "v")
            self.assertEqual(r.xtrim("s", maxlen=2), 3)
            self.assertEqual(r.xlen("s"), 2)
            self.assertEqual(r.execute_command("XTRIM", "s", "MAXLEN", "=", "0"), 2)
            self.assertEqual(r.xlen("s"), 0)
            self.assertEqual(r.xtrim("missing", maxlen=1), 0)

    def test_xread_unbalanced_streams(self):
        with RedisTestServer() as srv:
            r = srv.client()
            with self.assertRaises(redis.ResponseError) as ctx:
                r.execute_command("XREAD", "STREAMS", "a", "0", "b")
            self.assertIn("Unbalanced XREAD list of streams", str(ctx.exception))
            with self.assertRaises(redis.ResponseError) as ctx:
                r.execute_command("XREAD", "COUNT", "1")
            self.assertIn("syntax error", str(ctx.exception))
            with self.assertRaises(redis.ResponseError):
                r.execute_command("XREAD")

    def test_xadd_odd_field_count(self):
        with RedisTestServer() as srv:
            r = srv.client()
            with self.assertRaises(redis.ResponseError) as ctx:
                r.execute_command("XADD", "s", "*", "f")
            self.assertIn("wrong number of arguments", str(ctx.exception))
            self.assertEqual(r.exists("s"), 0)

    def test_invalid_stream_id(self):
        with RedisTestServer() as srv:
            r = srv.client()
            r.xadd("s", {"f": "v"})
            with self.assertRaises(redis.ResponseError) as ctx:
                r.execute_command("XRANGE", "s", "bad-id", "+")
            self.assertIn("Invalid stream ID", str(ctx.exception))
            with self.assertRaises(redis.ResponseError) as ctx:
                r.execute_command("XADD", "s", "oops", "f", "v")
            self.assertIn("Invalid stream ID", str(ctx.exception))
            with self.assertRaises(redis.ResponseError):
                r.execute_command("XDEL", "s", "-")

    def test_xtrim_unsupported_strategy(self):
        with RedisTestServer() as srv:
            r = srv.client()
            r.xadd("s", {"f": "v"})
            with self.assertRaises(redis.ResponseError) as ctx:
                r.execute_command("XTRIM", "s", "MINID", "5")
            self.assertIn("syntax error", str(ctx.exception))
            with self.assertRaises(redis.ResponseError) as ctx:
                r.execute_command("XTRIM", "s", "MAXLEN", "5", "extra")
            self.assertIn("syntax error", str(ctx.exception))

    def test_resp3_protocol(self):
        with RedisTestServer() as srv:
            r = srv.client(protocol=3)
            first = r.xadd("s", {"f": "v1"})
            second = r.xadd("s", {"f": "v2"})
            self.assertEqual(r.xlen("s"), 2)
            self.assertEqual(r.xrange("s"), [(first, {b"f": b"v1"}),
                                             (second, {b"f": b"v2"})])
            got = r.xread({"s": first})
            self.assertIsInstance(got, dict)
            self.assertIn(b"s", got)
            self.assertEqual(r.xread({"s": "$"}), {})
            with RawConn(srv.port) as raw:
                raw.cmd("HELLO", "3")
                reply = raw.cmd("XREAD", "STREAMS", "s", first)
                self.assertEqual(reply[0][0], b"s")
                self.assertEqual(reply[0][1], [[second, [b"f", b"v2"]]])
            self.assertEqual(r.xdel("s", first), 1)
            self.assertEqual(r.xtrim("s", maxlen=0), 1)


class StreamGroupCase(unittest.TestCase):
    """消费组第一批：XGROUP / XREADGROUP / XACK / XPENDING(summary)。

    ``delivery_count`` 只在 XPENDING extended 里可见（第二批未做），所以重复读
    的计数断言直接查 SQLite 存储，其余行为一律走客户端。
    """

    def test_xgroup_create_requires_key_or_mkstream(self):
        with RedisTestServer() as srv:
            r = srv.client()
            with self.assertRaises(redis.ResponseError) as ctx:
                r.xgroup_create("absent", "g", "0")
            self.assertTrue(str(ctx.exception).startswith(
                "The XGROUP subcommand requires the key to exist"), str(ctx.exception))
            self.assertIn("MKSTREAM", str(ctx.exception))
            self.assertEqual(r.exists("absent"), 0)

            self.assertTrue(r.xgroup_create("st", "g", "0", mkstream=True))
            self.assertEqual(r.type("st").decode(), "stream")
            self.assertEqual(r.xlen("st"), 0)
            with self.assertRaises(redis.ResponseError) as ctx:
                r.xgroup_create("st", "g", "0")
            self.assertEqual(str(ctx.exception), "BUSYGROUP Consumer Group name already exists")

    def test_xgroup_create_dollar_and_setid(self):
        with RedisTestServer() as srv:
            r = srv.client()
            first = r.xadd("st", {"f": "v1"})
            r.xgroup_create("st", "g", "$")
            second = r.xadd("st", {"f": "v2"})
            got = r.xreadgroup("g", "c1", {"st": ">"})
            self.assertEqual([entry[0] for entry in got[0][1]], [second])
            self.assertNotIn(first, [entry[0] for entry in got[0][1]])

            self.assertTrue(r.xgroup_setid("st", "g", "0"))
            again = r.xreadgroup("g", "c2", {"st": ">"})
            self.assertEqual([entry[0] for entry in again[0][1]], [first, second])
            self.assertTrue(r.xgroup_setid("st", "g", "$"))
            self.assertEqual(r.xreadgroup("g", "c3", {"st": ">"}), [])

            r.xadd("st", {"f": "v3"})
            r.xgroup_setid("st", "g", "0")
            with self.assertRaises(redis.ResponseError) as ctx:
                r.xgroup_setid("st", "nogroup", "0")
            self.assertEqual(str(ctx.exception),
                             "NOGROUP No such consumer group 'nogroup' for key name 'st'")
            with self.assertRaises(redis.ResponseError):
                r.xgroup_setid("absent", "g", "0")

    def test_xgroup_destroy(self):
        with RedisTestServer() as srv:
            r = srv.client()
            r.xadd("st", {"f": "v"})
            r.xgroup_create("st", "g", "0")
            r.xreadgroup("g", "c1", {"st": ">"})
            self.assertEqual(r.xgroup_destroy("st", "g"), 1)
            self.assertEqual(r.xgroup_destroy("st", "g"), 0)  # 组不存在
            with self.assertRaises(redis.ResponseError):
                r.execute_command("XPENDING", "st", "g")
            with self.assertRaises(redis.ResponseError) as ctx:
                r.xgroup_destroy("absent", "g")
            self.assertIn("requires the key to exist", str(ctx.exception))
            # 组的 PEL 随组一起消失：同 id 重建组后 pending 为 0
            r.xgroup_create("st", "g", "0")
            self.assertEqual(r.xpending("st", "g"), {
                "pending": 0, "min": None, "max": None, "consumers": []})

    def test_xgroup_consumers(self):
        with RedisTestServer() as srv:
            r = srv.client()
            r.xadd("st", {"f": "v"})
            r.xgroup_create("st", "g", "0")
            self.assertEqual(r.xgroup_createconsumer("st", "g", "c1"), 1)
            self.assertEqual(r.xgroup_createconsumer("st", "g", "c1"), 0)
            r.xreadgroup("g", "c1", {"st": ">"})
            self.assertEqual(r.xgroup_delconsumer("st", "g", "c1"), 1)
            self.assertEqual(r.xpending("st", "g")["pending"], 0)
            self.assertEqual(r.xgroup_delconsumer("st", "g", "c1"), 0)
            with self.assertRaises(redis.ResponseError) as ctx:
                r.xgroup_createconsumer("st", "nogroup", "c2")
            self.assertEqual(str(ctx.exception),
                             "NOGROUP No such consumer group 'nogroup' for key name 'st'")

    def test_xreadgroup_new_messages_and_pel(self):
        with RedisTestServer() as srv:
            r = srv.client()
            for seq in range(1, 5):
                r.execute_command("XADD", "st", f"{seq}-0", "f", f"v{seq}")
            r.xgroup_create("st", "g", "0")
            got = r.xreadgroup("g", "c1", {"st": ">"}, count=2)
            self.assertEqual([entry[0] for entry in got[0][1]], [b"1-0", b"2-0"])
            summary = r.xpending("st", "g")
            self.assertEqual(summary["pending"], 2)
            self.assertEqual(summary["min"], b"1-0")
            self.assertEqual(summary["max"], b"2-0")
            self.assertEqual(summary["consumers"],
                             [{"name": b"c1", "pending": 2}])

            got = r.xreadgroup("g", "c1", {"st": ">"})
            self.assertEqual([entry[0] for entry in got[0][1]], [b"3-0", b"4-0"])
            self.assertEqual(r.xreadgroup("g", "c1", {"st": ">"}), [])
            self.assertEqual(r.xpending("st", "g")["pending"], 4)

            # 另一个消费者从 $ 开始：只投递新消息
            r.xgroup_create("st", "g2", "$")
            r.xadd("st", {"f": "new"})
            got = r.xreadgroup("g2", "c2", {"st": ">"})
            self.assertEqual(len(got[0][1]), 1)

    def test_xreadgroup_repeat_read_increments_delivery_count(self):
        with RedisTestServer() as srv:
            r = srv.client()
            r.execute_command("XADD", "st", "1-0", "f", "v1")
            r.xgroup_create("st", "g", "0")
            r.xreadgroup("g", "c1", {"st": ">"})
            for _ in range(2):
                got = r.xreadgroup("g", "c1", {"st": "0"})
                self.assertEqual([entry[0] for entry in got[0][1]], [b"1-0"])
            # 只返回该消费者自己的 PEL
            r.xgroup_createconsumer("st", "g", "c2")
            self.assertEqual(r.xreadgroup("g", "c2", {"st": "0"}), [])
            conn = sqlite3.connect(srv.middleware.path)
            try:
                row = conn.execute(
                    "SELECT consumer, delivery_count FROM kv_stream_pending").fetchall()
            finally:
                conn.close()
            self.assertEqual(row, [(b"c1", 3)])

    def test_xreadgroup_noack_does_not_write_pel(self):
        with RedisTestServer() as srv:
            r = srv.client()
            r.execute_command("XADD", "st", "1-0", "f", "v1")
            r.xgroup_create("st", "g", "0")
            got = r.xreadgroup("g", "c1", {"st": ">"}, noack=True)
            self.assertEqual([entry[0] for entry in got[0][1]], [b"1-0"])
            self.assertEqual(r.xpending("st", "g")["pending"], 0)
            # last_delivered 仍然前进：别的消费者读不到这条
            self.assertEqual(r.xreadgroup("g", "c2", {"st": ">"}), [])

    def test_xack(self):
        with RedisTestServer() as srv:
            r = srv.client()
            for seq in range(1, 4):
                r.execute_command("XADD", "st", f"{seq}-0", "f", "v")
            r.xgroup_create("st", "g", "0")
            r.xreadgroup("g", "c1", {"st": ">"})
            self.assertEqual(r.xack("st", "g", "1-0", "1-0"), 1)
            self.assertEqual(r.xack("st", "g", "9-9"), 0)
            self.assertEqual(r.xpending("st", "g")["pending"], 2)
            self.assertEqual(r.xack("st", "absent", "1-0"), 0)
            self.assertEqual(r.xack("st", "nogroup", "2-0"), 0)
            with self.assertRaises(redis.ResponseError) as ctx:
                r.execute_command("XACK", "st", "g", "bad-id")
            self.assertIn("Invalid stream ID", str(ctx.exception))

    def test_pending_cleanup_on_xdel_and_xtrim(self):
        with RedisTestServer() as srv:
            r = srv.client()
            for seq in range(1, 4):
                r.execute_command("XADD", "st", f"{seq}-0", "f", "v")
            r.xgroup_create("st", "g", "0")
            r.xreadgroup("g", "c1", {"st": ">"})
            self.assertEqual(r.xpending("st", "g")["pending"], 3)
            self.assertEqual(r.xdel("st", "1-0"), 1)
            self.assertEqual(r.xpending("st", "g")["pending"], 2)
            self.assertEqual(r.xtrim("st", maxlen=1), 1)
            self.assertEqual(r.xpending("st", "g")["pending"], 1)
            # 消息清空但组还在：XPENDING / XADD 仍可用
            self.assertEqual(r.xlen("st"), 1)
            self.assertEqual(r.xtrim("st", maxlen=0), 1)
            self.assertEqual(r.xlen("st"), 0)
            self.assertEqual(r.xpending("st", "g")["pending"], 0)
            self.assertIsNotNone(r.xadd("st", {"f": "after-trim"}))
            got = r.xreadgroup("g", "c1", {"st": ">"})
            self.assertEqual(len(got[0][1]), 1)

    def test_xpending_empty_raw_shape(self):
        with RedisTestServer() as srv:
            r = srv.client()
            r.xgroup_create("st", "g", "0", mkstream=True)
            self.assertEqual(r.xpending("st", "g"), {
                "pending": 0, "min": None, "max": None, "consumers": []})
            with RawConn(srv.port) as raw:
                self.assertEqual(raw.cmd("XPENDING", "st", "g"),
                                 [b":0", b"$-1", b"$-1", []])
            for seq in range(1, 4):
                r.execute_command("XADD", "st", f"{seq}-0", "f", "v")
            r.xreadgroup("g", "c1", {"st": ">"}, count=2)
            with RawConn(srv.port) as raw:
                self.assertEqual(
                    raw.cmd("XPENDING", "st", "g"),
                    [b":2", b"1-0", b"2-0", [[b"c1", b":2"]]])

    def test_group_error_paths(self):
        with RedisTestServer() as srv:
            r = srv.client()
            r.execute_command("XADD", "st", "1-0", "f", "v")
            r.xgroup_create("st", "g", "0")
            cases = [
                (("XREADGROUP", "GROUP", "nog", "c", "STREAMS", "st", ">"),
                 "NOGROUP No such key 'st' or consumer group 'nog' "
                 "in XREADGROUP with GROUP option"),
                (("XREADGROUP", "GROUP", "g", "c", "STREAMS", "absent", ">"),
                 "NOGROUP No such key 'absent' or consumer group 'g' "
                 "in XREADGROUP with GROUP option"),
                (("XPENDING", "st", "nog"),
                 "NOGROUP No such key 'st' or consumer group 'nog'"),
                (("XPENDING", "absent", "g"),
                 "NOGROUP No such key 'absent' or consumer group 'g'"),
            ]
            for argv, expected in cases:
                with self.assertRaises(redis.ResponseError) as ctx:
                    r.execute_command(*argv)
                self.assertEqual(str(ctx.exception), expected)

            with self.assertRaises(redis.ResponseError) as ctx:
                r.execute_command("XREADGROUP", "GROUP", "g", "c", "STREAMS", "st", "$")
            self.assertIn("The $ ID is meaningless", str(ctx.exception))
            with self.assertRaises(redis.ResponseError) as ctx:
                r.execute_command("XREADGROUP", "GROUP", "g", "c", "STREAMS", "st", "+")
            self.assertIn("The + ID is meaningless", str(ctx.exception))
            with self.assertRaises(redis.ResponseError) as ctx:
                r.execute_command("XREADGROUP", "GROUP", "g", "c", "STREAMS", "st", "bad")
            self.assertIn("Invalid stream ID", str(ctx.exception))
            with self.assertRaises(redis.ResponseError) as ctx:
                r.execute_command("XREADGROUP", "GROUP", "g", "c", "STREAMS", "st")
            self.assertIn("wrong number of arguments for 'xreadgroup'", str(ctx.exception))
            with self.assertRaises(redis.ResponseError) as ctx:
                r.execute_command("XREADGROUP", "GROUP", "g", "c", "STREAMS",
                                  "st", "1-0", "st")
            self.assertIn("Unbalanced 'xreadgroup' list of streams", str(ctx.exception))
            with self.assertRaises(redis.ResponseError) as ctx:
                r.execute_command("XREADGROUP", "GROUP", "g", "c", "BOGUS",
                                  "STREAMS", "st", ">")
            self.assertEqual("syntax error", str(ctx.exception))
            with self.assertRaises(redis.ResponseError) as ctx:
                r.execute_command("XREADGROUP", "STREAMS", "st", ">")
            self.assertIn("wrong number of arguments for 'xreadgroup'", str(ctx.exception))

            with self.assertRaises(redis.ResponseError) as ctx:
                r.execute_command("XGROUP", "CREATE", "st", "g", "0", "WAT")
            self.assertIn("unknown subcommand or wrong number of arguments for 'CREATE'",
                          str(ctx.exception))
            with self.assertRaises(redis.ResponseError) as ctx:
                r.execute_command("XGROUP", "WAT", "st", "g")
            self.assertEqual("unknown subcommand 'WAT'. Try XGROUP HELP.", str(ctx.exception))
            with self.assertRaises(redis.ResponseError) as ctx:
                r.execute_command("XGROUP", "CREATE", "st", "g2")
            self.assertIn("wrong number of arguments for 'xgroup|create'", str(ctx.exception))
            with self.assertRaises(redis.ResponseError) as ctx:
                r.execute_command("XGROUP", "DESTROY", "st", "g", "extra")
            self.assertIn("wrong number of arguments for 'xgroup|destroy'", str(ctx.exception))
            with self.assertRaises(redis.ResponseError) as ctx:
                r.execute_command("XGROUP", "CREATE", "st", "g3", "*")
            self.assertIn("Invalid stream ID", str(ctx.exception))
            with self.assertRaises(redis.ResponseError) as ctx:
                r.execute_command("XPENDING", "st", "g", "-", "+", "1")
            self.assertIn("XPENDING extended form is not supported", str(ctx.exception))

            # 类型错误优先于 NOGROUP
            r.set("str", "v")
            for argv in (("XGROUP", "CREATE", "str", "g", "0"),
                         ("XREADGROUP", "GROUP", "g", "c", "STREAMS", "str", ">"),
                         ("XPENDING", "str", "g"),
                         ("XACK", "str", "g", "1-0")):
                with self.assertRaises(redis.ResponseError) as ctx:
                    r.execute_command(*argv)
                self.assertEqual(
                    "WRONGTYPE Operation against a key holding the wrong kind of value",
                    str(ctx.exception))

    def test_xreadgroup_resp3_map(self):
        with RedisTestServer() as srv:
            r = srv.client(protocol=3)
            ident = r.execute_command("XADD", "st", "1-0", "f", "v1")
            r.xgroup_create("st", "g", "0")
            got = r.xreadgroup("g", "c1", {"st": ">"})
            self.assertIsInstance(got, dict)
            self.assertIn(b"st", got)
            self.assertEqual(got[b"st"], [[(ident, {b"f": b"v1"})]])
            self.assertEqual(r.xreadgroup("g", "c1", {"st": ">"}), {})
            summary = r.execute_command("XPENDING", "st", "g")
            self.assertEqual(summary["pending"], 1)


def _as_id(raw: bytes) -> tuple[int, int]:
    ms, seq = raw.decode().split("-")
    return int(ms), int(seq)


if __name__ == "__main__":
    unittest.main()
