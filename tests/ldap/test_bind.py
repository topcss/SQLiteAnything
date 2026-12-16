"""Bind / Root DSE / Extended / Abandon / Unbind / TCP 分包粘包用例。"""
from __future__ import annotations

import unittest

from tests.ldap.helper import (
    AUTH_METHOD_NOT_SUPPORTED, INVALID_CREDENTIALS, INVALID_DN_SYNTAX,
    PROTOCOL_ERROR, SUCCESS, UNWILLING_TO_PERFORM, LdapTestServer, add_op,
    bind_op, bind_sasl_op, control, controls, f_present, message, search_op,
    unbind_op,
)

ADMIN_DN = "cn=admin,dc=example,dc=com"
ADMIN_PASSWORD = "s3cret"


class BindTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls) -> None:
        cls.server = LdapTestServer(admin_dn=ADMIN_DN, admin_password=ADMIN_PASSWORD)

    @classmethod
    def tearDownClass(cls) -> None:
        cls.server.stop()

    def test_anonymous_bind_success(self):
        with self.server.client() as client:
            resp = client.bind("", "")
            self.assertEqual(resp.op_tag, 0x61)
            self.assertEqual(resp.result_code, SUCCESS)

    def test_admin_bind_success(self):
        with self.server.client() as client:
            resp = client.bind(ADMIN_DN, ADMIN_PASSWORD)
            self.assertEqual(resp.result_code, SUCCESS)

    def test_admin_bind_dn_case_insensitive(self):
        with self.server.client() as client:
            resp = client.bind("CN=Admin, DC=Example, DC=Com", ADMIN_PASSWORD)
            self.assertEqual(resp.result_code, SUCCESS)

    def test_wrong_password_invalid_credentials(self):
        with self.server.client() as client:
            resp = client.bind(ADMIN_DN, "wrong")
            self.assertEqual(resp.result_code, INVALID_CREDENTIALS)
            # 失败的 bind 不影响连接：重新匿名 bind 仍可用
            resp = client.bind("", "")
            self.assertEqual(resp.result_code, SUCCESS)

    def test_empty_dn_with_password_rejected(self):
        with self.server.client() as client:
            resp = client.bind("", "some-password")
            self.assertEqual(resp.result_code, INVALID_CREDENTIALS)

    def test_non_admin_dn_invalid_credentials(self):
        with self.server.client() as client:
            resp = client.bind("cn=nobody,dc=example,dc=com", "s3cret")
            self.assertEqual(resp.result_code, INVALID_CREDENTIALS)

    def test_admin_dn_without_password_rejected(self):
        with self.server.client() as client:
            resp = client.bind(ADMIN_DN, "")
            self.assertEqual(resp.result_code, INVALID_CREDENTIALS)

    def test_invalid_bind_dn_syntax(self):
        with self.server.client() as client:
            resp = client.bind("not-a-dn", "x")
            self.assertEqual(resp.result_code, INVALID_DN_SYNTAX)

    def test_sasl_auth_method_not_supported(self):
        with self.server.client() as client:
            resp = client.request(bind_sasl_op())
            self.assertEqual(resp.op_tag, 0x61)
            self.assertEqual(resp.result_code, AUTH_METHOD_NOT_SUPPORTED)

    def test_bind_version_2_protocol_error(self):
        with self.server.client() as client:
            resp = client.bind("", "", version=2)
            self.assertEqual(resp.result_code, PROTOCOL_ERROR)

    def test_bind_responds_with_same_message_id(self):
        with self.server.client() as client:
            resp = client.request(bind_op("", ""), message_id=77)
            self.assertEqual(resp.message_id, 77)

    def test_message_with_controls_is_accepted(self):
        with self.server.client() as client:
            ctrls = controls(control("1.2.840.113556.1.4.417", critical=False))
            resp = client.request(bind_op("", ""), controls_bytes=ctrls)
            self.assertEqual(resp.result_code, SUCCESS)

    def test_abandon_has_no_response_and_connection_usable(self):
        with self.server.client() as client:
            client.abandon(12345)
            self.assertTrue(client.expect_no_message(), "AbandonRequest 不应有响应")
            resp = client.bind("", "")
            self.assertEqual(resp.result_code, SUCCESS)

    def test_unbind_closes_connection(self):
        client = self.server.client()
        try:
            client.sendraw(message(client.next_id(), unbind_op()))
            self.assertTrue(client.expect_closed())
        finally:
            client.close()


class ExtendedTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls) -> None:
        cls.server = LdapTestServer()

    @classmethod
    def tearDownClass(cls) -> None:
        cls.server.stop()

    def test_start_tls_unwilling(self):
        with self.server.client() as client:
            resp = client.extended("1.3.6.1.4.1.1466.20037")
            self.assertEqual(resp.result_code, UNWILLING_TO_PERFORM)
            self.assertIn("not supported", resp.diagnostic.lower())

    def test_whoami_unwilling(self):
        with self.server.client() as client:
            resp = client.extended("1.3.6.1.4.1.4203.1.11.3")
            self.assertEqual(resp.result_code, UNWILLING_TO_PERFORM)

    def test_unknown_extended_unwilling(self):
        with self.server.client() as client:
            resp = client.extended("1.2.3.4.5", b"payload")
            self.assertEqual(resp.result_code, UNWILLING_TO_PERFORM)


class OpenModeTests(unittest.TestCase):
    """没配置 admin 密码时：匿名可读写（与其它中间件空 auth 同口径）。"""

    @classmethod
    def setUpClass(cls) -> None:
        cls.server = LdapTestServer()

    @classmethod
    def tearDownClass(cls) -> None:
        cls.server.stop()

    def test_anonymous_can_add_in_open_mode(self):
        with self.server.client() as client:
            resp = client.add("dc=open", {
                "objectClass": ["top", "domain"],
                "dc": ["open"],
            })
            self.assertEqual(resp.result_code, SUCCESS)

    def test_non_empty_bind_fails_when_no_admin_configured(self):
        with self.server.client() as client:
            resp = client.bind("cn=admin,dc=example,dc=com", "x")
            self.assertEqual(resp.result_code, INVALID_CREDENTIALS)


class FramingTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls) -> None:
        cls.server = LdapTestServer()

    @classmethod
    def tearDownClass(cls) -> None:
        cls.server.stop()

    def test_fragmented_request_byte_by_byte(self):
        with self.server.client() as client:
            raw = message(1, bind_op("", ""))
            for byte in raw:
                client.sendraw(bytes([byte]))
            resp = client.read_message()
            self.assertEqual(resp.result_code, SUCCESS)

    def test_fragmented_long_form_length_request(self):
        with self.server.client() as client:
            # 300 字节密码：长度字段走长格式（>127），按 1 字节分片发
            raw = message(2, bind_op("", "x" * 300))
            self.assertGreater(len(raw), 127)
            for index in range(0, len(raw), 3):
                client.sendraw(raw[index:index + 3])
            resp = client.read_message()
            self.assertEqual(resp.result_code, INVALID_CREDENTIALS)

    def test_coalesced_messages_in_one_send(self):
        with self.server.client() as client:
            first = message(10, bind_op("", ""))
            second = message(11, search_op("", 0, f_present("objectClass"),
                                           ["namingContexts"]))
            client.sendraw(first + second)
            bind_resp = client.read_message()
            self.assertEqual((bind_resp.message_id, bind_resp.result_code), (10, SUCCESS))
            entry = client.read_message()
            done = client.read_message()
            self.assertEqual(entry.op_tag, 0x64)
            self.assertEqual((done.message_id, done.result_code), (11, SUCCESS))

    def test_long_form_response_length(self):
        with self.server.client() as client:
            client.bind("", "")
            long_value = "v" * 400
            dn = "cn=long,dc=example,dc=com"
            resp = client.add("dc=com", {
                "objectClass": ["top", "domain"], "dc": ["com"]})
            self.assertEqual(resp.result_code, SUCCESS)
            resp = client.add("dc=example,dc=com", {
                "objectClass": ["top", "domain"], "dc": ["example"]})
            self.assertEqual(resp.result_code, SUCCESS)
            resp = client.add(dn, {"objectClass": ["person"], "cn": ["long"],
                                   "description": [long_value]})
            self.assertEqual(resp.result_code, SUCCESS)
            entries, done = client.search(dn, 0, f_present("objectClass"), ["description"])
            self.assertEqual(done.result_code, SUCCESS)
            self.assertEqual(entries[0].attrs_lower["description"], [long_value])
            # 响应帧本身必须用了长格式长度（>127 字节）
            raw = entries[0].raw
            self.assertEqual(raw[0], 0x30)
            self.assertTrue(raw[1] & 0x80, "超过 127 字节的报文必须用长格式长度")

    def test_malformed_frame_closes_connection(self):
        client = self.server.client()
        client.sendraw(b"\x04\x00")  # 外层不是 SEQUENCE
        try:
            self.assertTrue(client.expect_closed())
        finally:
            client.close()
