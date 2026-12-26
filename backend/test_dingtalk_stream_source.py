"""Offline protocol tests with synthetic bot callbacks and no network or storage."""
import json
import sys
import threading
import unittest
from unittest.mock import MagicMock, Mock, patch

import dingtalk_stream_source as source


TOPIC = "/v1.0/im/bot/messages/get"
ENDPOINT = "wss://wss-open-connection.dingtalk.com:443/connect"


def frame(kind="CALLBACK", topic=TOPIC, data=None, delivery="delivery-id"):
    return json.dumps({
        "type": kind, "headers": {"messageId": delivery, "topic": topic, "time": "1700000000100"},
        "data": json.dumps(data or {}),
    })


def message(**overrides):
    return dict({
        "msgId": "chat-id", "conversationId": "room-id", "conversationTitle": "合成测试群",
        "conversationType": "2", "senderStaffId": "staff", "senderId": "sender",
        "senderNick": "测试员", "createAt": 1700000000000, "isInAtList": True,
        "msgtype": "text", "text": {"content": "  测试消息  "},
        "sessionWebhook": "https://unused.invalid/private",
    }, **overrides)


class DingTalkStreamTests(unittest.TestCase):
    def setUp(self):
        self.stop = threading.Event()
        self.ready, self.receive = Mock(), Mock(return_value=None)
        self.https = self.enterContext(patch.object(source.http.client, "HTTPSConnection"))
        self.conn = self.https.return_value
        self.resp = self.conn.getresponse.return_value
        self.resp.status = 200
        self.resp.read.return_value = json.dumps({"endpoint": ENDPOINT, "ticket": "fake+/&="}).encode()
        self.connect = MagicMock()
        self.stream = self.connect.return_value.__enter__.return_value
        self.enterContext(patch.dict(sys.modules, {"websockets.sync.client": Mock(connect=self.connect)}))
        self.enterContext(patch.object(source, "tls_context", return_value=object()))

    def listen(self, *frames):
        def read(*, timeout):
            if not pending:
                self.stop.set()
                raise TimeoutError
            raw = pending.pop(0)
            if isinstance(raw, Exception):
                raise raw
            return raw

        pending = list(frames)
        self.stream.recv.side_effect = read
        source.listen("fake-app", "fake-secret", self.stop, self.ready, self.receive)

    def test_subscribes_only_to_bot_and_acknowledges_delivery_after_receipt(self):
        events = Mock()
        events.attach_mock(self.ready, "ready")
        events.attach_mock(self.receive, "receive")
        events.attach_mock(self.stream.send, "send")
        self.listen(TimeoutError(), frame(data=message()))
        self.assertEqual(self.https.call_args.args, ("api.dingtalk.com",))
        self.conn.request.assert_called_once()
        method, path, body, _ = self.conn.request.call_args.args
        self.assertEqual((method, path), ("POST", "/v1.0/gateway/connections/open"))
        self.assertEqual(json.loads(body), {
            "clientId": "fake-app", "clientSecret": "fake-secret",
            "subscriptions": [{"type": "CALLBACK", "topic": TOPIC}],
        })
        self.conn.close.assert_called_once()
        self.assertEqual(self.connect.call_args.args, (ENDPOINT + "?ticket=fake%2B%2F%26%3D",))
        self.assertTrue(self.connect.call_args.kwargs["logger"].disabled)
        self.assertEqual([call[0] for call in events.mock_calls], ["ready", "receive", "send"])
        self.receive.assert_called_once_with({
            "messageId": "chat-id", "sessionId": "room-id", "groupName": "合成测试群",
            "sender": "staff", "senderName": "测试员", "direct": False, "text": "测试消息",
            "timestamp": 1700000000000, "mentioned": True,
        })
        ack = json.loads(self.stream.send.call_args.args[0])
        self.assertEqual(ack["headers"], {"messageId": "delivery-id", "contentType": "application/json"})
        self.assertEqual((ack["code"], ack["message"], json.loads(ack["data"])), (200, "OK", {"response": None}))
        self.assertLessEqual(self.stream.recv.call_args.kwargs["timeout"], 1)

    def test_private_rich_text_without_webhook_or_download_code(self):
        data = message(conversationType=1, senderStaffId=None, createAt=None, isInAtList=False,
                       msgtype="richText", content={"richText": [
                           {"text": "甲"}, {"downloadCode": "private"}, {"text": "乙"},
                       ]})
        self.listen(frame(data=data))
        self.receive.assert_called_once_with({
            "messageId": "chat-id", "sessionId": "room-id", "groupName": "测试员",
            "sender": "sender", "senderName": "测试员", "direct": True, "text": "甲[图片]乙",
            "timestamp": 1700000000100, "mentioned": False,
        })

    def test_attachment_placeholders_and_mention_fallback(self):
        for kind, expected in [("picture", "[图片]"), ("file", "[文件]"), ("audio", "[语音]"),
                               ("video", "[视频]"), ("unknown", "[其他消息]")]:
            msg = message(msgtype=kind, content={"downloadCode": "private"}, isInAtList=False,
                          chatbotUserId="bot", atUsers=[{"dingtalkId": "bot"}])
            item = source._item(msg, {})
            self.assertEqual(item["text"], expected)
            self.assertTrue(item["mentioned"])
            self.assertNotIn("private", str(item))

    def test_ping_ignores_other_topics_and_disconnect_requests_reconnect(self):
        with self.assertRaises(ConnectionError):
            self.listen(frame("EVENT", "*"), frame(topic="/other", data=message()),
                        frame("SYSTEM", "ping", {"opaque": "health", "other": "private"}),
                        frame("SYSTEM", "disconnect", delivery=None))
        self.receive.assert_not_called()
        self.stream.send.assert_called_once()
        self.assertEqual(json.loads(json.loads(self.stream.send.call_args.args[0])["data"]), {"opaque": "health"})

    def test_no_ack_on_failed_receive_or_malformed_message(self):
        self.receive.side_effect = [RuntimeError("private"), False]
        for raw in [frame(data=message()), frame(data=message()), frame(data={"unexpected": "private"}),
                    frame(data=message(), delivery=""), "bad-json", OSError("private")]:
            with self.assertRaises(ConnectionError) as error:
                self.listen(raw)
            self.assertNotIn("private", str(error.exception))
        self.assertEqual(self.receive.call_count, 2)
        self.stream.send.assert_not_called()

    def test_rejects_untrusted_endpoints_and_redirects(self):
        for endpoint in ["ws://stream.dingtalk.com/connect", "wss://stream.dingtalk.com.invalid/connect",
                         "wss://other@stream.dingtalk.com/connect", "wss://stream.dingtalk.com:80/connect",
                         "wss://stream.dingtalk.com/connect?ticket=other", "wss://evildingtalk.com/connect"]:
            self.resp.read.return_value = json.dumps({"endpoint": endpoint, "ticket": "private"})
            with self.assertRaises(ConnectionError):
                self.listen()
        self.resp.status = 302
        self.resp.read.return_value = json.dumps({"endpoint": ENDPOINT, "ticket": "private"})
        with self.assertRaises(ConnectionError):
            self.listen()
        self.connect.assert_not_called()
        self.ready.assert_not_called()

    def test_handshake_failure_hides_ticket_and_does_not_mark_ready(self):
        self.connect.side_effect = OSError(ENDPOINT + "?ticket=private")
        with self.assertRaises(ConnectionError) as error:
            self.listen()
        self.assertNotIn("private", str(error.exception))
        self.assertTrue(error.exception.__suppress_context__)
        self.ready.assert_not_called()

    def test_missing_optional_dependency_never_registers(self):
        with patch.dict(sys.modules, {"websockets.sync.client": None}):
            with self.assertRaisesRegex(ImportError, "websockets"):
                self.listen()
        self.https.assert_not_called()

    def test_stop_before_registration_and_during_handshake(self):
        self.stop.set()
        self.listen()
        self.https.assert_not_called()
        self.stop.clear()
        self.connect.return_value.__enter__.side_effect = self.stop.set
        self.listen()
        self.ready.assert_not_called()
        self.receive.assert_not_called()


if __name__ == "__main__":
    unittest.main()
