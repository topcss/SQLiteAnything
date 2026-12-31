"""LDAP 真实 OpenLDAP vs 模拟层对比用例（LDAP v3 稳定语义）。

真实目标：``realenv/docker-compose.yml`` 的 ``ldap`` 服务（osixia/openldap:1.5.0，
``127.0.0.1:1389``，admin ``cn=admin,dc=example,dc=org`` / ``adminsecret``）。
模拟目标：``python main.py serve`` 子进程 + 同样配置的 admin DN/密码。

客户端统一用 ``ldap3``（临时 venv 安装；本机实测 2.9.1）。每个用例在
``ou=<uuid>,dc=example,dc=org`` 下操作，``tearDown`` 递归删除自己创建的条目；
不碰别人的数据。真实容器没起时整类 SKIP（本机 Docker 引擎未启动，仅 sim 实测）。
"""
from __future__ import annotations

import importlib.util
import unittest

from realenv import endpoints
from tests.realenv.harness import ParityCase, unique

_MISSING = importlib.util.find_spec("ldap3") is None

if not _MISSING:  # pragma: no branch
    import ldap3

LDAP_MISSING = "缺少 ldap3（临时 venv: pip install ldap3==2.9.1）"
BASE_DN = endpoints.LDAP_BASE_DN


@unittest.skipIf(_MISSING, LDAP_MISSING)
class LdapParity(ParityCase):
    KINDS = ["ldap"]
    SERVICE_OPTIONS = {
        "ldap": {
            "admin_dn": endpoints.LDAP_ADMIN_DN,
            "admin_password": endpoints.LDAP_ADMIN_PASSWORD,
            "naming_contexts": endpoints.LDAP_BASE_DN,
        },
    }

    @classmethod
    def setUpClass(cls) -> None:
        if _MISSING:
            raise unittest.SkipTest(LDAP_MISSING)
        super().setUpClass()
        if cls.is_real:
            return
        # sim 数据目录是空的：按真实容器的初始目录树建 dc=org → dc=example,dc=org
        admin = cls._connect_admin()
        for dn, attrs in (
            ("dc=org", {"dc": ["org"]}),
            (BASE_DN, {"dc": ["example"]}),
        ):
            if not admin.add(dn, ["top", "domain"], attrs):
                if admin.result.get("result") != 68:
                    raise AssertionError(f"seed {dn} 失败：{admin.result}")
        admin.unbind()

    @classmethod
    def _server(cls):
        return ldap3.Server(endpoints.HOST, port=cls._ldap_port(), get_info=ldap3.NONE,
                            connect_timeout=8)

    @classmethod
    def _ldap_port(cls):
        # ParityCase 在 setUpClass 里把端口放进 cls._ports；子类方法在之后调用
        return cls._ports["ldap"]

    @classmethod
    def _connect_admin(cls):
        return ldap3.Connection(
            cls._server(), user=endpoints.LDAP_ADMIN_DN,
            password=endpoints.LDAP_ADMIN_PASSWORD,
            authentication=ldap3.SIMPLE, auto_bind=True,
            check_names=False, receive_timeout=10)

    def setUp(self) -> None:
        self.prefix = unique("parity-ldap")
        self.ou = f"ou={self.prefix},{BASE_DN}"
        self.admin = self._connect_admin()
        ok = self.admin.add(self.ou, ["top", "organizationalUnit"],
                            {"ou": [self.prefix]})
        self.assertTrue(ok, self.admin.result)

    def tearDown(self) -> None:
        try:
            if self.admin and self.admin.bound:
                self.admin.search(self.ou, "(objectClass=*)",
                                  search_scope=ldap3.SUBTREE,
                                  attributes=["1.1"])
                entries = [item["dn"] for item in self.admin.response
                           if item.get("type") == "searchResEntry"]
                for dn in sorted(entries, key=lambda item: item.count(","),
                                 reverse=True):
                    self.admin.delete(dn)
        except Exception:
            pass
        try:
            if self.admin:
                self.admin.unbind()
        except Exception:
            pass

    # ------------------------------------------------------------ 辅助

    def _search(self, conn, base, filt, **kwargs):
        scope = kwargs.pop("scope", ldap3.SUBTREE)
        attributes = kwargs.pop("attributes", ["*"])
        ok = conn.search(base, filt, search_scope=scope,
                         attributes=attributes, **kwargs)
        entries = [item for item in conn.response
                   if item.get("type") == "searchResEntry"]
        return ok, entries

    def _add_person(self, cn: str, **extra):
        dn = f"cn={cn},{self.ou}"
        attrs = {"cn": [cn], "sn": ["Smith"], "uid": [cn]}
        attrs.update(extra)
        self.assertTrue(self.admin.add(
            dn, ["top", "person", "inetOrgPerson"], attrs), self.admin.result)
        return dn

    # ------------------------------------------------------------ C: 连接

    def test_c01_anonymous_bind(self):
        conn = ldap3.Connection(self._server(), authentication=ldap3.ANONYMOUS,
                                auto_bind=True, check_names=False,
                                receive_timeout=10)
        try:
            self.assertTrue(conn.bound)
        finally:
            conn.unbind()

    def test_c02_admin_bind_and_wrong_password(self):
        good = self._connect_admin()
        try:
            self.assertTrue(good.bound)
        finally:
            good.unbind()
        bad = ldap3.Connection(self._server(), user=endpoints.LDAP_ADMIN_DN,
                               password="definitely-wrong",
                               authentication=ldap3.SIMPLE, check_names=False,
                               receive_timeout=10)
        try:
            self.assertFalse(bad.bind())
            self.assertEqual(bad.result["result"], 49)
        finally:
            bad.unbind()

    def test_c03_root_dse(self):
        ok, entries = self._search(
            self.admin, "", "(objectClass=*)", scope=ldap3.BASE,
            attributes=["namingContexts", "supportedLDAPVersion"])
        self.assertTrue(ok, self.admin.result)
        self.assertEqual(len(entries), 1)
        attrs = {key.lower(): value for key, value in entries[0]["attributes"].items()}
        self.assertIn(BASE_DN, [item.lower() for item in attrs["namingcontexts"]])
        self.assertEqual(attrs["supportedldapversion"], ["3"])

    # ------------------------------------------------------------ M: 元数据/写

    def test_m01_add_and_search_scopes(self):
        self._add_person("alice")
        self._add_person("bob")
        ok, entries = self._search(self.admin, self.ou, "(objectClass=*)",
                                   scope=ldap3.LEVEL, attributes=["1.1"])
        self.assertTrue(ok, self.admin.result)
        self.assertEqual(len(entries), 2)
        ok, entries = self._search(self.admin, self.ou, "(objectClass=*)",
                                   scope=ldap3.SUBTREE, attributes=["1.1"])
        self.assertEqual(len(entries), 3)
        leaf = f"cn=alice,{self.ou}"
        ok, entries = self._search(self.admin, leaf, "(objectClass=*)",
                                   scope=ldap3.BASE, attributes=["uid"])
        self.assertTrue(ok, self.admin.result)
        self.assertEqual(len(entries), 1)
        self.assertEqual(entries[0]["attributes"]["uid"], ["alice"])

    def test_m02_filters(self):
        alice = self._add_person("alice", sn=["Smith"], mail=["alice@example.com"],
                                 description=["engineer; builder"])
        bob = self._add_person("bob", sn=["Jones"], mail=["bob@example.com"])
        self._add_person("carol", sn=["Smith"])

        def dns(filt):
            ok, entries = self._search(self.admin, self.ou, filt,
                                       attributes=["1.1"])
            self.assertTrue(ok, self.admin.result)
            return sorted(item["dn"] for item in entries)

        self.assertEqual(dns("(uid=ALICE)"), [alice])
        self.assertEqual(dns("(&(objectClass=person)(sn=Smith))"),
                         sorted([alice, f"cn=carol,{self.ou}"]))
        self.assertEqual(dns("(|(uid=alice)(uid=bob))"), sorted([alice, bob]))
        self.assertEqual(dns("(&(objectClass=person)(!(sn=Smith)))"), [bob])
        self.assertEqual(dns("(mail=*)"), sorted([alice, bob]))
        self.assertEqual(dns("(cn=ali*)"), [alice])
        self.assertEqual(dns("(description=*neer*buil*)"), [alice])
        self.assertEqual(dns("(uid=*o*)"), sorted([bob, f"cn=carol,{self.ou}"]))

    def test_m03_attribute_selection_and_types_only(self):
        dn = self._add_person("select", mail=["sel@example.com"])
        ok, entries = self._search(self.admin, dn, "(objectClass=*)",
                                   scope=ldap3.BASE, attributes=["uid"])
        self.assertTrue(ok, self.admin.result)
        self.assertEqual({key.lower() for key in entries[0]["attributes"]}, {"uid"})
        ok, entries = self._search(self.admin, dn, "(objectClass=*)",
                                   scope=ldap3.BASE, attributes=["1.1"])
        self.assertEqual(entries[0]["attributes"], {})
        ok, entries = self._search(self.admin, dn, "(objectClass=*)",
                                   scope=ldap3.BASE, attributes=["*"])
        keys = {key.lower() for key in entries[0]["attributes"]}
        self.assertTrue({"cn", "sn", "uid", "mail"} <= keys)
        ok, entries = self._search(self.admin, dn, "(objectClass=*)",
                                   scope=ldap3.BASE, attributes=["uid", "mail"],
                                   types_only=True)
        self.assertTrue(ok, self.admin.result)
        attrs = {key.lower(): value for key, value in entries[0]["attributes"].items()}
        self.assertEqual(set(attrs), {"uid", "mail"})
        self.assertFalse(attrs["uid"])

    def test_m04_modify_operations(self):
        dn = self._add_person("mod", mail=["a@example.com"],
                              description=["temp"])
        self.assertTrue(self.admin.modify(dn, {
            "mail": [(ldap3.MODIFY_ADD, ["b@example.com"])],
            "description": [(ldap3.MODIFY_REPLACE, ["changed"])],
        }), self.admin.result)
        self.assertTrue(self.admin.compare(dn, "mail", "a@example.com"))
        self.assertTrue(self.admin.compare(dn, "mail", "b@example.com"))
        self.assertTrue(self.admin.compare(dn, "description", "changed"))
        self.assertTrue(self.admin.modify(dn, {
            "mail": [(ldap3.MODIFY_DELETE, ["a@example.com"])],
            "description": [(ldap3.MODIFY_DELETE, [])],
        }), self.admin.result)
        self.assertFalse(self.admin.compare(dn, "mail", "a@example.com"))
        self.assertTrue(self.admin.compare(dn, "mail", "b@example.com"))
        self.assertFalse(self.admin.compare(dn, "description", "changed"))

    def test_m05_modify_delete_missing_attr_returns_16(self):
        dn = self._add_person("missing")
        self.assertFalse(self.admin.modify(
            dn, {"description": [(ldap3.MODIFY_DELETE, [])]}))
        self.assertEqual(self.admin.result["result"], 16)

    def test_m06_modify_dn_rename_and_move(self):
        self.assertTrue(self.admin.add(
            f"ou=groups,{self.ou}", ["top", "organizationalUnit"],
            {"ou": ["groups"]}), self.admin.result)
        dn = self._add_person("rename", sn=["Keep"])
        self.assertTrue(self.admin.modify_dn(
            dn, "cn=renamed", delete_old_dn=True), self.admin.result)
        renamed = f"cn=renamed,{self.ou}"
        ok, _ = self._search(self.admin, dn, "(objectClass=*)",
                             scope=ldap3.BASE, attributes=["1.1"])
        self.assertFalse(ok)
        self.assertEqual(self.admin.result["result"], 32)
        ok, entries = self._search(self.admin, renamed, "(objectClass=*)",
                                   scope=ldap3.BASE, attributes=["sn"])
        self.assertTrue(ok, self.admin.result)
        self.assertEqual(entries[0]["attributes"]["sn"], ["Keep"])
        moved = f"cn=moved,{self.ou}"
        self.assertTrue(self.admin.modify_dn(
            renamed, "cn=moved", delete_old_dn=True,
            new_superior=f"ou=groups,{self.ou}"), self.admin.result)
        ok, entries = self._search(self.admin, moved, "(objectClass=*)",
                                   scope=ldap3.BASE, attributes=["cn"])
        self.assertFalse(ok)
        target = f"cn=moved,ou=groups,{self.ou}"
        ok, entries = self._search(self.admin, target, "(objectClass=*)",
                                   scope=ldap3.BASE, attributes=["cn"])
        self.assertTrue(ok, self.admin.result)
        self.assertEqual(entries[0]["attributes"]["cn"], ["moved"])

    def test_m07_modify_dn_keep_old_rdn(self):
        dn = self._add_person("oldname")
        self.assertTrue(self.admin.modify_dn(
            dn, "cn=newname", delete_old_dn=False), self.admin.result)
        new_dn = f"cn=newname,{self.ou}"
        ok, entries = self._search(self.admin, new_dn, "(objectClass=*)",
                                   scope=ldap3.BASE, attributes=["cn"])
        self.assertTrue(ok, self.admin.result)
        values = entries[0]["attributes"]["cn"]
        self.assertIn("newname", values)
        self.assertIn("oldname", values)

    def test_m08_modify_dn_move_subtree(self):
        sub = f"ou=sub,{self.ou}"
        self.assertTrue(self.admin.add(sub, ["top", "organizationalUnit"],
                                       {"ou": ["sub"]}), self.admin.result)
        kid = f"cn=kid,{sub}"
        self.assertTrue(self.admin.add(
            kid, ["top", "person", "inetOrgPerson"],
            {"cn": ["kid"], "sn": ["Kid"]}), self.admin.result)
        self.assertTrue(self.admin.modify_dn(
            sub, "ou=sub2", delete_old_dn=True), self.admin.result)
        new_sub = f"ou=sub2,{self.ou}"
        ok, entries = self._search(self.admin, new_sub, "(objectClass=*)",
                                   attributes=["1.1"])
        self.assertTrue(ok, self.admin.result)
        self.assertEqual(sorted(item["dn"] for item in entries),
                         sorted([new_sub, f"cn=kid,{new_sub}"]))

    def test_m09_delete_leaf_and_nonleaf(self):
        sub = f"ou=leaf,{self.ou}"
        self.assertTrue(self.admin.add(sub, ["top", "organizationalUnit"],
                                       {"ou": ["leaf"]}), self.admin.result)
        child = f"cn=child,{sub}"
        self.assertTrue(self.admin.add(
            child, ["top", "person", "inetOrgPerson"],
            {"cn": ["child"], "sn": ["Child"]}), self.admin.result)
        self.assertFalse(self.admin.delete(sub))
        self.assertEqual(self.admin.result["result"], 66)
        self.assertTrue(self.admin.delete(child), self.admin.result)
        self.assertTrue(self.admin.delete(sub), self.admin.result)
        ok, _ = self._search(self.admin, child, "(objectClass=*)",
                             scope=ldap3.BASE, attributes=["1.1"])
        self.assertFalse(ok)
        self.assertEqual(self.admin.result["result"], 32)

    def test_m10_add_errors_duplicate_parent_syntax_objectclass(self):
        dn = self._add_person("dup")
        self.assertFalse(self.admin.add(
            dn, ["top", "person", "inetOrgPerson"],
            {"cn": ["dup"], "sn": ["Smith"]}))
        self.assertEqual(self.admin.result["result"], 68)
        self.assertFalse(self.admin.add(
            f"cn=x,ou=missing-{self.prefix},{self.ou}",
            ["top", "person", "inetOrgPerson"], {"cn": ["x"], "sn": ["y"]}))
        self.assertEqual(self.admin.result["result"], 32)
        self.assertFalse(self.admin.add(
            "not-a-dn", ["top", "person", "inetOrgPerson"],
            {"cn": ["x"], "sn": ["y"]}))
        self.assertEqual(self.admin.result["result"], 34)

    def test_m11_search_missing_base_returns_32(self):
        ok, entries = self._search(self.admin, f"ou=absent-{self.prefix},{self.ou}",
                                   "(objectClass=*)", attributes=["1.1"])
        self.assertFalse(ok)
        self.assertEqual(self.admin.result["result"], 32)

    def test_d01_compare_true_false(self):
        dn = self._add_person("cmp", sn=["Smith"], mail=["a@example.com",
                                                         "b@example.com"])
        self.assertTrue(self.admin.compare(dn, "sn", "smith"))
        self.assertFalse(self.admin.compare(dn, "sn", "Jones"))
        self.assertEqual(self.admin.result["result"], 5)
        self.assertTrue(self.admin.compare(f"CN=cmp,{self.ou.upper()}",
                                           "mail", "b@example.com"))

    def test_d02_reconnect_persists_entry(self):
        dn = self._add_person("persist", sn=["Stable"])
        self.admin.unbind()
        self.admin = self._connect_admin()
        ok, entries = self._search(self.admin, dn, "(objectClass=*)",
                                   scope=ldap3.BASE, attributes=["sn"])
        self.assertTrue(ok, self.admin.result)
        self.assertEqual(entries[0]["attributes"]["sn"], ["Stable"])

    # ------------------------------------------------------------ 文档化缺口

    def test_x01_extended_whoami_documented_gap(self):
        """WhoAmI 扩展操作：真实 OpenLDAP 支持，模拟层明确 53。"""
        if self.is_real:
            ok = self.admin.extended("1.3.6.1.4.1.4203.1.11.3")
            self.assertTrue(ok, self.admin.result)
            self.assertEqual(self.admin.result["result"], 0)
        else:
            ok = self.admin.extended("1.3.6.1.4.1.4203.1.11.3")
            self.assertFalse(ok)
            self.assertEqual(self.admin.result["result"], 53)


if __name__ == "__main__":
    unittest.main()
