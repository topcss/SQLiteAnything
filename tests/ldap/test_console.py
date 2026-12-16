"""控制台 LDAP 只读浏览 API + 静态页面：概览、条目列表、base 过滤与错误形态。"""
from __future__ import annotations

import unittest

from server.daemon import Server
from server.ldap import LdapMiddleware
from tests.console.helper import ConsoleTestServer
from tests.ldap.helper import LdapTestClient


class LdapConsoleTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls) -> None:
        cls.server = ConsoleTestServer()
        # 同进程 + 同 data_dir：控制台通过 find_live_ldap 复用运行中的引擎
        cls.ldap = LdapMiddleware({"data_dir": cls.server.tmp, "port": 0})
        cls.ldap_server = Server(cls.ldap, bind="127.0.0.1", port=0)
        cls.ldap.port = cls.ldap_server.start()
        client = LdapTestClient(cls.ldap.port)
        client.bind("", "")
        assert client.add("dc=console", {
            "objectClass": ["top", "domain"], "dc": ["console"]}).result_code == 0
        assert client.add("cn=alice,dc=console", {
            "objectClass": ["person"], "cn": ["alice"],
            "sn": ["Smith"], "mail": ["alice@example.com"]}).result_code == 0
        client.close()

    @classmethod
    def tearDownClass(cls) -> None:
        cls.ldap_server.shutdown()
        cls.server.stop()

    def test_overview(self):
        status, payload = self.server.api("GET", "/api/ldap/overview")
        self.assertEqual(status, 200, payload)
        data = payload["data"]
        self.assertTrue(data["running"])
        self.assertEqual(data["entries"], 2)
        self.assertEqual(data["port"], self.ldap.port)
        self.assertEqual(data["dataFile"], "ldap.db")
        self.assertEqual(data["namingContexts"], "dc=example,dc=com")

    def test_entries_list(self):
        status, payload = self.server.api("GET", "/api/ldap/entries")
        self.assertEqual(status, 200, payload)
        data = payload["data"]
        self.assertEqual(data["total"], 2)
        dns = sorted(item["dn"] for item in data["entries"])
        self.assertEqual(dns, ["cn=alice,dc=console", "dc=console"])
        alice = next(item for item in data["entries"] if item["dn"].startswith("cn="))
        self.assertEqual(alice["attributes"]["cn"], ["alice"])
        self.assertEqual(alice["attributes"]["mail"], ["alice@example.com"])
        self.assertEqual(alice["parent"], "dc=console")

    def test_entries_base_filter_and_limit(self):
        status, payload = self.server.api("GET", "/api/ldap/entries",
                                          query={"base": "dc=console", "limit": 1})
        self.assertEqual(status, 200, payload)
        data = payload["data"]
        self.assertEqual(data["total"], 2)
        self.assertEqual(len(data["entries"]), 1)

    def test_entries_invalid_base(self):
        status, payload = self.server.api("GET", "/api/ldap/entries",
                                          query={"base": "not-a-dn"})
        self.assertEqual(status, 400)
        self.assertEqual(payload["error"]["code"], "InvalidDNSyntax")

    def test_entries_bad_limit(self):
        status, payload = self.server.api("GET", "/api/ldap/entries",
                                          query={"limit": "abc"})
        self.assertEqual(status, 400)

    def test_static_page_asset_served(self):
        status, headers, body = self.server.request("GET", "/ldap/index.js")
        self.assertEqual(status, 200)
        self.assertIn("javascript", headers["content-type"])
        self.assertIn(b"/api/ldap/overview", body)


if __name__ == "__main__":
    unittest.main()
