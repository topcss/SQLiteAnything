"""有序集合命令测试：通过真实 RESP 服务验证 ZADD/ZRANGE/ZPOPMIN 等。"""
from __future__ import annotations

import unittest

import redis

from tests.redis.helper import RedisTestServer


class ZSetCommandCase(unittest.TestCase):
    def test_zadd_basic(self):
        with RedisTestServer() as srv:
            r = srv.client()
            self.assertEqual(r.execute_command("ZADD", "z", 1, "a", 2, "b"), 2)
            self.assertEqual(r.execute_command("ZADD", "z", 1.5, "a", 3, "c"), 1)
            self.assertEqual(r.execute_command("ZCARD", "z"), 3)
            self.assertEqual(r.execute_command("ZADD", "z", 1.5, "a"), 0)
            self.assertEqual(r.execute_command("ZSCORE", "z", "a"), 1.5)
            self.assertIsNone(r.execute_command("ZSCORE", "z", "zz"))
            self.assertIsNone(r.execute_command("ZSCORE", "missing", "a"))
            self.assertEqual(
                r.execute_command("ZMSCORE", "z", "a", "zz", "c"),
                [1.5, None, 3.0],
            )
            self.assertEqual(r.execute_command("TYPE", "z"), b"zset")
            self.assertEqual(r.zadd("z2", {"m": 2}), 1)
            self.assertEqual(r.zscore("z2", "m"), 2.0)

    def test_zadd_nx_xx(self):
        with RedisTestServer() as srv:
            r = srv.client()
            r.execute_command("ZADD", "z", 1, "a")
            self.assertEqual(r.execute_command("ZADD", "z", "NX", 5, "a", 2, "b"), 1)
            self.assertEqual(r.execute_command("ZSCORE", "z", "a"), 1.0)
            self.assertEqual(r.execute_command("ZADD", "z", "XX", 9, "a", 7, "c"), 0)
            self.assertEqual(r.execute_command("ZSCORE", "z", "a"), 9.0)
            self.assertIsNone(r.execute_command("ZSCORE", "z", "c"))
            self.assertEqual(r.execute_command("ZADD", "absent", "XX", 1, "m"), 0)
            self.assertEqual(r.execute_command("EXISTS", "absent"), 0)

    def test_zadd_gt_lt(self):
        with RedisTestServer() as srv:
            r = srv.client()
            r.execute_command("ZADD", "g", 5, "a")
            self.assertEqual(r.execute_command("ZADD", "g", "GT", 3, "a"), 0)
            self.assertEqual(r.execute_command("ZSCORE", "g", "a"), 5.0)
            self.assertEqual(r.execute_command("ZADD", "g", "GT", 8, "a"), 0)
            self.assertEqual(r.execute_command("ZSCORE", "g", "a"), 8.0)
            self.assertEqual(r.execute_command("ZADD", "g", "LT", 9, "a"), 0)
            self.assertEqual(r.execute_command("ZSCORE", "g", "a"), 8.0)
            self.assertEqual(r.execute_command("ZADD", "g", "LT", 2, "a"), 0)
            self.assertEqual(r.execute_command("ZSCORE", "g", "a"), 2.0)
            self.assertEqual(r.execute_command("ZADD", "g", "GT", 1, "new"), 1)

    def test_zadd_ch(self):
        with RedisTestServer() as srv:
            r = srv.client()
            self.assertEqual(r.execute_command("ZADD", "c", 1, "a"), 1)
            self.assertEqual(r.execute_command("ZADD", "c", "CH", 2, "a", 3, "b"), 2)
            self.assertEqual(r.execute_command("ZADD", "c", "CH", 2, "a"), 0)
            self.assertEqual(r.execute_command("ZADD", "c", "CH", "XX", 4, "a"), 1)

    def test_zadd_incr(self):
        with RedisTestServer() as srv:
            r = srv.client()
            self.assertEqual(r.execute_command("ZADD", "i", "INCR", 5, "a"), 5)
            self.assertEqual(r.zadd("i", {"a": 2.5}, incr=True), 7.5)
            self.assertIsNone(r.execute_command("ZADD", "i", "NX", "INCR", 1, "a"))
            self.assertIsNone(r.execute_command("ZADD", "i", "XX", "INCR", 1, "miss"))
            self.assertEqual(r.zadd("i", {"a": 1}, xx=True, incr=True), 8.5)
            self.assertEqual(r.execute_command("ZSCORE", "i", "a"), 8.5)
            with self.assertRaises(redis.ResponseError) as ctx:
                r.execute_command("ZADD", "i", "INCR", 1, "a", 2, "b")
            self.assertIn("INCR", str(ctx.exception))

    def test_zrange(self):
        with RedisTestServer() as srv:
            r = srv.client()
            r.zadd("z", {"a": 1, "b": 2, "c": 3, "d": 4})
            self.assertEqual(r.execute_command("ZRANGE", "z", 0, -1), [b"a", b"b", b"c", b"d"])
            self.assertEqual(r.zrange("z", 0, -1), [b"a", b"b", b"c", b"d"])
            self.assertEqual(r.execute_command("ZRANGE", "z", -2, -1), [b"c", b"d"])
            self.assertEqual(r.execute_command("ZRANGE", "z", 5, 10), [])
            self.assertEqual(
                r.execute_command("ZRANGE", "z", 0, -1, "REV"), [b"d", b"c", b"b", b"a"]
            )
            self.assertEqual(
                r.execute_command("ZRANGE", "z", 0, 1, "WITHSCORES"),
                [b"a", b"1", b"b", b"2"],
            )
            self.assertEqual(
                r.execute_command("ZRANGE", "z", 0, 1, "REV", "WITHSCORES"),
                [b"d", b"4", b"c", b"3"],
            )
            self.assertEqual(
                r.execute_command("ZREVRANGE", "z", 0, 1), [b"d", b"c"]
            )
            self.assertEqual(
                r.execute_command("ZREVRANGE", "z", 0, -1, "WITHSCORES"),
                [b"d", b"4", b"c", b"3", b"b", b"2", b"a", b"1"],
            )
            # 真实 Redis 的 LIMIT 只允许配合 BYSCORE/BYLEX，索引形式报错
            with self.assertRaises(redis.ResponseError) as ctx:
                r.execute_command("ZRANGE", "z", 0, -1, "LIMIT", 1, 2)
            self.assertEqual(
                "syntax error, LIMIT is only supported in combination with "
                "either BYSCORE or BYLEX",
                str(ctx.exception),
            )

    def test_zrange_byscore(self):
        with RedisTestServer() as srv:
            r = srv.client()
            r.execute_command("ZADD", "s", 1, "a", 2, "b", 2, "b2", 3, "c")
            self.assertEqual(
                r.execute_command("ZRANGE", "s", 1, 2, "BYSCORE"),
                [b"a", b"b", b"b2"],
            )
            self.assertEqual(
                r.execute_command("ZRANGE", "s", "(1", 2, "BYSCORE"),
                [b"b", b"b2"],
            )
            self.assertEqual(
                r.execute_command("ZRANGE", "s", "-inf", "+inf", "BYSCORE"),
                [b"a", b"b", b"b2", b"c"],
            )
            self.assertEqual(
                r.execute_command("ZRANGE", "s", "(1", "(3", "BYSCORE"),
                [b"b", b"b2"],
            )
            # REV：参数顺序是 max 在前、min 在后
            self.assertEqual(
                r.execute_command("ZRANGE", "s", 3, 2, "BYSCORE", "REV"),
                [b"c", b"b2", b"b"],
            )
            self.assertEqual(
                r.execute_command("ZRANGE", "s", "(3", "(1", "BYSCORE", "REV"),
                [b"b2", b"b"],
            )
            self.assertEqual(
                r.execute_command("ZRANGE", "s", "(1", "(3", "BYSCORE", "REV"),
                [],
            )
            self.assertEqual(
                r.execute_command(
                    "ZRANGE", "s", "-inf", "+inf", "BYSCORE", "LIMIT", 1, 2,
                    "WITHSCORES",
                ),
                [b"b", b"2", b"b2", b"2"],
            )
            self.assertEqual(
                r.execute_command(
                    "ZRANGE", "s", "+inf", "-inf", "BYSCORE", "REV",
                    "LIMIT", 1, 2,
                ),
                [b"b2", b"b"],
            )
            self.assertEqual(
                r.execute_command(
                    "ZRANGE", "s", "-inf", "+inf", "BYSCORE", "LIMIT", 0, 0
                ),
                [],
            )
            # offset 为负：真实 Redis 返回空；count 为负：不限制条数
            self.assertEqual(
                r.execute_command(
                    "ZRANGE", "s", "-inf", "+inf", "BYSCORE", "LIMIT", -1, 2
                ),
                [],
            )
            self.assertEqual(
                r.execute_command(
                    "ZRANGE", "s", "-inf", "+inf", "BYSCORE", "LIMIT", 0, -1
                ),
                [b"a", b"b", b"b2", b"c"],
            )
            self.assertEqual(
                r.execute_command("ZRANGE", "missing", "-inf", "+inf", "BYSCORE"),
                [],
            )
            r3 = srv.client(protocol=3)
            self.assertEqual(
                r3.execute_command(
                    "ZRANGE", "s", "-inf", "+inf", "BYSCORE", "WITHSCORES"
                ),
                [[b"a", 1.0], [b"b", 2.0], [b"b2", 2.0], [b"c", 3.0]],
            )

    def test_zrange_bylex(self):
        with RedisTestServer() as srv:
            r = srv.client()
            r.execute_command("ZADD", "lex", 0, "a", 0, "b", 0, "c", 0, "d", 0, "e")
            self.assertEqual(
                r.execute_command("ZRANGE", "lex", "-", "+", "BYLEX"),
                [b"a", b"b", b"c", b"d", b"e"],
            )
            self.assertEqual(
                r.execute_command("ZRANGE", "lex", "[b", "[d", "BYLEX"),
                [b"b", b"c", b"d"],
            )
            self.assertEqual(
                r.execute_command("ZRANGE", "lex", "(b", "(d", "BYLEX"),
                [b"c"],
            )
            self.assertEqual(
                r.execute_command("ZRANGE", "lex", "[b", "+", "BYLEX"),
                [b"b", b"c", b"d", b"e"],
            )
            self.assertEqual(
                r.execute_command("ZRANGE", "lex", "-", "(c", "BYLEX"),
                [b"a", b"b"],
            )
            # REV：参数顺序是 max 在前、min 在后
            self.assertEqual(
                r.execute_command("ZRANGE", "lex", "+", "-", "BYLEX", "REV"),
                [b"e", b"d", b"c", b"b", b"a"],
            )
            self.assertEqual(
                r.execute_command("ZRANGE", "lex", "[d", "[b", "BYLEX", "REV"),
                [b"d", b"c", b"b"],
            )
            self.assertEqual(
                r.execute_command("ZRANGE", "lex", "[b", "[d", "BYLEX", "REV"),
                [],
            )
            self.assertEqual(
                r.execute_command(
                    "ZRANGE", "lex", "+", "-", "BYLEX", "REV", "LIMIT", 1, 2
                ),
                [b"d", b"c"],
            )
            self.assertEqual(
                r.execute_command(
                    "ZRANGE", "lex", "[b", "[d", "BYLEX", "LIMIT", 1, -1
                ),
                [b"c", b"d"],
            )
            # `[` / `(` 后为空串也是合法边界
            self.assertEqual(
                r.execute_command("ZRANGE", "lex", "[", "+", "BYLEX"),
                [b"a", b"b", b"c", b"d", b"e"],
            )
            self.assertEqual(
                r.execute_command("ZRANGE", "lex", "(", "+", "BYLEX"),
                [b"a", b"b", b"c", b"d", b"e"],
            )
            self.assertEqual(
                r.execute_command("ZRANGE", "missing", "-", "+", "BYLEX"), []
            )
            # 同分成员按字节序比较（大写在小写之前）
            r.execute_command("ZADD", "bytes", 0, "a", 0, "B", 0, "b")
            self.assertEqual(
                r.execute_command("ZRANGE", "bytes", "-", "+", "BYLEX"),
                [b"B", b"a", b"b"],
            )

    def test_zrange_bylex_cross_score(self):
        with RedisTestServer() as srv:
            r = srv.client()
            r.execute_command("ZADD", "mix", 2, "a", 1, "b", 3, "c", 1, "d")
            # 真实 Redis 文档：BYLEX 只在所有成员同分时有定义，跨分值结果未定义。
            # 本实现确定性地按成员字节序过滤，再按 (score, member) 升/降序返回。
            self.assertEqual(
                r.execute_command("ZRANGE", "mix", "[b", "[d", "BYLEX"),
                [b"b", b"d", b"c"],
            )
            self.assertEqual(
                r.execute_command("ZRANGE", "mix", "[d", "[b", "BYLEX", "REV"),
                [b"c", b"d", b"b"],
            )

    def test_zrange_mode_errors(self):
        with RedisTestServer() as srv:
            r = srv.client()
            r.execute_command("ZADD", "z", 1, "a", 2, "b")
            cases = (
                (("ZRANGE", "z", 0, -1, "BYSCORE", "BYLEX"), "syntax error"),
                (("ZRANGE", "z", 0, -1, "BYLEX", "BYSCORE"), "syntax error"),
                (("ZRANGE", "z", 0, -1, "BYSCORE", "BYSCORE"), "syntax error"),
                (("ZRANGE", "z", 0, -1, "REV", "REV"), "syntax error"),
                (("ZRANGE", "z", 0, -1, "BYSCORE", "LIMIT", 1), "syntax error"),
                (
                    ("ZRANGE", "z", 0, -1, "LIMIT", 1, 2),
                    "syntax error, LIMIT is only supported in combination with "
                    "either BYSCORE or BYLEX",
                ),
                (
                    ("ZRANGE", "z", 0, -1, "BYLEX", "WITHSCORES"),
                    "syntax error, WITHSCORES not supported in combination with BYLEX",
                ),
                (
                    ("ZRANGE", "z", 0, -1, "WITHSCORES", "BYLEX"),
                    "syntax error, WITHSCORES not supported in combination with BYLEX",
                ),
                (
                    ("ZRANGE", "z", "bad", 2, "BYSCORE"),
                    "min or max is not a float",
                ),
                (
                    ("ZRANGE", "z", 0, 10, "BYLEX"),
                    "min or max not valid string range item",
                ),
                (
                    ("ZRANGE", "z", "x", "[b", "BYLEX"),
                    "min or max not valid string range item",
                ),
                (
                    ("ZRANGE", "z", 0, -1, "BYSCORE", "LIMIT", "x", 2),
                    "value is not an integer or out of range",
                ),
                (
                    ("ZRANGE", "missing", "bad", 2, "BYSCORE"),
                    "min or max is not a float",
                ),
            )
            for argv, message in cases:
                with self.subTest(argv=argv):
                    with self.assertRaises(redis.ResponseError) as ctx:
                        r.execute_command(*argv)
                    self.assertEqual(message, str(ctx.exception))
            r.sadd("plain", "x")
            for argv in (
                ("ZRANGE", "plain", 0, 1, "BYSCORE"),
                ("ZRANGE", "plain", "-", "+", "BYLEX"),
            ):
                with self.assertRaises(redis.ResponseError) as ctx:
                    r.execute_command(*argv)
                self.assertIn("WRONGTYPE", str(ctx.exception))

    def test_zrangebyscore_and_count(self):
        with RedisTestServer() as srv:
            r = srv.client()
            r.execute_command("ZADD", "s", 1, "a", 2, "b", 2, "b2", 3, "c")
            self.assertEqual(
                r.execute_command("ZRANGEBYSCORE", "s", "-inf", "+inf"),
                [b"a", b"b", b"b2", b"c"],
            )
            self.assertEqual(
                r.execute_command("ZRANGEBYSCORE", "s", "(1", 3), [b"b", b"b2", b"c"]
            )
            self.assertEqual(
                r.execute_command("ZRANGEBYSCORE", "s", "(1", "(3"), [b"b", b"b2"]
            )
            self.assertEqual(
                r.execute_command("ZRANGEBYSCORE", "s", 2, 2), [b"b", b"b2"]
            )
            self.assertEqual(
                r.execute_command("ZRANGEBYSCORE", "s", "-inf", "+inf", "LIMIT", 1, 2),
                [b"b", b"b2"],
            )
            self.assertEqual(
                r.execute_command("ZRANGEBYSCORE", "s", "-inf", "+inf", "WITHSCORES"),
                [b"a", b"1", b"b", b"2", b"b2", b"2", b"c", b"3"],
            )
            self.assertEqual(r.execute_command("ZCOUNT", "s", "-inf", "+inf"), 4)
            self.assertEqual(r.execute_command("ZCOUNT", "s", "(1", 2), 2)
            self.assertEqual(r.execute_command("ZCOUNT", "s", "(2", "(3"), 0)
            # LIMIT offset 为负时与真实 Redis 一致返回空
            self.assertEqual(
                r.execute_command("ZRANGEBYSCORE", "s", "-inf", "+inf", "LIMIT", -1, 2),
                [],
            )
            self.assertEqual(
                r.execute_command("ZREVRANGEBYSCORE", "s", 3, 2), [b"c", b"b2", b"b"]
            )
            self.assertEqual(
                r.execute_command(
                    "ZREVRANGEBYSCORE", "s", "(3", "(1", "WITHSCORES", "LIMIT", 0, 2
                ),
                [b"b2", b"2", b"b", b"2"],
            )
            with self.assertRaises(redis.ResponseError) as ctx:
                r.execute_command("ZRANGEBYSCORE", "s", "bad", 1)
            self.assertIn("min or max is not a float", str(ctx.exception))

    def test_zrank_revrank(self):
        with RedisTestServer() as srv:
            r = srv.client()
            r.execute_command("ZADD", "s", 1, "a", 2, "b", 3, "c")
            self.assertEqual(r.execute_command("ZRANK", "s", "b"), 1)
            self.assertEqual(r.execute_command("ZRANK", "s", "b", "WITHSCORE"), [1, b"2"])
            self.assertEqual(r.execute_command("ZREVRANK", "s", "b"), 1)
            self.assertEqual(r.execute_command("ZREVRANK", "s", "a", "WITHSCORE"), [2, b"1"])
            self.assertIsNone(r.execute_command("ZRANK", "s", "zz"))
            self.assertIsNone(r.execute_command("ZREVRANK", "s", "zz", "WITHSCORE"))
            with self.assertRaises(redis.ResponseError):
                r.execute_command("ZRANK", "s", "b", "BOGUS")

    def test_zincrby(self):
        with RedisTestServer() as srv:
            r = srv.client()
            r.execute_command("ZADD", "z", 1, "a")
            self.assertEqual(r.execute_command("ZINCRBY", "z", 2.5, "a"), 3.5)
            self.assertEqual(r.execute_command("ZINCRBY", "z", -1, "new"), -1.0)
            self.assertEqual(r.execute_command("ZSCORE", "z", "a"), 3.5)
            self.assertEqual(r.execute_command("ZSCORE", "z", "new"), -1.0)
            with self.assertRaises(redis.ResponseError):
                r.execute_command("ZINCRBY", "z", "abc", "a")

    def test_zrem_and_range_removal(self):
        with RedisTestServer() as srv:
            r = srv.client()
            r.execute_command("ZADD", "z", 1, "a", 2, "b", 3, "c")
            self.assertEqual(r.execute_command("ZREM", "z", "a", "zz"), 1)
            self.assertEqual(r.execute_command("ZREM", "missing", "a"), 0)
            self.assertEqual(r.execute_command("ZREMRANGEBYRANK", "z", 0, 0), 1)
            self.assertEqual(r.execute_command("ZRANGE", "z", 0, -1), [b"c"])
            r.execute_command("ZADD", "r", 1, "a", 2, "b", 3, "c", 4, "d")
            self.assertEqual(r.execute_command("ZREMRANGEBYSCORE", "r", "(1", 3), 2)
            self.assertEqual(r.execute_command("ZRANGE", "r", 0, -1), [b"a", b"d"])
            self.assertEqual(r.execute_command("ZREMRANGEBYSCORE", "r", "-inf", "+inf"), 2)
            self.assertEqual(r.execute_command("EXISTS", "r"), 0)

    def test_zpopmin_zpopmax(self):
        with RedisTestServer() as srv:
            # 显式 RESP2：redis-py 默认（protocol=None）按 RESP3 的嵌套形状解析
            # ZPOPMIN/ZPOPMAX 带 count 的回复，会把本服务的扁平数组截成一对。
            r = srv.client(protocol=2)
            r.execute_command("ZADD", "p", 1, "a", 2, "b", 3, "c")
            self.assertEqual(r.execute_command("ZPOPMIN", "p"), [(b"a", 1.0)])
            self.assertEqual(
                r.execute_command("ZPOPMAX", "p", 2), [(b"c", 3.0), (b"b", 2.0)]
            )
            self.assertEqual(r.execute_command("ZPOPMIN", "p"), [])
            self.assertEqual(r.execute_command("ZPOPMIN", "missing"), [])
            with self.assertRaises(redis.ResponseError) as ctx:
                r.execute_command("ZPOPMAX", "p", -1)
            self.assertIn("must be positive", str(ctx.exception))

    def test_zrandmember(self):
        with RedisTestServer() as srv:
            r = srv.client()
            r.zadd("p", {"a": 1, "b": 2, "c": 3})
            single = r.execute_command("ZRANDMEMBER", "p")
            self.assertIn(single, (b"a", b"b", b"c"))
            self.assertIsNone(r.execute_command("ZRANDMEMBER", "missing"))
            picked = r.execute_command("ZRANDMEMBER", "p", 2)
            self.assertEqual(len(picked), 2)
            self.assertEqual(len(set(picked)), 2)
            self.assertTrue(set(picked) <= {b"a", b"b", b"c"})
            repeated = r.execute_command("ZRANDMEMBER", "p", -5, "WITHSCORES")
            self.assertEqual(len(repeated), 10)
            self.assertTrue(set(repeated[0::2]) <= {b"a", b"b", b"c"})
            self.assertEqual(r.execute_command("ZRANDMEMBER", "missing", 3), [])

    def test_zscan(self):
        with RedisTestServer() as srv:
            r = srv.client()
            r.zadd("z", {"a": 1, "b": 2, "c": 3, "d": 4, "e": 5})
            cursor = 0
            seen: list[tuple] = []
            while True:
                cursor, batch = r.execute_command("ZSCAN", "z", cursor, "COUNT", 2)
                self.assertIsInstance(cursor, int)
                seen.extend(batch)
                if cursor == 0:
                    break
            self.assertEqual(
                seen,
                [(b"a", 1.0), (b"b", 2.0), (b"c", 3.0), (b"d", 4.0), (b"e", 5.0)],
            )
            self.assertEqual(
                r.execute_command("ZSCAN", "z", 0, "MATCH", "c*", "COUNT", 100),
                (0, [(b"c", 3.0)]),
            )
            with self.assertRaises(redis.ResponseError):
                r.execute_command("ZSCAN", "z", 0, "COUNT", "x")

    def test_errors(self):
        with RedisTestServer() as srv:
            r = srv.client()
            r.sadd("plain", "x")
            for argv in (("ZADD", "plain", 1, "a"), ("ZSCORE", "plain", "a"),
                         ("ZRANGE", "plain", 0, -1)):
                with self.assertRaises(redis.ResponseError) as ctx:
                    r.execute_command(*argv)
                self.assertIn("WRONGTYPE", str(ctx.exception))
            with self.assertRaises(redis.ResponseError) as ctx:
                r.execute_command("ZADD", "z", "abc", "a")
            self.assertIn("not a valid float", str(ctx.exception))
            with self.assertRaises(redis.ResponseError) as ctx:
                r.execute_command("ZADD", "z", "NX", "XX", 1, "a")
            self.assertIn("not compatible", str(ctx.exception))
            with self.assertRaises(redis.ResponseError):
                r.execute_command("ZADD", "z", "GT", "LT", 1, "a")
            with self.assertRaises(redis.ResponseError):
                r.execute_command("ZADD", "z", 1)
            with self.assertRaises(redis.ResponseError):
                r.execute_command("ZPOPMIN", "z", 1, 2)

    def test_protocol3(self):
        with RedisTestServer() as srv:
            r = srv.client(protocol=3)
            self.assertEqual(r.execute_command("ZADD", "z", 1, "a", 2, "b"), 2)
            self.assertEqual(r.execute_command("ZRANGE", "z", 0, -1), [b"a", b"b"])
            self.assertEqual(
                r.execute_command("ZRANGE", "z", 0, -1, "WITHSCORES"),
                [[b"a", 1.0], [b"b", 2.0]],
            )
            self.assertEqual(r.execute_command("ZSCORE", "z", "a"), 1.0)
            self.assertEqual(r.execute_command("ZRANK", "z", "b"), 1)
            # 不带 count 时真实 Redis 的 ZPOPMIN 回复是扁平 [member, score]
            self.assertEqual(r.execute_command("ZPOPMIN", "z"), [b"a", 1.0])
            self.assertEqual(r.execute_command("ZSCAN", "z", 0), (0, [(b"b", 2.0)]))


if __name__ == "__main__":
    unittest.main()
