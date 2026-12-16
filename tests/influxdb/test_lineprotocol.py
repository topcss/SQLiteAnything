"""line protocol 解析用例：类型、转义、空 tag、精度、批量与坏行。"""
from __future__ import annotations

import unittest

from tests.influxdb.helper import InfluxTestServer  # noqa: F401  (导入即注入 ROOT)

from server.influxdb.errors import LineProtocolError
from server.influxdb.lineprotocol import (
    normalize_precision,
    parse_batch,
    parse_line,
)


class ParseLineTests(unittest.TestCase):
    def test_all_field_types(self):
        point = parse_line(
            'cpu,host=a,region=w usage=1.5,count=3i,ok=true,msg="hello",big=42u '
            "1465839830100400200")
        self.assertEqual(point.measurement, "cpu")
        self.assertEqual(point.tags, {"host": "a", "region": "w"})
        self.assertEqual(point.fields, {
            "usage": 1.5, "count": 3, "ok": True, "msg": "hello", "big": 42})
        self.assertEqual(point.time_ns, 1465839830100400200)

    def test_empty_tag_set(self):
        point = parse_line("mem usage=1.5 10")
        self.assertEqual(point.tags, {})
        self.assertEqual(point.fields, {"usage": 1.5})
        self.assertEqual(point.time_ns, 10)

    def test_bool_variants(self):
        for raw, expected in (("t", True), ("T", True), ("true", True),
                              ("True", True), ("TRUE", True), ("f", False),
                              ("F", False), ("false", False),
                              ("False", False), ("FALSE", False)):
            point = parse_line(f"m ok={raw} 1")
            self.assertIs(point.fields["ok"], expected, raw)

    def test_float_and_int_forms(self):
        point = parse_line("m a=-1.5,b=1e3,c=2.5e-2,d=7i,e=-9i 1")
        self.assertEqual(point.fields, {"a": -1.5, "b": 1000.0, "c": 0.025,
                                        "d": 7, "e": -9})
        self.assertIsInstance(point.fields["a"], float)
        self.assertIsInstance(point.fields["d"], int)

    def test_string_escapes(self):
        point = parse_line('m msg="a \\"quoted\\" b \\\\ c, d" 1')
        self.assertEqual(point.fields["msg"], 'a "quoted" b \\ c, d')

    def test_string_with_spaces_commas_and_equals(self):
        point = parse_line('m msg="hello world, a=b" 1465839830100400200')
        self.assertEqual(point.fields["msg"], "hello world, a=b")
        self.assertEqual(point.time_ns, 1465839830100400200)

    def test_escaped_measurement_tags_and_keys(self):
        point = parse_line(
            r"weather\,station,host\ name=server\ 1,loc=a\=b temp\ c=1.5,ok=2i 5")
        self.assertEqual(point.measurement, "weather,station")
        self.assertEqual(point.tags, {"host name": "server 1", "loc": "a=b"})
        self.assertEqual(point.fields, {"temp c": 1.5, "ok": 2})

    def test_escaped_comma_in_tag_value_keeps_single_tag(self):
        point = parse_line(r"m,city=New\,York value=1 5")
        self.assertEqual(point.tags, {"city": "New,York"})

    def test_multiple_escapes_in_row(self):
        point = parse_line(r"m,tags=a\,b\,c v=1 5")
        self.assertEqual(point.tags, {"tags": "a,b,c"})

    def test_backslash_before_ordinary_char_is_kept(self):
        point = parse_line(r"m,path=C:\temp\data v=1 5")
        self.assertEqual(point.tags["path"], r"C:\temp\data")

    def test_timestamp_omitted_uses_now(self):
        point = parse_line("m v=1", now_ns=1234567890123456789)
        self.assertEqual(point.time_ns, 1234567890123456789)

    def test_negative_timestamp(self):
        point = parse_line("m v=1 -1000000000")
        self.assertEqual(point.time_ns, -1000000000)

    def test_precision_conversion(self):
        for precision, expected in (
            ("ns", 1465839830),
            ("u", 1465839830000),
            ("ms", 1465839830000000),
            ("s", 1465839830000000000),
            ("m", 1465839830 * 60 * 10**9),
            ("h", 1465839830 * 3600 * 10**9),
        ):
            point = parse_line("m v=1 1465839830", precision=precision)
            self.assertEqual(point.time_ns, expected, precision)

    def test_precision_aliases(self):
        self.assertEqual(parse_line("m v=1 5", precision="n").time_ns, 5)
        self.assertEqual(parse_line("m v=1 5", precision="us").time_ns, 5000)

    def test_trailing_crlf_ignored(self):
        point = parse_line("m v=1 5\r\n")
        self.assertEqual(point.time_ns, 5)

    def test_duplicate_field_last_wins(self):
        point = parse_line("m v=1,v=2 5")
        self.assertEqual(point.fields["v"], 2.0)


