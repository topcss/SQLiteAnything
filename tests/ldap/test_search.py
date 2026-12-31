"""SearchRequest：Root DSE、三种 scope、过滤器、属性选择、sizeLimit/typesOnly。"""
from __future__ import annotations

import unittest

from tests.ldap.helper import (
    INVALID_DN_SYNTAX, NO_SUCH_OBJECT, SIZE_LIMIT_EXCEEDED, SUCCESS,
    UNWILLING_TO_PERFORM, LdapTestServer, f_and, f_approx, f_eq, f_ge, f_le,
    f_not, f_or, f_present, f_sub,
)

BASE = "dc=example,dc=com"


class SearchTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls) -> None:
        cls.server = LdapTestServer()
        client = cls.server.client()
        client.bind("", "")
        entries = [
            ("dc=com", {"objectClass": ["top", "domain"], "dc": ["com"]}),
            (BASE, {"objectClass": ["top", "domain"], "dc": ["example"]}),
            ("ou=people," + BASE, {"objectClass": ["top", "organizationalUnit"],
                                   "ou": ["people"]}),
            ("ou=groups," + BASE, {"objectClass": ["top", "organizationalUnit"],
                                   "ou": ["groups"]}),
            ("cn=Alice,ou=people," + BASE, {
                "objectClass": ["top", "person"],
                "cn": ["Alice"], "sn": ["Smith"], "uid": ["alice"],
                "mail": ["alice@example.com"], "employeeNumber": ["100"],
                "description": ["engineer; builder"],
            }),
            ("cn=Bob,ou=people," + BASE, {
                "objectClass": ["top", "person"],
                "cn": ["Bob"], "sn": ["Jones"], "uid": ["bob"],
                "mail": ["bob@example.com"], "employeeNumber": ["200"],
            }),
            ("cn=Carol,ou=people," + BASE, {
                "objectClass": ["top", "person"],
                "cn": ["Carol"], "sn": ["Smith"], "uid": ["carol"],
                "employeeNumber": ["50"],
            }),
            ("cn=Team,ou=groups," + BASE, {
                "objectClass": ["top", "groupOfNames"],
                "cn": ["Team"],
                "member": ["cn=Alice,ou=people," + BASE,
                           "cn=Bob,ou=people," + BASE],
            }),
        ]
        for dn, attrs in entries:
            resp = client.add(dn, attrs)
            assert resp.result_code == SUCCESS, (dn, resp.result_code, resp.diagnostic)
        client.close()

    @classmethod
    def tearDownClass(cls) -> None:
        cls.server.stop()

    def client(self):
        client = self.server.client()
        client.bind("", "")
        return client

    def dns(self, entries):
        return sorted(item.dn.lower() for item in entries)

    # ------------------------------------------------------------ Root DSE

    def test_root_dse(self):
        with self.client() as client:
            entries, done = client.search("", 0, f_present("objectClass"),
                                          ["namingContexts", "supportedLDAPVersion",
                                           "vendorName", "supportedSASLMechanisms"])
            self.assertEqual(done.result_code, SUCCESS)
            self.assertEqual(len(entries), 1)
            self.assertEqual(entries[0].dn, "")
            attrs = entries[0].attrs_lower
            self.assertIn(BASE, [v.lower() for v in attrs["namingcontexts"]])
            self.assertEqual(attrs["supportedldapversion"], ["3"])
            self.assertTrue(attrs["vendorname"])
            self.assertIn("supportedldapversion", attrs)
            self.assertEqual(attrs.get("supportedsaslmechanisms"), [])

    def test_root_dse_types_only(self):
        with self.client() as client:
            entries, done = client.search("", 0, f_eq("objectClass", "top"),
                                          ["vendorName"], types_only=True)
            self.assertEqual(done.result_code, SUCCESS)
            self.assertEqual(entries[0].attrs_lower.get("vendorname"), [])

    def test_root_dse_missing_base_is_not_error(self):
        with self.client() as client:
            entries, done = client.search("dc=missing,dc=com", 0)
            self.assertEqual(done.result_code, NO_SUCH_OBJECT)
            self.assertEqual(entries, [])

    # ------------------------------------------------------------ scope

    def test_scope_base_returns_only_base(self):
        with self.client() as client:
            entries, done = client.search("CN=alice,OU=people," + BASE.upper(), 0)
            self.assertEqual(done.result_code, SUCCESS)
            self.assertEqual(len(entries), 1)
            self.assertEqual(entries[0].dn, "cn=Alice,ou=people," + BASE)

    def test_scope_one_returns_direct_children(self):
        with self.client() as client:
            entries, done = client.search(BASE, 1)
            self.assertEqual(done.result_code, SUCCESS)
            self.assertEqual(self.dns(entries), [
                "ou=groups," + BASE, "ou=people," + BASE])

    def test_scope_one_on_leaf_returns_empty(self):
        with self.client() as client:
            entries, done = client.search("cn=Alice,ou=people," + BASE, 1)
            self.assertEqual(done.result_code, SUCCESS)
            self.assertEqual(entries, [])

    def test_scope_sub_returns_subtree_without_siblings(self):
        with self.client() as client:
            entries, done = client.search("ou=people," + BASE, 2)
            self.assertEqual(done.result_code, SUCCESS)
            self.assertEqual(self.dns(entries), [
                "cn=alice,ou=people," + BASE,
                "cn=bob,ou=people," + BASE,
                "cn=carol,ou=people," + BASE,
                "ou=people," + BASE,
            ])

    def test_scope_sub_from_root_returns_all_entries(self):
        with self.client() as client:
            entries, done = client.search("", 2)
            self.assertEqual(done.result_code, SUCCESS)
            self.assertEqual(len(entries), 8)

    def test_search_nonexistent_base_returns_32(self):
        with self.client() as client:
            entries, done = client.search("ou=missing," + BASE, 2)
            self.assertEqual(done.result_code, NO_SUCH_OBJECT)
            self.assertEqual(entries, [])

    def test_search_invalid_dn_syntax_returns_34(self):
        with self.client() as client:
            entries, done = client.search("not-a-dn", 2)
            self.assertEqual(done.result_code, INVALID_DN_SYNTAX)
            self.assertEqual(entries, [])

    # ------------------------------------------------------------ filters

    def test_equality_case_insensitive_attr_and_value(self):
        with self.client() as client:
            entries, done = client.search(BASE, 2, f_eq("UID", "ALICE"))
            self.assertEqual(done.result_code, SUCCESS)
            self.assertEqual(self.dns(entries), ["cn=alice,ou=people," + BASE])

    def test_equality_objectclass(self):
        with self.client() as client:
            entries, done = client.search(BASE, 2, f_eq("objectClass", "PERSON"))
            self.assertEqual(len(entries), 3)
            self.assertEqual(done.result_code, SUCCESS)

    def test_present_filter(self):
        with self.client() as client:
            entries, done = client.search(BASE, 2, f_present("MAIL"))
            self.assertEqual(done.result_code, SUCCESS)
            self.assertEqual(self.dns(entries), [
                "cn=alice,ou=people," + BASE, "cn=bob,ou=people," + BASE])

    def test_substrings_initial(self):
        with self.client() as client:
            entries, _ = client.search(BASE, 2, f_sub("cn", initial="al"))
            self.assertEqual(self.dns(entries), ["cn=alice,ou=people," + BASE])

    def test_substrings_any(self):
        with self.client() as client:
            entries, _ = client.search(BASE, 2, f_sub("sn", any_=["mit"]))
            self.assertEqual(self.dns(entries), [
                "cn=alice,ou=people," + BASE, "cn=carol,ou=people," + BASE])

    def test_substrings_final(self):
        with self.client() as client:
            entries, _ = client.search(BASE, 2, f_sub("uid", final="OB"))
            self.assertEqual(self.dns(entries), ["cn=bob,ou=people," + BASE])

    def test_substrings_initial_any_final_in_order(self):
        with self.client() as client:
            entries, _ = client.search(
                BASE, 2, f_sub("description", initial="ENG", any_=["NEER", "BUIL"],
                               final="DER"))
            self.assertEqual(self.dns(entries), ["cn=alice,ou=people," + BASE])
            entries, _ = client.search(
                BASE, 2, f_sub("description", initial="ENG", any_=["DER", "BUIL"]))
            self.assertEqual(entries, [], "any 片段按出现顺序匹配")

    def test_greater_or_equal(self):
        with self.client() as client:
            entries, _ = client.search(BASE, 2, f_ge("uid", "bob"))
            self.assertEqual(self.dns(entries), [
                "cn=bob,ou=people," + BASE, "cn=carol,ou=people," + BASE])

    def test_less_or_equal(self):
        with self.client() as client:
            entries, _ = client.search(BASE, 2, f_le("uid", "bob"))
            self.assertEqual(self.dns(entries), [
                "cn=alice,ou=people," + BASE, "cn=bob,ou=people," + BASE])

    def test_and_filter(self):
        with self.client() as client:
            entries, done = client.search(
                BASE, 2, f_and(f_eq("objectClass", "person"), f_eq("sn", "Smith")))
            self.assertEqual(done.result_code, SUCCESS)
            self.assertEqual(self.dns(entries), [
                "cn=alice,ou=people," + BASE, "cn=carol,ou=people," + BASE])

    def test_or_filter(self):
        with self.client() as client:
            entries, done = client.search(
                BASE, 2, f_or(f_eq("uid", "alice"), f_eq("uid", "bob")))
            self.assertEqual(done.result_code, SUCCESS)
            self.assertEqual(self.dns(entries), [
                "cn=alice,ou=people," + BASE, "cn=bob,ou=people," + BASE])

    def test_not_filter(self):
        with self.client() as client:
            entries, done = client.search(
                BASE, 2, f_and(f_present("uid"), f_not(f_eq("sn", "Smith"))))
            self.assertEqual(done.result_code, SUCCESS)
            self.assertEqual(self.dns(entries), ["cn=bob,ou=people," + BASE])

    def test_nested_and_or_not(self):
        with self.client() as client:
            filt = f_or(
                f_and(f_eq("sn", "Jones"), f_eq("uid", "bob")),
                f_and(f_eq("sn", "Smith"), f_not(f_eq("uid", "alice"))),
            )
            entries, done = client.search(BASE, 2, filt)
            self.assertEqual(done.result_code, SUCCESS)
            self.assertEqual(self.dns(entries), [
                "cn=bob,ou=people," + BASE, "cn=carol,ou=people," + BASE])

    def test_empty_and_filter_matches_all(self):
        with self.client() as client:
            entries, done = client.search("ou=people," + BASE, 2, f_and())
            self.assertEqual(done.result_code, SUCCESS)
            self.assertEqual(len(entries), 4)

    def test_approx_filter_unsupported_returns_53(self):
        with self.client() as client:
            entries, done = client.search(BASE, 2, f_approx("cn", "alice"))
            self.assertEqual(done.result_code, UNWILLING_TO_PERFORM)
            self.assertEqual(entries, [])

    # ------------------------------------------------------------ attributes

    def test_attribute_selection_specific(self):
        with self.client() as client:
            entries, _ = client.search("cn=Alice,ou=people," + BASE, 0,
                                       f_present("objectClass"), ["uid", "mail"])
            attrs = entries[0].attrs_lower
            self.assertEqual(set(attrs), {"uid", "mail"})
            self.assertEqual(attrs["uid"], ["alice"])

    def test_attribute_selection_star_returns_all(self):
        with self.client() as client:
            entries, _ = client.search("cn=Alice,ou=people," + BASE, 0,
                                       f_present("objectClass"), ["*"])
            attrs = entries[0].attrs_lower
            self.assertIn("objectclass", attrs)
            self.assertIn("description", attrs)
            self.assertIn("mail", attrs)

    def test_attribute_selection_no_attributes(self):
        with self.client() as client:
            entries, done = client.search("cn=Alice,ou=people," + BASE, 0,
                                          f_present("objectClass"), ["1.1"])
            self.assertEqual(done.result_code, SUCCESS)
            self.assertEqual(entries[0].attrs, {})

    def test_attribute_selection_empty_list_means_all(self):
        with self.client() as client:
            entries, _ = client.search("cn=Alice,ou=people," + BASE, 0,
                                       f_present("objectClass"), [])
            self.assertIn("mail", entries[0].attrs_lower)

    def test_attribute_selection_missing_attr_omitted(self):
        with self.client() as client:
            entries, _ = client.search("cn=Alice,ou=people," + BASE, 0,
                                       f_present("objectClass"), ["uid", "telephoneNumber"])
            self.assertEqual(set(entries[0].attrs_lower), {"uid"})

    def test_multi_valued_attribute_returned(self):
        with self.client() as client:
            entries, _ = client.search("cn=Team,ou=groups," + BASE, 0,
                                       f_present("objectClass"), ["member"])
            values = entries[0].attrs_lower["member"]
            self.assertEqual(len(values), 2)
            self.assertIn("cn=Alice,ou=people," + BASE, values)

    def test_types_only_returns_names_without_values(self):
        with self.client() as client:
            entries, done = client.search("cn=Alice,ou=people," + BASE, 0,
                                          f_present("objectClass"), ["uid", "mail"],
                                          types_only=True)
            self.assertEqual(done.result_code, SUCCESS)
            attrs = entries[0].attrs_lower
            self.assertEqual(attrs, {"uid": [], "mail": []})

    # ------------------------------------------------------------ size limit

    def test_size_limit_returns_partial_and_code_4(self):
        with self.client() as client:
            entries, done = client.search("ou=people," + BASE, 2,
                                          f_eq("objectClass", "person"),
                                          size_limit=2)
            self.assertEqual(len(entries), 2)
            self.assertEqual(done.result_code, SIZE_LIMIT_EXCEEDED)

    def test_size_limit_exact_match_returns_success(self):
        with self.client() as client:
            entries, done = client.search("ou=people," + BASE, 2,
                                          f_eq("sn", "Smith"), size_limit=2)
            self.assertEqual(len(entries), 2)
            self.assertEqual(done.result_code, SUCCESS)


if __name__ == "__main__":
    unittest.main()
