"""QoS 2：入站/出站四步握手、重复包去重、retained/will 与错误路径。"""
from __future__ import annotations

import unittest

from tests.mqtt.helper import (
    MqttTestServer,
    build_pubcomp,
    build_pubrec,
    build_pubrel,
    outcome,
    packet,
    wait_until,
)


class BrokerCase(unittest.TestCase):
    server_kwargs: dict = {}

    @classmethod
    def setUpClass(cls) -> None:
        cls.server = MqttTestServer(**cls.server_kwargs)

    @classmethod
    def tearDownClass(cls) -> None:
        cls.server.stop()

    def setUp(self) -> None:
        self.clients = []
        self._seq = 0

    def tearDown(self) -> None:
        for client in self.clients:
            client.close()

    def client(self):
        client = self.server.client()
        self.clients.append(client)
        return client

    def name(self, prefix: str) -> str:
        self._seq += 1
        return f"q2-{self._testMethodName[:24]}-{prefix}-{self._seq}"

    def connected(self, prefix: str = "c", **kwargs):
        client = self.client()
        client.connect(self.name(prefix), **kwargs)
        return client

    def subscriber(self, topic_filter: str, qos: int = 0, client_id: str | None = None):
        sub = self.client()
        sub.connect(client_id or self.name("sub"))
        _, codes = sub.subscribe([(topic_filter, qos)])
        self.assertEqual(codes, [qos])
        return sub

    def ack_outbound_qos2(self, sub, message: dict) -> int:
        """订阅者完成一次出站 QoS 2：PUBREC → PUBREL → PUBCOMP。"""
        self.assertEqual(message["qos"], 2)
        packet_id = message["packet_id"]
        self.assertNotEqual(packet_id, 0)
        sub.pubrec(packet_id)
        self.assertEqual(sub.read_pubrel(), packet_id)
        sub.pubcomp(packet_id)
        return packet_id


class InboundQos2Tests(BrokerCase):
    def test_inbound_qos2_four_step_handshake(self):
        sub = self.subscriber("q2/in/basic", qos=1)
        pub = self.connected("pub")
        pub.publish("q2/in/basic", b"hello", qos=2, packet_id=7)
        self.assertEqual(pub.read_pubrec(), 7)
        # 投递按 min(2, 授予 1) = 1
        message = sub.read_publish()
        self.assertEqual((message["payload"], message["qos"]), (b"hello", 1))
        sub.puback(message["packet_id"])
        # PUBREL → PUBCOMP，连接继续保持可用
        pub.pubrel(7)
        self.assertEqual(pub.read_pubcomp(), 7)
        pub.ping()

    def test_inbound_qos2_to_qos2_subscriber(self):
        sub = self.subscriber("q2/in/full", qos=2)
        pub = self.connected("pub")
        pub.publish("q2/in/full", b"payload", qos=2, packet_id=11)
        self.assertEqual(pub.read_pubrec(), 11)
        message = sub.read_publish()
        self.assertEqual((message["payload"], message["qos"]), (b"payload", 2))
        self.ack_outbound_qos2(sub, message)
        pub.pubrel(11)
        self.assertEqual(pub.read_pubcomp(), 11)
        pub.ping()

    def test_inbound_qos2_duplicate_publish_not_redelivered(self):
        sub = self.subscriber("q2/in/dup", qos=0)
        pub = self.connected("pub")
        pub.publish("q2/in/dup", b"first", qos=2, packet_id=42)
        self.assertEqual(pub.read_pubrec(), 42)
        self.assertEqual(sub.read_publish()["payload"], b"first")

        # 同一个 packet id 的重复 PUBLISH（DUP=1）：只重发 PUBREC，不再投递
        pub.publish("q2/in/dup", b"first", qos=2, dup=True, packet_id=42)
        self.assertEqual(pub.read_pubrec(), 42)
        self.assertTrue(sub.expect_no_packet(0.4),
                        "重复的 QoS 2 PUBLISH 不应再次投递")

        pub.pubrel(42)
        self.assertEqual(pub.read_pubcomp(), 42)

        # PUBCOMP 之后同 id 视为新消息
        pub.publish("q2/in/dup", b"second", qos=2, packet_id=42)
        self.assertEqual(pub.read_pubrec(), 42)
        self.assertEqual(sub.read_publish()["payload"], b"second")
        pub.pubrel(42)
        self.assertEqual(pub.read_pubcomp(), 42)

    def test_inbound_qos2_duplicate_pubrel_gets_pubcomp_again(self):
        sub = self.subscriber("q2/in/pubrel", qos=0)
        pub = self.connected("pub")
        pub.publish("q2/in/pubrel", b"once", qos=2, packet_id=9)
        self.assertEqual(pub.read_pubrec(), 9)
        self.assertEqual(sub.read_publish()["payload"], b"once")
        pub.pubrel(9)
        self.assertEqual(pub.read_pubcomp(), 9)
        # 重复 PUBREL：仍然回 PUBCOMP，不重复投递
        pub.pubrel(9)
        self.assertEqual(pub.read_pubcomp(), 9)
        self.assertTrue(sub.expect_no_packet(0.4))
        pub.ping()

    def test_unknown_pubrel_gets_pubcomp(self):
        client = self.connected("pub")
        client.sendraw(build_pubrel(321))
        self.assertEqual(client.read_pubcomp(), 321)
        client.ping()

    def test_inbound_qos2_publish_packet_id_zero_disconnects(self):
        pub = self.connected("pub")
        pub.publish("q2/in/zero", b"x", qos=2, packet_id=0)
        status, _ = outcome(pub)
        self.assertEqual(status, "closed")


