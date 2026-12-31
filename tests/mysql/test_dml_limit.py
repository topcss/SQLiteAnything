"""UPDATE / DELETE ... ORDER BY / LIMIT：改写、语义、错误与两个版本。"""
from __future__ import annotations

import sqlite3
import unittest

from server.mysql.sql import MySQLError, Session
from tests.mysql.helper import MyServer, QueryError


class _DmlLimitCases:
    """同一套用例在 5.7 和 8.0 两个服务上各跑一遍。"""

    VERSION = "8.0"

    def setUp(self) -> None:
        self.server = MyServer(version=self.VERSION)
        self.client = self.server.connect(database="demo")
        self.client.query(
            "CREATE TABLE items(id INT AUTO_INCREMENT PRIMARY KEY, "
            "name VARCHAR(32), score INT)")
        self.client.query(
            "INSERT INTO items(name, score) VALUES "
            "('a', 10),('b', 20),('c', 30),('d', 40),('e', 50)")

    def tearDown(self) -> None:
        self.client.close()
        self.server.stop()

    def _scores(self) -> list[int]:
        rows = self.client.query("SELECT score FROM items ORDER BY id").rows
        return [int(row[0]) for row in rows]

    def _error_code(self, sql: str) -> int:
        with self.assertRaises(QueryError) as caught:
            self.client.query(sql)
        return caught.exception.code

    # ------------------------------------------------------------ UPDATE

    def test_update_limit_basic(self) -> None:
        result = self.client.query("UPDATE items SET score=0 LIMIT 2")
        self.assertEqual(result.affected, 2)
        self.assertEqual(self.client.query("SELECT COUNT(*) FROM items").rows,
                         [["5"]])
        self.assertEqual(self._scores().count(0), 2)

    def test_update_limit_with_where(self) -> None:
        result = self.client.query(
            "UPDATE items SET score=99 WHERE score >= 30 LIMIT 2")
        self.assertEqual(result.affected, 2)
        scores = self._scores()
        self.assertEqual(scores.count(99), 2)
        # 3 行匹配，只改了 2 行；未改的那行仍是原值 30/40/50 之一
        self.assertEqual(len([s for s in scores if s in (30, 40, 50)]), 1)

    def test_update_limit_order_by(self) -> None:
        result = self.client.query(
            "UPDATE items SET score=score+100 ORDER BY score DESC LIMIT 2")
        self.assertEqual(result.affected, 2)
        self.assertEqual(sorted(self._scores()), [10, 20, 30, 140, 150])

    def test_update_limit_larger_than_matched(self) -> None:
        result = self.client.query(
            "UPDATE items SET score=0 WHERE score >= 30 LIMIT 100")
        self.assertEqual(result.affected, 3)
        self.assertEqual(sorted(self._scores()), [0, 0, 0, 10, 20])

    def test_update_limit_zero(self) -> None:
        result = self.client.query("UPDATE items SET score=0 LIMIT 0")
        self.assertEqual(result.affected, 0)
        self.assertEqual(self._scores(), [10, 20, 30, 40, 50])

    def test_update_affected_rows_matches_unchanged_values(self) -> None:
        # 本项目既定约定：无变化的 UPDATE 也返回匹配行数
        result = self.client.query(
            "UPDATE items SET score=score WHERE id <= 3 LIMIT 2")
        self.assertEqual(result.affected, 2)

    def test_update_alias_order_limit(self) -> None:
        result = self.client.query(
            "UPDATE items AS it SET score=0 ORDER BY it.score DESC LIMIT 1")
        self.assertEqual(result.affected, 1)
        self.assertEqual(sorted(self._scores()), [0, 10, 20, 30, 40])

    def test_update_modifiers(self) -> None:
        result = self.client.query(
            "UPDATE LOW_PRIORITY IGNORE items SET score=7 WHERE score=50 LIMIT 1")
        self.assertEqual(result.affected, 1)
        self.assertEqual(self._scores(), [10, 20, 30, 40, 7])

    def test_update_quoted_identifiers_and_shadowed_rowid(self) -> None:
        self.client.query(
            "CREATE TABLE `order` (`rowid` INT, `value` INT)")
        self.client.query(
            "INSERT INTO `order`(`rowid`, `value`) VALUES (5, 50),(6, 10),(7, 30)")
        result = self.client.query(
            "UPDATE `order` SET `value`=99 ORDER BY `value` DESC LIMIT 1")
        self.assertEqual(result.affected, 1)
        rows = self.client.query(
            "SELECT `rowid`, `value` FROM `order` ORDER BY `rowid`").rows
        self.assertEqual(rows, [["5", "99"], ["6", "10"], ["7", "30"]])
        result = self.client.query(
            "DELETE FROM `order` ORDER BY `value` ASC LIMIT 1")
        self.assertEqual(result.affected, 1)
        rows = self.client.query(
            "SELECT `rowid` FROM `order` ORDER BY `rowid`").rows
        self.assertEqual(rows, [["5"], ["7"]])

    # ------------------------------------------------------------ DELETE

    def test_delete_limit_basic(self) -> None:
        result = self.client.query("DELETE FROM items LIMIT 2")
        self.assertEqual(result.affected, 2)
        self.assertEqual(self.client.query("SELECT COUNT(*) FROM items").rows,
                         [["3"]])

    def test_delete_limit_with_where(self) -> None:
        result = self.client.query(
            "DELETE FROM items WHERE score >= 30 LIMIT 1")
        self.assertEqual(result.affected, 1)
        scores = self._scores()
        self.assertEqual(len(scores), 4)
        self.assertEqual(len([s for s in scores if s >= 30]), 2)

    def test_delete_limit_order_by(self) -> None:
        result = self.client.query(
            "DELETE FROM items ORDER BY score DESC LIMIT 2")
        self.assertEqual(result.affected, 2)
        self.assertEqual(self._scores(), [10, 20, 30])

    def test_delete_limit_larger_than_matched(self) -> None:
        result = self.client.query(
            "DELETE FROM items WHERE score >= 30 LIMIT 50")
        self.assertEqual(result.affected, 3)
        self.assertEqual(self._scores(), [10, 20])

    def test_delete_limit_zero(self) -> None:
        result = self.client.query("DELETE FROM items LIMIT 0")
        self.assertEqual(result.affected, 0)
        self.assertEqual(len(self._scores()), 5)

    def test_delete_modifiers(self) -> None:
        result = self.client.query(
            "DELETE LOW_PRIORITY QUICK IGNORE FROM items WHERE score=10 LIMIT 1")
        self.assertEqual(result.affected, 1)
        self.assertEqual(self._scores(), [20, 30, 40, 50])

    # ------------------------------------------------------------ 非法 LIMIT

    def test_invalid_limit_update(self) -> None:
        for tail in ("2,3", "2, 3", "-1", "1.5", "'x'", "", "1 OFFSET 2"):
            code = self._error_code(
                f"UPDATE items SET score=0 LIMIT {tail}".rstrip())
            self.assertEqual(code, 1064, tail)
        self.assertEqual(self._scores(), [10, 20, 30, 40, 50])

    def test_invalid_limit_delete(self) -> None:
        for tail in ("2,3", "2, 3", "-1", "1.5", "'x'", "", "1 OFFSET 2"):
            code = self._error_code(
                f"DELETE FROM items LIMIT {tail}".rstrip())
            self.assertEqual(code, 1064, tail)
        self.assertEqual(len(self._scores()), 5)

    # ------------------------------------------------------------ 多表 / 预处理

    def test_multi_table_update_delete_rejected(self) -> None:
        self.client.query("CREATE TABLE other(id INT, tag INT)")
        self.client.query("INSERT INTO other VALUES (1, 1)")
        statements = [
            "UPDATE items JOIN other ON items.id=other.id SET items.score=0",
            "UPDATE items, other SET items.score=0",
            "DELETE items FROM items JOIN other ON items.id=other.id",
            "DELETE FROM items USING items JOIN other ON items.id=other.id",
        ]
        for sql in statements:
            self.assertEqual(self._error_code(sql), 1235, sql)
        self.assertEqual(self._scores(), [10, 20, 30, 40, 50])
        self.assertEqual(
            self.client.query("SELECT COUNT(*) FROM items").rows, [["5"]])

    def test_prepared_update_delete_limit(self) -> None:
        statement_id, params = self.client.prepare(
            "UPDATE items SET score=? WHERE score>=? ORDER BY score DESC LIMIT ?")
        self.assertEqual(params, 3)
        result = self.client.execute(statement_id, [95, 20, 2])
        self.assertEqual(result.affected, 2)
        self.assertEqual(sorted(self._scores()), [10, 20, 30, 95, 95])
        statement_id, params = self.client.prepare(
            "DELETE FROM items WHERE score>=? ORDER BY score ASC LIMIT ?")
        self.assertEqual(params, 2)
        result = self.client.execute(statement_id, [20, 2])
        self.assertEqual(result.affected, 2)
        self.assertEqual(len(self._scores()), 3)


