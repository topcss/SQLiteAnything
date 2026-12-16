"""Add / Delete / Modify / ModifyDN / Compare 与持久化用例。"""
from __future__ import annotations

import unittest

from tests.ldap.helper import (
    COMPARE_FALSE, COMPARE_TRUE, ENTRY_ALREADY_EXISTS, INSUFFICIENT_ACCESS_RIGHTS,
    INVALID_DN_SYNTAX, NAMING_VIOLATION, NO_SUCH_ATTRIBUTE, NO_SUCH_OBJECT,
    NOT_ALLOWED_ON_NON_LEAF, OBJECT_CLASS_VIOLATION, OPERATIONS_ERROR, SUCCESS,
    LdapTestServer, f_eq, f_present,
)

ADMIN_DN = "cn=admin,dc=example,dc=com"
ADMIN_PASSWORD = "s3cret"
BASE = "dc=example,dc=com"


class AuthGuardTests(unittest.TestCase):
    """配置了 admin 密码时：匿名只读，写操作需要 admin bind。"""

    @classmethod
    def setUpClass(cls) -> None:
        cls.server = LdapTestServer(admin_dn=ADMIN_DN, admin_password=ADMIN_PASSWORD)
        admin = cls.server.client()
        admin.bind(ADMIN_DN, ADMIN_PASSWORD)
        resp = admin.add("dc=com", {"objectClass": ["top", "domain"], "dc": ["com"]})
        assert resp.result_code == SUCCESS, resp.diagnostic
        resp = admin.add(BASE, {"objectClass": ["top", "domain"], "dc": ["example"]})
        assert resp.result_code == SUCCESS, resp.diagnostic
        admin.close()

    @classmethod
    def tearDownClass(cls) -> None:
        cls.server.stop()

    def test_anonymous_can_search(self):
        with self.server.client() as client:
            entries, done = client.search(BASE, 0)
            self.assertEqual(done.result_code, SUCCESS)
            self.assertEqual(len(entries), 1)

    def test_anonymous_add_denied(self):
        with self.server.client() as client:
            resp = client.add("ou=denied," + BASE,
                              {"objectClass": ["organizationalUnit"], "ou": ["denied"]})
            self.assertEqual(resp.result_code, INSUFFICIENT_ACCESS_RIGHTS)

    def test_anonymous_modify_denied(self):
        with self.server.client() as client:
            resp = client.modify(BASE, [(2, "description", ["x"])])
            self.assertEqual(resp.result_code, INSUFFICIENT_ACCESS_RIGHTS)

    def test_anonymous_delete_denied(self):
        with self.server.client() as client:
            resp = client.delete(BASE)
            self.assertEqual(resp.result_code, INSUFFICIENT_ACCESS_RIGHTS)

    def test_anonymous_modify_dn_denied(self):
        with self.server.client() as client:
            resp = client.modify_dn(BASE, "dc=other")
            self.assertEqual(resp.result_code, INSUFFICIENT_ACCESS_RIGHTS)

    def test_admin_can_add(self):
        with self.server.client() as client:
            client.bind(ADMIN_DN, ADMIN_PASSWORD)
            resp = client.add("ou=allowed," + BASE,
                              {"objectClass": ["organizationalUnit"], "ou": ["allowed"]})
            self.assertEqual(resp.result_code, SUCCESS)
            self.assertEqual(client.delete("ou=allowed," + BASE).result_code, SUCCESS)

    def test_failed_bind_does_not_grant_admin(self):
        with self.server.client() as client:
            self.assertEqual(client.bind(ADMIN_DN, "bad").result_code, 49)
            resp = client.add("ou=nope," + BASE,
                              {"objectClass": ["organizationalUnit"], "ou": ["nope"]})
            self.assertEqual(resp.result_code, INSUFFICIENT_ACCESS_RIGHTS)

    def test_rebind_anonymous_drops_admin_rights(self):
        with self.server.client() as client:
            client.bind(ADMIN_DN, ADMIN_PASSWORD)
            self.assertEqual(client.bind("", "").result_code, SUCCESS)
            resp = client.add("ou=nope2," + BASE,
                              {"objectClass": ["organizationalUnit"], "ou": ["nope2"]})
            self.assertEqual(resp.result_code, INSUFFICIENT_ACCESS_RIGHTS)


class AddDeleteTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls) -> None:
        cls.server = LdapTestServer()

    @classmethod
    def tearDownClass(cls) -> None:
        cls.server.stop()

    def setUp(self) -> None:
        self.client = self.server.client()
        self.client.bind("", "")
        # 每个用例用独立后缀，避免相互污染
        self.prefix = f"dc={self._testMethodName.replace('_', '-')},dc=org"
        # 顶层dc 对象通常需要父不存在：这里先建一个顶层 dc=test
        self.root = "dc=test"
        resp = self.client.add(self.root, {"objectClass": ["top", "domain"],
                                           "dc": ["test"]})
        if resp.result_code not in (SUCCESS, ENTRY_ALREADY_EXISTS):
            self.fail(f"创建测试根失败：{resp.result_code} {resp.diagnostic}")

    def tearDown(self) -> None:
        self.client.close()

    def test_add_and_read_back(self):
        dn = "cn=alice," + self.root
        resp = self.client.add(dn, {
            "objectClass": ["top", "person", "inetOrgPerson"],
            "cn": ["alice"], "sn": ["Smith"], "uid": ["alice"],
            "mail": ["alice@example.com", "alice2@example.com"],
        })
        self.assertEqual(resp.result_code, SUCCESS)
        entries, done = self.client.search(dn, 0, f_present("objectClass"), ["*"])
        self.assertEqual(done.result_code, SUCCESS)
        self.assertEqual(entries[0].dn, dn)
        attrs = entries[0].attrs_lower
        self.assertEqual(attrs["cn"], ["alice"])
        self.assertEqual(attrs["sn"], ["Smith"])
        self.assertEqual(attrs["mail"], ["alice@example.com", "alice2@example.com"])
        self.assertEqual(sorted(attrs["objectclass"]), ["inetOrgPerson", "person", "top"])

    def test_add_duplicate_returns_68_case_insensitive(self):
        dn = "cn=dup," + self.root
        attrs = {"objectClass": ["person"], "cn": ["dup"]}
        self.assertEqual(self.client.add(dn, attrs).result_code, SUCCESS)
        resp = self.client.add("CN=DUP," + self.root.upper(), attrs)
        self.assertEqual(resp.result_code, ENTRY_ALREADY_EXISTS)

    def test_add_missing_parent_returns_32(self):
        resp = self.client.add("cn=x,ou=missing," + self.root,
                               {"objectClass": ["person"], "cn": ["x"]})
        self.assertEqual(resp.result_code, NO_SUCH_OBJECT)

    def test_add_invalid_dn_returns_34(self):
        for bad in ("not-a-dn", "cn=,", "=value," + self.root, "cn=a,,dc=test"):
            resp = self.client.add(bad, {"objectClass": ["person"], "cn": ["x"]})
            self.assertEqual(resp.result_code, INVALID_DN_SYNTAX, bad)

    def test_add_empty_dn_returns_naming_violation(self):
        resp = self.client.add("", {"objectClass": ["top"], "cn": ["root"]})
        self.assertEqual(resp.result_code, NAMING_VIOLATION)

    def test_add_without_objectclass_returns_65(self):
        resp = self.client.add("cn=nooc," + self.root, {"cn": ["nooc"]})
        self.assertEqual(resp.result_code, OBJECT_CLASS_VIOLATION)

    def test_add_empty_objectclass_returns_65(self):
        resp = self.client.add("cn=nooc," + self.root,
                               {"objectClass": [], "cn": ["nooc"]})
        self.assertEqual(resp.result_code, OBJECT_CLASS_VIOLATION)

    def test_add_escaped_comma_in_dn(self):
        dn = "cn=Smith\\, John," + self.root
        resp = self.client.add(dn, {"objectClass": ["person"],
                                    "cn": ["Smith, John"]})
        self.assertEqual(resp.result_code, SUCCESS)
        entries, done = self.client.search(dn, 0)
        self.assertEqual(done.result_code, SUCCESS)
        self.assertEqual(entries[0].attrs_lower["cn"], ["Smith, John"])

    def test_delete_leaf(self):
        dn = "cn=gone," + self.root
        self.client.add(dn, {"objectClass": ["person"], "cn": ["gone"]})
        self.assertEqual(self.client.delete(dn).result_code, SUCCESS)
        entries, done = self.client.search(dn, 0)
        self.assertEqual(done.result_code, NO_SUCH_OBJECT)
        self.assertEqual(entries, [])

    def test_delete_nonexistent_returns_32(self):
        self.assertEqual(self.client.delete("cn=missing," + self.root).result_code,
                         NO_SUCH_OBJECT)

    def test_delete_invalid_dn_returns_34(self):
        self.assertEqual(self.client.delete("bad-dn").result_code, INVALID_DN_SYNTAX)

    def test_delete_non_leaf_returns_66(self):
        parent = "ou=dept," + self.root
        child = "cn=kid," + parent
        self.client.add(parent, {"objectClass": ["organizationalUnit"], "ou": ["dept"]})
        self.client.add(child, {"objectClass": ["person"], "cn": ["kid"]})
        self.assertEqual(self.client.delete(parent).result_code, NOT_ALLOWED_ON_NON_LEAF)
        self.assertEqual(self.client.delete(child).result_code, SUCCESS)
        self.assertEqual(self.client.delete(parent).result_code, SUCCESS)


class ModifyTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls) -> None:
        cls.server = LdapTestServer()
        client = cls.server.client()
        client.bind("", "")
        client.add("dc=mod", {"objectClass": ["top", "domain"], "dc": ["mod"]})
        client.add("cn=alice,dc=mod", {
            "objectClass": ["top", "person"], "cn": ["alice"],
            "sn": ["Smith"], "uid": ["alice"], "mail": ["a@example.com"],
        })
        client.close()

    @classmethod
    def tearDownClass(cls) -> None:
        cls.server.stop()

    def setUp(self) -> None:
        self.client = self.server.client()
        self.client.bind("", "")
        self.dn = "cn=alice,dc=mod"

    def tearDown(self) -> None:
        self.client.close()

    def attrs(self, dn=None):
        entries, _ = self.client.search(dn or self.dn, 0)
        return entries[0].attrs_lower

    def test_modify_add_value(self):
        resp = self.client.modify(self.dn, [(0, "mail", ["b@example.com"])])
        self.assertEqual(resp.result_code, SUCCESS)
        self.assertEqual(self.attrs()["mail"], ["a@example.com", "b@example.com"])

    def test_modify_add_duplicate_value_dedupes(self):
        resp = self.client.modify(self.dn, [(0, "uid", ["ALICE"])])
        self.assertEqual(resp.result_code, SUCCESS)
        self.assertEqual(self.attrs()["uid"], ["alice"])

    def test_modify_add_new_attribute(self):
        resp = self.client.modify(self.dn, [(0, "telephoneNumber", ["12345"])])
        self.assertEqual(resp.result_code, SUCCESS)
        self.assertEqual(self.attrs()["telephonenumber"], ["12345"])
        # 清掉，保持其它用例干净
        self.client.modify(self.dn, [(1, "telephoneNumber", [])])

    def test_modify_delete_specific_value(self):
        self.client.modify(self.dn, [(0, "mail", ["c@example.com"])])
        resp = self.client.modify(self.dn, [(1, "mail", ["a@example.com"])])
        self.assertEqual(resp.result_code, SUCCESS)
        self.assertNotIn("a@example.com", self.attrs()["mail"])
        self.assertIn("c@example.com", self.attrs()["mail"])

    def test_modify_delete_whole_attribute_when_no_values(self):
        self.client.modify(self.dn, [(0, "description", ["temp"])])
        resp = self.client.modify(self.dn, [(1, "description", [])])
        self.assertEqual(resp.result_code, SUCCESS)
        self.assertNotIn("description", self.attrs())

    def test_modify_delete_missing_attribute_returns_16(self):
        resp = self.client.modify(self.dn, [(1, "description", [])])
        self.assertEqual(resp.result_code, NO_SUCH_ATTRIBUTE)

    def test_modify_delete_missing_value_returns_16(self):
        resp = self.client.modify(self.dn, [(1, "mail", ["nope@example.com"])])
        self.assertEqual(resp.result_code, NO_SUCH_ATTRIBUTE)

    def test_modify_replace_attribute(self):
        resp = self.client.modify(self.dn, [(2, "mail", ["new@example.com"])])
        self.assertEqual(resp.result_code, SUCCESS)
        self.assertEqual(self.attrs()["mail"], ["new@example.com"])
        # 恢复
        self.client.modify(self.dn, [(2, "mail", ["a@example.com"])])

    def test_modify_replace_with_empty_removes_attribute(self):
        self.client.modify(self.dn, [(0, "description", ["temp"])])
        resp = self.client.modify(self.dn, [(2, "description", [])])
        self.assertEqual(resp.result_code, SUCCESS)
        self.assertNotIn("description", self.attrs())

    def test_modify_replace_objectclass(self):
        resp = self.client.modify(self.dn, [(2, "objectClass", ["top", "person", "inetOrgPerson"])])
        self.assertEqual(resp.result_code, SUCCESS)
        self.assertIn("inetorgperson", [v.lower() for v in self.attrs()["objectclass"]])
        self.client.modify(self.dn, [(2, "objectClass", ["top", "person"])])

    def test_modify_removing_objectclass_returns_65(self):
        resp = self.client.modify(self.dn, [(1, "objectClass", [])])
        self.assertEqual(resp.result_code, OBJECT_CLASS_VIOLATION)

    def test_modify_nonexistent_entry_returns_32(self):
        resp = self.client.modify("cn=missing,dc=mod", [(0, "cn", ["x"])])
        self.assertEqual(resp.result_code, NO_SUCH_OBJECT)

    def test_modify_invalid_dn_returns_34(self):
        resp = self.client.modify("bad-dn", [(0, "cn", ["x"])])
        self.assertEqual(resp.result_code, INVALID_DN_SYNTAX)

    def test_modify_multiple_changes_applied_in_order(self):
        resp = self.client.modify(self.dn, [
            (0, "description", ["one"]),
            (0, "description", ["two"]),
            (1, "description", ["one"]),
        ])
        self.assertEqual(resp.result_code, SUCCESS)
        self.assertEqual(self.attrs()["description"], ["two"])
        self.client.modify(self.dn, [(1, "description", [])])


class ModifyDNTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls) -> None:
        cls.server = LdapTestServer()
        client = cls.server.client()
        client.bind("", "")
        client.add("dc=mdn", {"objectClass": ["top", "domain"], "dc": ["mdn"]})
        client.add("ou=people,dc=mdn", {"objectClass": ["organizationalUnit"],
                                         "ou": ["people"]})
        client.add("ou=groups,dc=mdn", {"objectClass": ["organizationalUnit"],
                                         "ou": ["groups"]})
        client.close()

    @classmethod
    def tearDownClass(cls) -> None:
        cls.server.stop()

    def setUp(self) -> None:
        self.client = self.server.client()
        self.client.bind("", "")
        self.prefix = "cn=" + self._testMethodName.replace("_", "-")
        self.dn = self.prefix + ",ou=people,dc=mdn"
        resp = self.client.add(self.dn, {"objectClass": ["person"],
                                         "cn": [self.prefix.split("=", 1)[1]],
                                         "sn": ["Tester"], "description": ["keep"]})
        self.assertEqual(resp.result_code, SUCCESS)

    def tearDown(self) -> None:
        # 尽力清理本用例写的东西
        try:
            self.client.delete(self.dn)
            self.client.delete(self.prefix + ",ou=groups,dc=mdn")
            for suffix in ("ou=sub,ou=people,dc=mdn", "ou=sub2,ou=people,dc=mdn"):
                entries, done = self.client.search(suffix, 2)
                if done.result_code == SUCCESS:
                    for entry in sorted(entries, key=lambda e: e.dn.count(","),
                                        reverse=True):
                        self.client.delete(entry.dn)
        except Exception:
            pass
        self.client.close()

    def test_rename_same_parent_delete_old_rdn(self):
        new_rdn = "cn=renamed-" + self._testMethodName.replace("_", "-")
        resp = self.client.modify_dn(self.dn, new_rdn, delete_old=True)
        self.assertEqual(resp.result_code, SUCCESS)
        self.dn = new_rdn + ",ou=people,dc=mdn"
        entries, done = self.client.search(self.dn, 0)
        self.assertEqual(done.result_code, SUCCESS)
        attrs = entries[0].attrs_lower
        self.assertEqual(attrs["cn"], [new_rdn.split("=", 1)[1]])
        self.assertEqual(attrs["sn"], ["Tester"])
        self.assertEqual(attrs["description"], ["keep"])
        entries, done = self.client.search(self.prefix + ",ou=people,dc=mdn", 0)
        self.assertEqual(done.result_code, NO_SUCH_OBJECT)

    def test_rename_keep_old_rdn(self):
        new_rdn = "cn=alias-" + self._testMethodName.replace("_", "-")
        resp = self.client.modify_dn(self.dn, new_rdn, delete_old=False)
        self.assertEqual(resp.result_code, SUCCESS)
        self.dn = new_rdn + ",ou=people,dc=mdn"
        entries, _ = self.client.search(self.dn, 0)
        values = entries[0].attrs_lower["cn"]
        self.assertIn(new_rdn.split("=", 1)[1], values)
        self.assertIn(self.prefix.split("=", 1)[1], values)

    def test_move_to_new_superior(self):
        new_rdn = "cn=moved-" + self._testMethodName.replace("_", "-")
        resp = self.client.modify_dn(self.dn, new_rdn, delete_old=True,
                                     new_superior="ou=groups,dc=mdn")
        self.assertEqual(resp.result_code, SUCCESS)
        self.dn = new_rdn + ",ou=groups,dc=mdn"
        entries, done = self.client.search(self.dn, 0)
        self.assertEqual(done.result_code, SUCCESS)
        self.assertEqual(entries[0].attrs_lower["sn"], ["Tester"])

    def test_move_subtree_updates_descendants(self):
        sub = "ou=sub,ou=people,dc=mdn"
        kid = "cn=kid," + sub
        self.client.add(sub, {"objectClass": ["organizationalUnit"], "ou": ["sub"]})
        self.client.add(kid, {"objectClass": ["person"], "cn": ["kid"]})
        resp = self.client.modify_dn(sub, "ou=sub2", delete_old=True)
        self.assertEqual(resp.result_code, SUCCESS)
        new_sub = "ou=sub2,ou=people,dc=mdn"
        new_kid = "cn=kid," + new_sub
        entries, done = self.client.search(new_sub, 2)
        self.assertEqual(done.result_code, SUCCESS)
        self.assertEqual(sorted(e.dn.lower() for e in entries),
                         sorted([new_sub.lower(), new_kid.lower()]))
        _, done = self.client.search(sub, 2)
        self.assertEqual(done.result_code, NO_SUCH_OBJECT)

    def test_rename_collision_returns_68(self):
        other_rdn = "cn=other-" + self._testMethodName.replace("_", "-")
        other = other_rdn + ",ou=people,dc=mdn"
        self.client.add(other, {"objectClass": ["person"], "cn": [other_rdn[3:]]})
        resp = self.client.modify_dn(self.dn, other_rdn, delete_old=True)
        self.assertEqual(resp.result_code, ENTRY_ALREADY_EXISTS)
        self.client.delete(other)

    def test_rename_nonexistent_returns_32(self):
        resp = self.client.modify_dn("cn=ghost,ou=people,dc=mdn", "cn=x")
        self.assertEqual(resp.result_code, NO_SUCH_OBJECT)

    def test_rename_to_missing_superior_returns_32(self):
        resp = self.client.modify_dn(self.dn, "cn=x", new_superior="ou=missing,dc=mdn")
        self.assertEqual(resp.result_code, NO_SUCH_OBJECT)

    def test_rename_invalid_new_rdn_returns_34(self):
        for bad in ("noequals", "cn=a,b", ""):
            resp = self.client.modify_dn(self.dn, bad)
            self.assertEqual(resp.result_code, INVALID_DN_SYNTAX, bad)

    def test_rename_into_own_subtree_returns_operations_error(self):
        sub = "ou=sub,ou=people,dc=mdn"
        self.client.add(sub, {"objectClass": ["organizationalUnit"], "ou": ["sub"]})
        resp = self.client.modify_dn(sub, "ou=sub2", new_superior=sub)
        self.assertEqual(resp.result_code, OPERATIONS_ERROR)


class CompareTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls) -> None:
        cls.server = LdapTestServer()
        client = cls.server.client()
        client.bind("", "")
        client.add("dc=cmp", {"objectClass": ["top", "domain"], "dc": ["cmp"]})
        client.add("cn=alice,dc=cmp", {
            "objectClass": ["top", "person"], "cn": ["alice"],
            "sn": ["Smith"], "mail": ["a@example.com", "b@example.com"],
        })
        client.close()

    @classmethod
    def tearDownClass(cls) -> None:
        cls.server.stop()

    def test_compare_true(self):
        with self.server.client() as client:
            resp = client.compare("cn=alice,dc=cmp", "sn", "smith")
            self.assertEqual(resp.result_code, COMPARE_TRUE)

    def test_compare_true_second_value(self):
        with self.server.client() as client:
            resp = client.compare("CN=ALICE,DC=CMP", "mail", "b@example.com")
            self.assertEqual(resp.result_code, COMPARE_TRUE)

    def test_compare_false_value(self):
        with self.server.client() as client:
            resp = client.compare("cn=alice,dc=cmp", "sn", "Jones")
            self.assertEqual(resp.result_code, COMPARE_FALSE)

    def test_compare_false_missing_attribute(self):
        with self.server.client() as client:
            resp = client.compare("cn=alice,dc=cmp", "telephoneNumber", "123")
            self.assertEqual(resp.result_code, COMPARE_FALSE)

    def test_compare_missing_entry_returns_32(self):
        with self.server.client() as client:
            resp = client.compare("cn=missing,dc=cmp", "cn", "x")
            self.assertEqual(resp.result_code, NO_SUCH_OBJECT)

    def test_compare_invalid_dn_returns_34(self):
        with self.server.client() as client:
            resp = client.compare("not-a-dn", "cn", "x")
            self.assertEqual(resp.result_code, INVALID_DN_SYNTAX)


