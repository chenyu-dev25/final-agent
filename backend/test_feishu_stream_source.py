"""Synthetic protocol tests. No service, user data, or external connections."""
from __future__ import annotations

import json
import threading
import traceback
import unittest
from unittest.mock import Mock, patch

import feishu_stream_source as source


APP = "cli_synthetic"
SECRET = "synthetic-secret"
URL = "wss://msg-frontier-lf.feishu.cn/ws/v2?service_id=3&device_id=4&ticket=synthetic-ticket"


def _event(**changes):
    message = {
        "message_id": "om_test", "chat_id": "oc_test", "chat_type": "p2p",
        "create_time": "1700000000001", "message_type": "text",
        "content": json.dumps({"text": "请看文档"}), **changes,
    }
    return {
        "schema": "2.0",
        "header": {"event_type": "im.message.receive_v1", "app_id": APP, "token": "unused"},
        "event": {
            "sender": {"sender_type": "user", "sender_id": {"open_id": "ou_test"}},
            "message": message,
        },
    }


def _packet(body, kind="event", seq=0, total=1, key="delivery"):
    frame = source._frame_type()(SeqID=23, LogID=1234567890123, service=3,
                                 method=0 if kind == "pong" else 1, payload=body)
    for name, value in (("type", kind), ("message_id", key), ("trace_id", "trace"),
                        ("seq", str(seq)), ("sum", str(total))):
        frame.headers.add(key=name, value=value)
    return frame.SerializeToString()


class EventTests(unittest.TestCase):
    def test_text_has_only_inbox_fields(self):
        self.assertEqual(source._item(json.dumps(_event()), APP), {
            "messageId": "om_test", "sessionId": "oc_test", "groupName": "ou_test",
            "sender": "ou_test", "senderName": "ou_test", "direct": True, "text": "请看文档",
            "timestamp": 1700000000001, "mentioned": False,
        })

    def test_group_mention_keys_are_not_prefixes(self):
        event = _event(chat_type="group", content='{"text":"@_user_1 @_user_10 评审"}',
                       mentions=[{"key": "@_user_1", "name": "甲"}, {"key": "@_user_10", "name": "乙"}])
        item = source._item(json.dumps(event), APP)
        self.assertFalse(item["direct"])
        self.assertTrue(item["mentioned"])
        self.assertEqual(item["groupName"], "oc_test")
        self.assertEqual(item["text"], "@甲 @乙 评审")

    def test_post_keeps_lines_mentions_and_media_placeholders(self):
        post = {"title": "上线安排", "content": [
            [{"tag": "at", "user_id": "@_user_1"}, {"tag": "text", "text": " 看"},
             {"tag": "a", "text": "文档", "href": "https://example.invalid"}],
            [{"tag": "img", "image_key": "not-for-storage"}, {"tag": "media"}],
        ]}
        for variant in (post, {"zh_cn": post}, {"post": {"en_us": post}}):
            event = _event(content=json.dumps(variant), message_type="post",
                           mentions=[{"key": "@_user_1", "name": "甲"}])
            self.assertEqual(source._item(json.dumps(event), APP)["text"], "上线安排\n@甲 看文档\n[图片][视频]")

    def test_no_attachment_keys_or_card_payloads(self):
        for kind, text in (("file", "[文件]"), ("image", "[图片]"), ("media", "[视频]"),
                           ("audio", "[语音]"), ("interactive", "[消息卡片]"), ("other", "[其他消息]")):
            event = _event(message_type=kind, content='{"file_key":"not-for-storage"}')
            self.assertEqual(source._item(json.dumps(event), APP)["text"], text)

    def test_skip_bots_other_event_types_and_other_apps(self):
        for sender_type in ("app", "bot", "system"):
            event = _event()
            event["event"]["sender"]["sender_type"] = sender_type
            self.assertIsNone(source._item(json.dumps(event), APP))
        self.assertIsNone(source._item(json.dumps(_event()), "cli_other"))
        self.assertIsNone(source._item(b'{"header":{"event_type":"unrelated"}}', APP))


