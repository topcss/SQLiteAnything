"""LDAP E2E：真 ``ldap3`` 客户端连 ``python main.py serve`` 子进程跑完整流程。

与 ``tests/ldap/`` 的区别：那边进程内起 ``Server`` + 手写 BER 报文；这里走真实
``config.jsonc`` / 子进程 / 真实端口，用官方 ``ldap3`` 客户端（临时 venv 安装，
本机实测版本 2.9.1）验证「装个 ldap3 就能连」以及重启后条目仍在。

缺少 ``ldap3`` 时整类跳过；安装方式见 ``docs/ldap.md`` 第 8 节。
"""
from __future__ import annotations

import importlib.util
import tempfile
import time
import unittest

from tests.e2e.harness import (
    ServeProcess, free_port, poll_until, remove_tree, unique, wait_stable,
)

_MISSING = importlib.util.find_spec("ldap3") is None

if not _MISSING:  # pragma: no branch
    import ldap3

ADMIN_DN = "cn=admin,dc=example,dc=org"
ADMIN_PASSWORD = "s3cret"
BASE_DN = "dc=example,dc=org"


@unittest.skipIf(_MISSING, "缺少 ldap3（临时 venv: pip install ldap3==2.9.1）")
class Ldap3E2E(unittest.TestCase):
    @classmethod
    def setUpClass(cls) -> None:
        cls.tmp = tempfile.mkdtemp(prefix="sqliteany_e2e_ldap_")
        cls.serve = ServeProcess(
            {"ldap": free_port()}, cls.tmp, verbose=True,
            service_options={"ldap": {
                "admin_dn": ADMIN_DN,
                "admin_password": ADMIN_PASSWORD,
                "naming_contexts": BASE_DN,
            }},
        )
        try:
            cls.serve.start("ldap")
        except Exception:
            cls.serve.stop()
            remove_tree(cls.tmp)
            raise
        cls.log = cls.serve.logs["ldap"]
        cls.port = cls.serve.port("ldap")
        admin = cls._admin()

        def seed():
            if not admin.add("dc=org", ["top", "domain"], {"dc": "org"}):
                if admin.result.get("result") != 68:
                    return False
            if not admin.add(BASE_DN, ["top", "domain"], {"dc": "example"}):
                if admin.result.get("result") != 68:
                    return False
            return True

        poll_until(seed, timeout=10, message="创建 namingContext 失败\n"
                   + cls.serve.diagnostics())
        admin.unbind()

    @classmethod
    def tearDownClass(cls) -> None:
        try:
            cls.serve.stop()
        finally:
            time.sleep(0.2)
            remove_tree(cls.tmp)

    @classmethod
    def _server(cls):
        return ldap3.Server("127.0.0.1", port=cls.port, get_info=ldap3.NONE,
                            connect_timeout=5)

    @classmethod
    def _admin(cls):
        conn = ldap3.Connection(
            cls._server(), user=ADMIN_DN, password=ADMIN_PASSWORD,
            authentication=ldap3.SIMPLE, auto_bind=True, receive_timeout=8)
        return conn

    def setUp(self) -> None:
        self.prefix = unique("e2e").replace("-", "")
        self.ou = f"ou={self.prefix},{BASE_DN}"
        wait_stable(self.log.baseline)
        self.conn_base, self.disc_base = self.log.baseline()
        self.admin = self._admin()
        self.assertTrue(self.admin.add(
            self.ou, ["top", "organizationalUnit"], {"ou": self.prefix}),
            self.admin.result)

    def tearDown(self) -> None:
        try:
            # 清理本用例在 ou 下的东西（叶子优先）
            if self.admin.bound:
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
            self.admin.unbind()
        except Exception:
            pass

    def _add_person(self, conn, cn: str, **extra):
        dn = f"cn={cn},{self.ou}"
        attrs = {"cn": [cn], "sn": ["Smith"], "uid": [cn]}
        attrs.update(extra)
        self.assertTrue(conn.add(dn, ["top", "person"], attrs), conn.result)
        return dn

    def _search(self, conn, base, filt, **kwargs):
        ok = conn.search(base, filt, search_scope=kwargs.pop("scope", ldap3.SUBTREE),
                         attributes=kwargs.pop("attributes", ["*"]), **kwargs)
        entries = [item for item in conn.response
                   if item.get("type") == "searchResEntry"]
        return ok, entries

    # ------------------------------------------------------------ C: 连接/认证

    def test_c01_bind_root_dse_and_anonymous(self):
        # 匿名 bind + Root DSE
        anon = ldap3.Connection(self._server(), authentication=ldap3.ANONYMOUS,
                                auto_bind=True, receive_timeout=8)
        try:
            ok, entries = self._search(
                anon, "", "(objectClass=*)", scope=ldap3.BASE,
                attributes=["namingContexts", "supportedLDAPVersion", "vendorName"])
            self.assertTrue(ok, anon.result)
            self.assertEqual(len(entries), 1)
            self.assertEqual(entries[0]["dn"], "")
            attrs = {k.lower(): v for k, v in entries[0]["attributes"].items()}
            self.assertIn(BASE_DN, [v.lower() for v in attrs["namingcontexts"]])
            self.assertEqual(attrs["supportedldapversion"], ["3"])
            self.assertTrue(attrs["vendorname"])
        finally:
            anon.unbind()

        # 管理员 bind 成功
        admin = self._admin()
        self.assertTrue(admin.bound)
        admin.unbind()

        # 密码错 -> 49 invalidCredentials
        bad = ldap3.Connection(self._server(), user=ADMIN_DN, password="wrong",
                               authentication=ldap3.SIMPLE, receive_timeout=8)
        self.assertFalse(bad.bind())
        self.assertEqual(bad.result["result"], 49)
        bad.unbind()

    def test_c02_anonymous_write_denied(self):
        anon = ldap3.Connection(self._server(), authentication=ldap3.ANONYMOUS,
                                auto_bind=True, receive_timeout=8)
        try:
            ok = anon.add(f"cn=denied,{self.ou}", ["top", "person"],
                          {"cn": ["denied"], "sn": ["X"]})
            self.assertFalse(ok)
            self.assertEqual(anon.result["result"], 50)
        finally:
            anon.unbind()

    def test_c03_connection_counts_and_unbind(self):
        conn = self._admin()
        conn.unbind()
        poll_until(lambda: self.log.connected() - self.conn_base >= 1,
                   timeout=5, message="连接日志没有增加\n" + self.serve.diagnostics())
        poll_until(lambda: self.log.disconnected() - self.disc_base >= 1,
                   timeout=5, message="断开日志没有增加\n" + self.serve.diagnostics())
        self.assertTrue(self.serve.alive())

    # ------------------------------------------------------------ M: 元数据/写流程

    def test_m01_add_search_modify_compare_delete(self):
        dn = self._add_person(self.admin, "alice", sn=["Smith"],
                              mail=["alice@example.com"],
                              description=["engineer"])

        # 重复 add -> 68
        self.assertFalse(self.admin.add(dn, ["top", "person"],
                                        {"cn": ["alice"], "sn": ["Smith"]}))
        self.assertEqual(self.admin.result["result"], 68)

        # subtree + and/equality 过滤器
        ok, entries = self._search(
            self.admin, self.ou, "(&(objectClass=person)(sn=Smith)(uid=alice))")
        self.assertTrue(ok, self.admin.result)
        self.assertEqual([item["dn"] for item in entries], [dn])
        attrs = {k.lower(): v for k, v in entries[0]["attributes"].items()}
        self.assertEqual(attrs["mail"], ["alice@example.com"])

        # one / base scope
        ok, entries = self._search(self.admin, self.ou, "(objectClass=*)",
                                   scope=ldap3.LEVEL, attributes=["1.1"])
        self.assertEqual([item["dn"] for item in entries], [dn])
        ok, entries = self._search(self.admin, dn, "(objectClass=*)",
                                   scope=ldap3.BASE, attributes=["uid"])
        self.assertEqual(len(entries), 1)
        self.assertEqual(entries[0]["attributes"]["uid"], ["alice"])

        # compare: 6 compareTrue / 5 compareFalse
        self.assertTrue(self.admin.compare(dn, "sn", "smith"))
        self.assertFalse(self.admin.compare(dn, "sn", "Jones"))
        self.assertEqual(self.admin.result["result"], 5)

        # modify: add value, replace attr, delete whole attr
        self.assertTrue(self.admin.modify(dn, {
            "mail": [(ldap3.MODIFY_ADD, ["alice2@example.com"])],
            "sn": [(ldap3.MODIFY_REPLACE, ["Jones"])],
            "description": [(ldap3.MODIFY_DELETE, [])],
        }), self.admin.result)
        self.assertTrue(self.admin.compare(dn, "sn", "Jones"))
        self.assertFalse(self.admin.compare(dn, "description", "engineer"))
        ok, entries = self._search(self.admin, dn, "(objectClass=*)",
                                   scope=ldap3.BASE, attributes=["mail"])
        self.assertEqual(sorted(entries[0]["attributes"]["mail"]),
                         ["alice2@example.com", "alice@example.com"])

        # modify_dn: 重命名 + 移动
        new_rdn = "cn=alicia"
        self.assertTrue(self.admin.modify_dn(dn, new_rdn, delete_old_dn=True),
                        self.admin.result)
        renamed = f"{new_rdn},{self.ou}"
        ok, entries = self._search(self.admin, renamed, "(objectClass=*)",
                                   scope=ldap3.BASE)
        self.assertEqual(len(entries), 1)
        self.assertEqual(entries[0]["attributes"]["cn"], ["alicia"])

        # 非叶子不能删 -> 66；删叶子成功
        self.assertFalse(self.admin.delete(self.ou))
        self.assertEqual(self.admin.result["result"], 66)
        self.assertTrue(self.admin.delete(renamed), self.admin.result)
        ok, entries = self._search(self.admin, renamed, "(objectClass=*)",
                                   scope=ldap3.BASE)
        self.assertFalse(ok)
        self.assertEqual(self.admin.result["result"], 32)

    def test_m02_modify_dn_move_subtree(self):
        sub = f"ou=sub-{self.prefix},{self.ou}"
        self.assertTrue(self.admin.add(sub, ["top", "organizationalUnit"],
                                       {"ou": f"sub-{self.prefix}"}))
        kid_dn = f"cn=kid,{sub}"
        self.assertTrue(self.admin.add(kid_dn, ["top", "person"],
                                       {"cn": ["kid"], "sn": ["Smith"]}),
                        self.admin.result)
        target = f"ou=sub2-{self.prefix},{self.ou}"
        self.assertTrue(self.admin.modify_dn(
            sub, f"ou=sub2-{self.prefix}", delete_old_dn=True), self.admin.result)
        ok, entries = self._search(self.admin, target, "(objectClass=*)",
                                   scope=ldap3.SUBTREE, attributes=["1.1"])
        self.assertTrue(ok, self.admin.result)
        self.assertEqual(sorted(item["dn"] for item in entries),
                         sorted([target, f"cn=kid,{target}"]))

    def test_m03_errors_and_syntax(self):
        # 缺 objectClass（modify 删掉）-> 65；不存在父 -> 32；语法错 -> 34
        dn = self._add_person(self.admin, "select", mail=["sel@example.com"])
        self.assertFalse(self.admin.modify(
            dn, {"objectClass": [(ldap3.MODIFY_DELETE, [])]}))
        self.assertEqual(self.admin.result["result"], 65)
        self.assertFalse(self.admin.add(
            f"cn=x,ou=missing-{self.prefix},{self.ou}", ["top", "person"],
            {"cn": ["x"], "sn": ["y"]}))
        self.assertEqual(self.admin.result["result"], 32)
        lenient = ldap3.Connection(self._server(), user=ADMIN_DN,
                                   password=ADMIN_PASSWORD,
                                   authentication=ldap3.SIMPLE, auto_bind=True,
                                   check_names=False, receive_timeout=8)
        try:
            self.assertFalse(lenient.add("not-a-dn", ["top", "person"],
                                         {"cn": ["x"], "sn": ["y"]}))
            self.assertEqual(lenient.result["result"], 34)
        finally:
            lenient.unbind()

        # 属性选择：只返回指定属性；1.1 不返回属性
        ok, entries = self._search(self.admin, dn, "(objectClass=*)",
                                   scope=ldap3.BASE, attributes=["uid"])
        self.assertTrue(ok)
        self.assertEqual({k.lower() for k in entries[0]["attributes"]}, {"uid"})

        # 不支持的过滤器（approx）-> 53
        ok = self.admin.search(self.ou, "(sn~=Smith)",
                               search_scope=ldap3.SUBTREE, attributes=["1.1"])
        self.assertFalse(ok)
        self.assertEqual(self.admin.result["result"], 53)

    def test_m04_extended_starttls_unwilling(self):
        self.assertFalse(self.admin.extended("1.3.6.1.4.1.1466.20037"))
        self.assertEqual(self.admin.result["result"], 53)
        self.assertTrue(self.admin.bound, "ExtendedResponse 失败不应断开连接")

    # ------------------------------------------------------------ D: 持久化/重启

    def test_d01_entries_survive_restart(self):
        dn = self._add_person(self.admin, "persist", sn=["Stable"])
        self.admin.unbind()

        self.serve.restart()
        self.port = self.serve.port("ldap")
        self.log = self.serve.logs["ldap"]
        wait_stable(self.log.baseline)
        self.conn_base, self.disc_base = self.log.baseline()
        self.admin = self._admin()

        ok, entries = self._search(self.admin, dn, "(objectClass=*)",
                                   scope=ldap3.BASE)
        self.assertTrue(ok, self.admin.result)
        self.assertEqual(len(entries), 1)
        self.assertEqual(entries[0]["attributes"]["sn"], ["Stable"])


if __name__ == "__main__":
    unittest.main()