class DmlLimit80Test(_DmlLimitCases, unittest.TestCase):
    VERSION = "8.0"

    def test_delete_alias_order_limit(self) -> None:
        result = self.client.query(
            "DELETE FROM items AS it WHERE it.score >= 20 "
            "ORDER BY it.score DESC LIMIT 1")
        self.assertEqual(result.affected, 1)
        self.assertEqual(self._scores(), [10, 20, 30, 40])


class DmlLimit57Test(_DmlLimitCases, unittest.TestCase):
    VERSION = "5.7"


class WithoutRowidTest(unittest.TestCase):
    def test_order_limit_rewrite_reports_unsupported(self) -> None:
        conn = sqlite3.connect(":memory:")
        try:
            conn.execute(
                "CREATE TABLE wr(id INTEGER PRIMARY KEY, v INT) WITHOUT ROWID")
            conn.execute("INSERT INTO wr VALUES (1, 10), (2, 20)")
            session = Session(conn, database="demo", user="root",
                              server_version="8.0.36", connection_id=9)
            for sql in ("DELETE FROM wr LIMIT 1",
                        "UPDATE wr SET v=0 ORDER BY v DESC LIMIT 1"):
                with self.assertRaises(MySQLError) as caught:
                    session.execute(sql)
                self.assertEqual(caught.exception.code, 1235, sql)
            self.assertEqual(
                conn.execute("SELECT COUNT(*) FROM wr").fetchone()[0], 2)
        finally:
            conn.close()


if __name__ == "__main__":  # pragma: no cover
    unittest.main()