class ParseLineErrorTests(unittest.TestCase):
    def assert_bad(self, line: str, fragment: str):
        with self.assertRaises(LineProtocolError) as ctx:
            parse_line(line)
        self.assertIn("unable to parse", ctx.exception.message)
        self.assertIn(line, ctx.exception.message)
        self.assertIn(fragment, ctx.exception.message)

    def test_missing_fields(self):
        self.assert_bad("cpu,host=a", "missing fields")

    def test_missing_measurement(self):
        self.assert_bad(" v=1 5", "missing measurement")
        self.assert_bad(",host=a v=1 5", "missing measurement")

    def test_missing_tag_value(self):
        self.assert_bad("m,host= v=1 5", "missing tag value")
        self.assert_bad("m,host v=1 5", "missing tag value")

    def test_missing_field_value(self):
        self.assert_bad("m usage= 5", "missing field value")
        self.assert_bad("m usage 5", "missing field value")

    def test_invalid_field_value(self):
        self.assert_bad("m ok=yes 5", "invalid field value")
        self.assert_bad("m v=nan 5", "invalid field value")
        self.assert_bad("m v=inf 5", "invalid field value")
        self.assert_bad("m v=1.2.3 5", "invalid field value")
        self.assert_bad("m v=12ii 5", "invalid number")
        self.assert_bad("m v=-1u 5", "invalid number")

    def test_unbalanced_string(self):
        self.assert_bad('m msg="abc 5', "unbalanced quotes")
        self.assert_bad('m msg="abc\\" 5', "unbalanced quotes")

    def test_bad_timestamp(self):
        self.assert_bad("m v=1 abc", "invalid timestamp")
        self.assert_bad("m v=1 1.5", "invalid timestamp")
        self.assert_bad("m v=1 5 6", "invalid timestamp")

    def test_empty_tag_key(self):
        self.assert_bad("m,=a v=1 5", "missing tag key")
        self.assert_bad("m,,a=b v=1 5", "missing tag key")


class BatchTests(unittest.TestCase):
    def test_blank_lines_skipped(self):
        text = "a v=1 1\n\n   \n\r\nb v=2 2\n"
        points, error = parse_batch(text)
        self.assertIsNone(error)
        self.assertEqual([p.measurement for p in points], ["a", "b"])

    def test_empty_body_is_zero_points(self):
        points, error = parse_batch("")
        self.assertEqual(points, [])
        self.assertIsNone(error)

    def test_stops_at_first_bad_line_and_returns_prefix(self):
        text = "a v=1 1\nbroken line here\nb v=2 2\n"
        points, error = parse_batch(text)
        self.assertEqual([p.measurement for p in points], ["a"])
        self.assertIsNotNone(error)
        self.assertIn("broken line here", error.message)

    def test_now_is_shared_across_batch(self):
        points, error = parse_batch("a v=1\nb v=2", now_ns=777)
        self.assertIsNone(error)
        self.assertEqual([p.time_ns for p in points], [777, 777])


class PrecisionTests(unittest.TestCase):
    def test_valid(self):
        for raw, expected in (("ns", "ns"), ("n", "ns"), ("u", "u"),
                              ("us", "u"), ("ms", "ms"), ("s", "s"),
                              ("m", "m"), ("h", "h"), ("MS", "ms")):
            self.assertEqual(normalize_precision(raw), expected, raw)
        self.assertEqual(normalize_precision(None), "ns")
        self.assertEqual(normalize_precision(""), "ns")

    def test_invalid(self):
        for raw in ("d", "w", "min", "ns2", "秒"):
            with self.assertRaises(ValueError):
                normalize_precision(raw)


if __name__ == "__main__":  # pragma: no cover
    unittest.main()