class StreamTests(unittest.TestCase):
    def setUp(self):
        self.stop = threading.Event()
        self.ready, self.receive = Mock(), Mock()
        tls = patch.object(source, "tls_context")
        self.tls = tls.start()
        self.addCleanup(tls.stop)
        api = patch.object(source, "HTTPSConnection")
        self.https = api.start()
        self.addCleanup(api.stop)
        self.conn = self.https.return_value
        self.response = self.conn.getresponse.return_value
        self.response.status = 200
        self.endpoint(URL)
        socket = patch("websockets.sync.client.connect")
        self.connect = socket.start()
        self.addCleanup(socket.stop)
        self.ws = self.connect.return_value.__enter__.return_value

    def endpoint(self, url):
        self.response.read.return_value = json.dumps({
            "code": 0, "data": {"URL": url, "ClientConfig": {"PingInterval": 60}},
        }).encode()

    def listen(self, *packets):
        queue = iter(packets)

        def recv(timeout):
            if not self.ready.called or not 0 < timeout <= 1:
                raise AssertionError("recv before ready or missing stop poll")
            packet = next(queue, None)
            if packet is None:
                self.stop.set()
                raise TimeoutError()
            if isinstance(packet, Exception):
                raise packet
            return packet

        self.ws.recv.side_effect = recv
        source.listen(APP, SECRET, self.stop, self.ready, self.receive)

    def test_discovery_ping_and_wire_ack_after_delivery(self):
        delivered = []
        self.receive.side_effect = lambda item: delivered.append((item["messageId"], self.ws.send.call_count))
        self.listen(_packet(json.dumps(_event()).encode()))
        self.https.assert_called_once_with("open.feishu.cn", timeout=5, context=self.tls.return_value)
        self.assertIs(self.connect.call_args.kwargs["ssl"], self.tls.return_value)
        self.tls.assert_called_once_with()
        self.assertEqual(self.conn.request.call_count, 1)
        self.assertEqual(self.conn.request.call_args.args, ("POST", "/callback/ws/endpoint"))
        self.assertEqual(json.loads(self.conn.request.call_args.kwargs["body"]),
                         {"AppID": APP, "AppSecret": SECRET})
        self.assertEqual(self.connect.call_args.args, (URL,))
        self.assertTrue(self.connect.call_args.kwargs["logger"].disabled)
        self.ready.assert_called_once_with()
        self.assertEqual(delivered, [("om_test", 1)])
        ping, ack = [call.args[0] for call in self.ws.send.call_args_list]
        # Independent pbbp2 fixture for SeqID=LogID=method=0, service=3, type=ping.
        self.assertEqual(ping, bytes.fromhex("08001000180320002a0c0a0474797065120470696e67"))
        frame = source._frame_type().FromString(ack)
        self.assertEqual((frame.SeqID, frame.LogID, frame.method), (23, 1234567890123, 1))
        self.assertEqual(json.loads(frame.payload), {"code": 200})
        headers = {h.key: h.value for h in frame.headers}
        self.assertTrue(headers["biz_rt"].isdecimal())
        self.assertEqual(headers["message_id"], "delivery")
        self.assertNotIn("unused", str(ack))

    def test_out_of_order_fragments_interleaved_with_other_event(self):
        body = json.dumps(_event(), ensure_ascii=False).encode()
        split = body.index(b"event") + 1
        second = _packet(body[split:], seq=1, total=2)
        self.listen(second, second, _packet(json.dumps(_event(message_id="om_next")).encode(), key="next"),
                    _packet(body[:split], total=2))
        self.assertEqual([c.args[0]["messageId"] for c in self.receive.call_args_list], ["om_next", "om_test"])
        self.assertEqual(self.ws.send.call_count, 3)  # one ping, one ACK per complete event

    def test_pong_updates_interval_during_idle_timeouts(self):
        with patch.object(source, "monotonic", side_effect=[0, 1, 5]):
            self.listen(_packet(b'{"PingInterval":5}', "pong"), TimeoutError())
        self.assertEqual(self.ws.send.call_count, 2)
        self.assertEqual(self.ws.send.call_args_list[0], self.ws.send.call_args_list[1])
        self.receive.assert_not_called()

    def test_delivery_error_does_not_ack_or_expose_details(self):
        self.receive.side_effect = RuntimeError("private-text")
        with self.assertRaisesRegex(ConnectionError, "处理失败") as exc:
            self.listen(_packet(json.dumps(_event()).encode()))
        self.assertNotIn("private-text", "".join(traceback.format_exception(exc.exception)))
        self.assertEqual(self.ws.send.call_count, 1)
        self.connect.return_value.__exit__.assert_called_once()

    def test_rejected_delivery_is_not_acknowledged(self):
        self.receive.return_value = False
        with self.assertRaisesRegex(ConnectionError, "处理失败"):
            self.listen(_packet(json.dumps(_event()).encode()))
        self.assertEqual(self.ws.send.call_count, 1)

    def test_missing_dependency_signals_import_error_before_discovery(self):
        with patch.object(source, "_frame_type", side_effect=ImportError()), self.assertRaises(ImportError):
            self.listen()
        self.https.assert_not_called()
        self.connect.assert_not_called()

    def test_skip_bot_and_card_action(self):
        bot = _event()
        bot["event"]["sender"]["sender_type"] = "app"
        self.listen(_packet(json.dumps(bot).encode()), _packet(b"card action", kind="card"))
        self.receive.assert_not_called()
        self.assertEqual(self.ws.send.call_count, 2)  # ping and no-op ACK, no card action

    def test_invalid_frames_are_never_acknowledged(self):
        for packet in (b"bad", _packet(b"invalid-json"), _packet(b"a", total=2, seq=2),
                       _packet(b"a", total=999999), _packet(json.dumps(_event(message_id="")).encode())):
            with self.subTest(packet=packet[:5]), self.assertRaisesRegex(ConnectionError, "解析失败"):
                self.ws.send.reset_mock()
                self.listen(packet)
            self.assertEqual(self.ws.send.call_count, 1)
            self.receive.assert_not_called()

    def test_reject_non_feishu_or_malformed_endpoint_before_connecting(self):
        for url in (URL.replace("wss:", "ws:"), URL.replace(".cn/", ".cn.invalid/"),
                    URL.replace("://", "://name@"), URL.replace(".cn/", ".cn:444/"),
                    URL.replace("msg-frontier-lf", "other"), URL.replace("id=3", "id=x"),
                    URL + "&service_id=4", URL + "#fragment"):
            self.endpoint(url)
            with self.assertRaisesRegex(ConnectionError, "地址"):
                self.listen()
        self.connect.assert_not_called()
        self.ready.assert_not_called()

    def test_canonical_and_regional_frontier_gateway_paths(self):
        for host in ("msg-frontier.feishu.cn", "msg-frontier-lf.feishu.cn", "msg-frontier.feishu.cn:443"):
            url = URL.replace("msg-frontier-lf.feishu.cn", host)
            self.endpoint(url)
            self.assertEqual(source._endpoint(APP, SECRET, self.tls()), (url, 3, 60))

    def test_server_errors_and_redirects_do_not_leak_or_follow(self):
        for status in (200, 307, 403):
            self.response.status = status
            self.response.read.return_value = json.dumps({"code": 1, "msg": SECRET}).encode()
            self.conn.request.reset_mock()
            with self.assertRaises(ConnectionError) as exc:
                self.listen()
            self.assertEqual(self.conn.request.call_count, 1)
            self.assertNotIn(SECRET, str(exc.exception))
        self.connect.assert_not_called()

    def test_transport_errors_never_reconnect_or_include_ticket(self):
        with self.assertRaisesRegex(ConnectionError, "中断") as exc:
            self.listen(OSError(URL))
        self.assertNotIn("synthetic-ticket", "".join(traceback.format_exception(exc.exception)))
        self.connect.assert_called_once()
        self.connect.side_effect = ValueError(URL)
        with self.assertRaisesRegex(ConnectionError, "建立失败") as exc:
            self.listen()
        self.assertNotIn("synthetic-ticket", str(exc.exception))

    def test_pre_stopped_listener_does_not_contact_server(self):
        self.stop.set()
        self.listen()
        self.https.assert_not_called()
        self.connect.assert_not_called()


if __name__ == "__main__":
    unittest.main()