class OutboundQos2Tests(BrokerCase):
    def test_subscribe_grants_qos2_and_mixed_codes(self):
        sub = self.client()
        sub.connect(self.name("sub"))
        _, codes = sub.subscribe([("q2/g/a", 0), ("q2/g/b", 1), ("q2/g/c", 2)])
        self.assertEqual(codes, [0, 1, 2])

    def test_subscription_qos2_survives_persistent_reconnect(self):
        client_id = self.name("persist")
        first = self.client()
        first.connect(client_id, clean=False)
        self.assertEqual(first.subscribe([("q2/persist/#", 2)])[1], [2])
        first.disconnect()
        self.assertTrue(wait_until(
            lambda: client_id not in self.server.middleware.online_ids()))

        second = self.client()
        present, code = second.connect(client_id, clean=False)
        self.assertEqual((present, code), (True, 0))
        pub = self.connected("pub")
        pub.publish("q2/persist/topic", b"after", qos=2, packet_id=15)
        self.assertEqual(pub.read_pubrec(), 15)
        message = second.read_publish()
        self.assertEqual((message["payload"], message["qos"]), (b"after", 2))
        self.ack_outbound_qos2(second, message)
        pub.pubrel(15)
        self.assertEqual(pub.read_pubcomp(), 15)

    def test_outbound_qos2_full_handshake_and_pending_cleared(self):
        client_id = self.name("sub")
        sub = self.subscriber("q2/out/basic", qos=2, client_id=client_id)
        pub = self.connected("pub")
        pub.publish("q2/out/basic", b"one", qos=2, packet_id=21)
        self.assertEqual(pub.read_pubrec(), 21)
        message = sub.read_publish()
        self.assertEqual((message["payload"], message["qos"]), (b"one", 2))
        packet_id = self.ack_outbound_qos2(sub, message)
        pub.pubrel(21)
        self.assertEqual(pub.read_pubcomp(), 21)
        handler = self.server.middleware._sessions.get(client_id)
        self.assertIsNotNone(handler)
        self.assertTrue(wait_until(lambda: packet_id not in handler.pending),
                        "PUBCOMP 后出站 pending 应清空")
        sub.ping()

    def test_outbound_qos2_duplicate_pubrec_resends_pubrel(self):
        sub = self.subscriber("q2/out/dup-pubrec", qos=2)
        pub = self.connected("pub")
        pub.publish("q2/out/dup-pubrec", b"two", qos=2, packet_id=22)
        self.assertEqual(pub.read_pubrec(), 22)
        message = sub.read_publish()
        packet_id = message["packet_id"]
        sub.pubrec(packet_id)
        self.assertEqual(sub.read_pubrel(), packet_id)
        # 重复 PUBREC：重发同 id 的 PUBREL，不重复投递
        sub.pubrec(packet_id)
        self.assertEqual(sub.read_pubrel(), packet_id)
        sub.pubcomp(packet_id)
        pub.pubrel(22)
        self.assertEqual(pub.read_pubcomp(), 22)
        self.assertTrue(sub.expect_no_packet(0.4))
        sub.ping()

    def test_unknown_pubrec_gets_pubrel(self):
        client = self.connected("sub")
        client.sendraw(build_pubrec(555))
        self.assertEqual(client.read_pubrel(), 555)
        client.ping()

    def test_duplicate_and_unknown_pubcomp_ignored(self):
        sub = self.subscriber("q2/out/pubcomp", qos=2)
        pub = self.connected("pub")
        pub.publish("q2/out/pubcomp", b"three", qos=2, packet_id=23)
        self.assertEqual(pub.read_pubrec(), 23)
        message = sub.read_publish()
        packet_id = self.ack_outbound_qos2(sub, message)
        sub.pubcomp(packet_id)       # 重复 PUBCOMP
        sub.sendraw(build_pubcomp(999))  # 未知 id
        self.assertTrue(sub.expect_no_packet(0.4))
        sub.ping()
        pub.pubrel(23)
        self.assertEqual(pub.read_pubcomp(), 23)

    def test_qos_min_matrix(self):
        sub = self.subscriber("q2/min/topic", qos=2)
        pub = self.connected("pub")

        pub.publish("q2/min/topic", b"q0", qos=0)
        got = sub.read_publish()
        self.assertEqual((got["payload"], got["qos"]), (b"q0", 0))

        pid = pub.publish("q2/min/topic", b"q1", qos=1)
        self.assertEqual(pub.read_puback(), pid)
        got = sub.read_publish()
        self.assertEqual((got["payload"], got["qos"]), (b"q1", 1))
        sub.puback(got["packet_id"])

        pub.publish("q2/min/topic", b"q2", qos=2, packet_id=33)
        self.assertEqual(pub.read_pubrec(), 33)
        got = sub.read_publish()
        self.assertEqual((got["payload"], got["qos"]), (b"q2", 2))
        self.ack_outbound_qos2(sub, got)
        pub.pubrel(33)
        self.assertEqual(pub.read_pubcomp(), 33)

    def test_retained_qos2_stored_and_replayed_with_min(self):
        pub = self.connected("pub")
        pub.publish("q2/retained/state", b"on", qos=2, retain=True, packet_id=51)
        self.assertEqual(pub.read_pubrec(), 51)
        pub.pubrel(51)
        self.assertEqual(pub.read_pubcomp(), 51)

        stored = self.server.middleware.engine.retained_get("q2/retained/state")
        self.assertIsNotNone(stored)
        self.assertEqual((stored["payload"], stored["qos"]), (b"on", 2))

        sub2 = self.subscriber("q2/retained/state", qos=2)
        replayed = sub2.read_publish()
        self.assertEqual((replayed["payload"], replayed["qos"]), (b"on", 2))
        self.assertTrue(replayed["retain"])
        self.ack_outbound_qos2(sub2, replayed)

        sub1 = self.subscriber("q2/retained/state", qos=1)
        replayed = sub1.read_publish()
        self.assertEqual((replayed["payload"], replayed["qos"]), (b"on", 1))
        self.assertTrue(replayed["retain"])
        sub1.puback(replayed["packet_id"])

        sub0 = self.subscriber("q2/retained/state", qos=0)
        replayed = sub0.read_publish()
        self.assertEqual((replayed["payload"], replayed["qos"]), (b"on", 0))
        self.assertTrue(replayed["retain"])

    def test_will_qos2_delivered_and_retained(self):
        topic = "q2/will/gone"
        watcher = self.subscriber(topic, qos=2)
        subject = self.client()
        subject.connect(self.name("will"), will={
            "topic": topic, "payload": b"offline", "qos": 2, "retain": True})
        subject.close()

        message = watcher.read_publish(3)
        self.assertEqual((message["payload"], message["qos"]), (b"offline", 2))
        # 实时转发 retain=0，但保留消息按 will 的 qos=2 落库
        self.assertFalse(message["retain"])
        self.ack_outbound_qos2(watcher, message)
        self.assertTrue(wait_until(
            lambda: self.server.middleware.engine.retained_get(topic) is not None))
        stored = self.server.middleware.engine.retained_get(topic)
        self.assertEqual((stored["payload"], stored["qos"]), (b"offline", 2))

        late = self.subscriber(topic, qos=2)
        replayed = late.read_publish()
        self.assertEqual((replayed["payload"], replayed["qos"]), (b"offline", 2))
        self.assertTrue(replayed["retain"])
        self.ack_outbound_qos2(late, replayed)