class PersistenceTests(unittest.TestCase):
    def test_entries_survive_restart(self):
        server = LdapTestServer()
        try:
            with server.client() as client:
                client.bind("", "")
                self.assertEqual(client.add(
                    "dc=persist", {"objectClass": ["top", "domain"],
                                   "dc": ["persist"]}).result_code, SUCCESS)
                self.assertEqual(client.add(
                    "cn=alice,dc=persist", {
                        "objectClass": ["person"], "cn": ["alice"],
                        "sn": ["Smith"],
                    }).result_code, SUCCESS)
            server.restart()
            with server.client() as client:
                client.bind("", "")
                entries, done = client.search("dc=persist", 2)
                self.assertEqual(done.result_code, SUCCESS)
                self.assertEqual(len(entries), 2)
                entries, done = client.search("cn=alice,dc=persist", 0)
                self.assertEqual(done.result_code, SUCCESS)
                self.assertEqual(entries[0].attrs_lower["sn"], ["Smith"])
        finally:
            server.stop()

    def test_search_finds_entry_after_modify_and_restart(self):
        server = LdapTestServer()
        try:
            with server.client() as client:
                client.bind("", "")
                client.add("dc=p2", {"objectClass": ["top", "domain"], "dc": ["p2"]})
                client.add("cn=a,dc=p2", {"objectClass": ["person"], "cn": ["a"],
                                          "sn": ["one"]})
                self.assertEqual(client.modify(
                    "cn=a,dc=p2", [(2, "sn", ["two"])]).result_code, SUCCESS)
            server.restart()
            with server.client() as client:
                entries, done = client.search("dc=p2", 2, f_eq("sn", "TWO"))
                self.assertEqual(done.result_code, SUCCESS)
                self.assertEqual([e.dn for e in entries], ["cn=a,dc=p2"])
        finally:
            server.stop()


if __name__ == "__main__":
    unittest.main()
