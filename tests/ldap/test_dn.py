"""DN 解析/规范化/转义/父 DN 推导的单元用例。"""
from __future__ import annotations

import unittest

from server.ldap.dn import DNError, canonical_dn, format_dn, parent_dn, parse_dn


class ParseDnTests(unittest.TestCase):
    def test_simple(self):
        rdns = parse_dn("cn=Alice,ou=people,dc=example,dc=com")
        self.assertEqual([r[0] for r in rdns],
                         [("cn", "Alice"), ("ou", "people"), ("dc", "example"),
                          ("dc", "com")])

    def test_spaces_after_separators_ignored(self):
        rdns = parse_dn("cn=Alice, dc=Example, dc=Com")
        self.assertEqual(format_dn(rdns), "cn=Alice,dc=Example,dc=Com")

    def test_multi_valued_rdn(self):
        rdns = parse_dn("cn=Alice+uid=alice,dc=example,dc=com")
        self.assertEqual(len(rdns), 3)
        self.assertEqual(rdns[0], [("cn", "Alice"), ("uid", "alice")])

    def test_escaped_comma_plus_equals_backslash(self):
        rdns = parse_dn("cn=Smith\\, John+uid=a\\+b\\=c\\\\d,dc=example,dc=com")
        self.assertEqual(rdns[0][0], ("cn", "Smith, John"))
        self.assertEqual(rdns[0][1], ("uid", "a+b=c\\d"))

    def test_hex_escapes(self):
        rdns = parse_dn("cn=Lu\\C4\\8Di\\C4\\87,dc=example")
        self.assertEqual(rdns[0][0][1], "Lučić")

    def test_leading_and_trailing_space_escaped_value(self):
        rdns = parse_dn("cn=\\ leading\\ ,dc=example")
        self.assertEqual(rdns[0][0][1], " leading ")

    def test_empty_value_allowed(self):
        rdns = parse_dn("cn=,dc=example")
        self.assertEqual(rdns[0], [("cn", "")])

    def test_root_dse_empty_dn(self):
        self.assertEqual(parse_dn(""), [])

    def test_empty_rdn_component_in_the_middle_rejected(self):
        for bad in ("cn=a,,dc=b", "cn=a,", ",cn=a", ","):
            with self.assertRaises(DNError, msg=bad):
                parse_dn(bad)

    def test_missing_equals_rejected(self):
        for bad in ("cn", "cn=a,dc", "not-a-dn"):
            with self.assertRaises(DNError, msg=bad):
                parse_dn(bad)

    def test_empty_attribute_type_rejected(self):
        for bad in ("=value", "cn=a,=b", "cn=a,+=b"):
            with self.assertRaises(DNError, msg=bad):
                parse_dn(bad)

    def test_invalid_attribute_type_rejected(self):
        for bad in ("c n=a", "cn$=a", "1abc=a", "-cn=a", "c_n=a"):
            with self.assertRaises(DNError, msg=bad):
                parse_dn(bad)

    def test_numeric_oid_attribute_allowed(self):
        rdns = parse_dn("2.5.4.3=Alice,dc=example")
        self.assertEqual(rdns[0][0], ("2.5.4.3", "Alice"))

    def test_trailing_backslash_rejected(self):
        with self.assertRaises(DNError):
            parse_dn("cn=abc\\")

    def test_bad_hex_escape_rejected(self):
        with self.assertRaises(DNError):
            parse_dn("cn=\\G1")

    def test_trailing_plus_or_incomplete_component_rejected(self):
        for bad in ("cn=a+", "cn=a+uid"):
            with self.assertRaises(DNError, msg=bad):
                parse_dn(bad)


class CanonicalTests(unittest.TestCase):
    def test_attr_and_value_case_insensitive(self):
        self.assertEqual(canonical_dn("CN=Alice,DC=Example,DC=Com"),
                         canonical_dn("cn=alice,dc=example,dc=com"))

    def test_whitespace_after_comma_irrelevant(self):
        self.assertEqual(canonical_dn("cn=Alice, dc=example"),
                         canonical_dn("cn=ALICE,dc=EXAMPLE"))

    def test_multi_valued_rdn_order_insensitive(self):
        self.assertEqual(canonical_dn("cn=Alice+uid=alice,dc=example"),
                         canonical_dn("uid=ALICE+cn=alice,dc=example"))

    def test_rdn_order_matters(self):
        self.assertNotEqual(canonical_dn("cn=a,ou=b,dc=c"),
                            canonical_dn("ou=b,cn=a,dc=c"))

    def test_escaped_comma_equivalent_to_raw_value(self):
        self.assertEqual(canonical_dn("cn=Smith\\, John,dc=example"),
                         canonical_dn("cn=smith\\, john,dc=EXAMPLE"))

    def test_unicode_casefold(self):
        self.assertEqual(canonical_dn("cn=Lu\\C4\\8Di\\C4\\87"),
                         canonical_dn("cn=lučić"))

    def test_format_roundtrip_escapes_special_chars(self):
        rdns = parse_dn("cn=Smith\\, John+uid=a\\+b,dc=example")
        text = format_dn(rdns)
        self.assertEqual(text, "cn=Smith\\, John+uid=a\\+b,dc=example")
        self.assertEqual(format_dn(parse_dn(text)), text)

    def test_format_escapes_leading_hash_and_space(self):
        rdns = parse_dn("cn=\\#hash\\ ,dc=example")
        text = format_dn(rdns)
        self.assertEqual(parse_dn(text)[0][0][1], "#hash ")


class ParentTests(unittest.TestCase):
    def test_parent_of_leaf(self):
        self.assertEqual(parent_dn("CN=Alice,OU=People,DC=Example,DC=Com"),
                         canonical_dn("ou=people,dc=example,dc=com"))

    def test_parent_of_one_rdn_is_empty(self):
        self.assertEqual(parent_dn("dc=com"), "")

    def test_parent_of_empty_is_none(self):
        self.assertEqual(parent_dn(""), None)

    def test_invalid_dn_raises(self):
        with self.assertRaises(DNError):
            parent_dn("bad-dn")


if __name__ == "__main__":
    unittest.main()