class Qos2ErrorPathTests(BrokerCase):
    def test_pubrel_flags_must_be_0010(self):
        client = self.connected("bad-pubrel")
        # 0x60 = PUBREL 标志位 0000（应为 0010）
        client.sendraw(packet(0x60, b"\x00\x01"))
        status, _ = outcome(client)
        self.assertEqual(status, "closed")

    def test_pubrec_pubcomp_puback_flags_must_be_zero(self):
        for first in (0x41, 0x51, 0x71):
            with self.subTest(first=hex(first)):
                client = self.connected(f"bad-flags-{first:x}")
                client.sendraw(packet(first, b"\x00\x01"))
                status, _ = outcome(client)
                self.assertEqual(status, "closed")

    def test_ack_packet_id_zero_disconnects(self):
        cases = (
            (0x40, "PUBACK"),
            (0x50, "PUBREC"),
            (0x62, "PUBREL"),
            (0x70, "PUBCOMP"),
        )
        for first, name in cases:
            with self.subTest(packet=name):
                client = self.connected(f"zero-{name}")
                client.sendraw(packet(first, b"\x00\x00"))
                status, _ = outcome(client)
                self.assertEqual(status, "closed")

    def test_ack_truncated_body_disconnects(self):
        for first, name in ((0x50, "PUBREC"), (0x62, "PUBREL"), (0x70, "PUBCOMP")):
            with self.subTest(packet=name):
                client = self.connected(f"short-{name}")
                client.sendraw(packet(first, b"\x01"))
                status, _ = outcome(client)
                self.assertEqual(status, "closed")

    def test_qos1_puback_unknown_id_is_ignored(self):
        pub = self.connected("qos1-pub")
        pub.publish("q2/err/q1", b"x", qos=1, packet_id=5)
        self.assertEqual(pub.read_puback(), 5)
        pub.puback(9999)
        pub.ping()


if __name__ == "__main__":
    unittest.main()
