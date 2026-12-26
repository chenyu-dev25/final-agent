"""Offline fixtures exercise the actual desktop routes and JSON storage. No live profiles."""
import io
import json
from pathlib import Path
import queue
import tempfile
import threading
import unittest
from unittest.mock import Mock, patch

import bot_inbox
import server


def event(**changes):
    return dict(dict(messageId="event", sessionId="chat", sender="test-user", senderName="小林",
                     text="请核对报名页", groupName="测试群", mentioned=True, direct=False,
                     timestamp=1700000000000), **changes)


class BotTests(unittest.TestCase):
    def setUp(self):
        self.root = Path(self.enterContext(tempfile.TemporaryDirectory()))
        self.connections = queue.Queue()
        self.inbox = self.open()
        jm, git = Mock(), Mock()
        jm.list_candidates.return_value = {"candidates": []}
        git.list_candidates.return_value = []
        jm.get_config.return_value = git.get_config.return_value = {}
        self.launch = Mock(return_value=Mock(id="task-1", model="demo", tier="fast"))
        self.enterContext(patch.multiple(server, _bots=self.inbox, _prompt_token=b"test",
                                         _desk=None, _local_inbox_source=jm, _git_source=git,
                                         _dispatch_source=self.launch))

    def open(self):
        def listen(name, app, secret, stop, ready, receive):
            ready()
            self.connections.put((name, stop, receive))
            stop.wait(5)
        inbox = bot_inbox.BotInbox(self.root, listen)
        self.addCleanup(inbox.close)
        return inbox

    def request(self, path, body=None, token="test"):
        raw = json.dumps(body).encode()
        handler = Mock(path="/api/" + path, headers={"Content-Length": str(len(raw)),
                                                     "X-FA-Prompt-Token": token}, rfile=io.BytesIO(raw))
        handler._prompt_token_ok = lambda: server.Handler._prompt_token_ok(handler)
        (server.Handler.do_GET if body is None else server.Handler.do_POST)(handler)
        handler._json.assert_called_once()
        result, *status = handler._json.call_args.args
        self.assertNotIn("fixture-secret", json.dumps(result))
        return result, status[0] if status else 200

    def connect(self, source):
        cfg = dict(enabled=True, appId="fixture", appSecret="fixture-secret")
        data, code = self.request("triggers/" + source, cfg)
        self.assertEqual((code, data["config"]["state"]), (200, "connecting"))
        name, stop, receive = self.connections.get(timeout=2)
        self.assertEqual(source, name)
        self.assertEqual(self.request("triggers/config")[0][source]["state"], "connected")
        return stop, receive

    def test_opt_in_auth_and_no_untrusted_disclosure_or_actions(self):
        self.inbox.start()
        self.assertTrue(self.connections.empty())
        self.assertEqual(list(self.root.iterdir()), [])
        for source in bot_inbox.LABELS:
            self.assertEqual(self.request("triggers/" + source, {"clear": True}, "")[1], 403)
            self.connect(source)[1](event())
        self.assertNotIn("feishu", self.request("triggers/config", token="")[0])
        self.assertEqual(self.request("inbox/candidates", token="")[0]["candidates"], [])
        for row in self.inbox.list_candidates():
            for action in ("execute", "note", "ignore"):
                self.assertEqual(self.request("inbox/candidates/" + row["id"] + "/" + action, {}, "")[1], 403)
        self.launch.assert_not_called()

    def test_config_rotation_and_disable_cancel_old_receiver(self):
        stop, receive = self.connect("feishu")
        receive(event())
        for path in self.root.iterdir():
            self.assertEqual(path.stat().st_mode & 0o777, 0o600)
        self.assertNotIn("fixture-secret", (self.root / "feishu-messages.json").read_text())
        cfg = dict(enabled=True, appId="other", appSecret="")
        self.assertEqual(self.request("triggers/feishu", cfg)[1], 400)
        self.assertFalse(stop.is_set())
        cfg.update(appId="fixture", enabled=False)
        self.assertTrue(self.request("triggers/feishu", cfg)[0]["config"]["hasSecret"])
        self.assertTrue(stop.is_set())
        with self.assertRaises(ConnectionAbortedError):
            receive(event(messageId="late"))
        self.assertFalse(self.request("triggers/feishu", {"clear": True})[0]["config"]["hasSecret"])
        self.assertNotIn("fixture-secret", (self.root / "feishu.json").read_text())
        reopened = self.open()
        reopened.start()
        self.assertTrue(self.connections.empty())
        self.assertEqual(len(reopened.list_candidates()), 1)

    def test_duplicate_delivery_after_restart_keeps_notes_and_actions(self):
        _, receive = self.connect("dingtalk")
        receive(event())
        cid = self.inbox.list_candidates()[0]["id"]
        for action in ("note", "ignore"):
            self.assertEqual(self.request("inbox/candidates/" + cid + "/" + action, {"note": "稍后"})[1], 200)
        self.inbox.close()
        reopened = self.open()
        reopened.start()
        _, _, receive = self.connections.get(timeout=2)
        receive(event())
        row, = reopened.list_candidates()
        self.assertEqual((row["note"], row["status"]), ("稍后", "ignored"))

    def test_combined_feed_filter_rail_and_explicit_execution(self):
        for n, name in enumerate(bot_inbox.LABELS):
            _, receive = self.connect(name)
            receive(event(timestamp=1700000000000 + n))
            receive(event())
        self.launch.assert_not_called()
        data, _ = self.request("inbox/candidates?priority=active")
        self.assertEqual(data["sourceCounts"]["all"], 2)
        self.assertEqual([r["source"] for r in data["railPreview"]], ["dingtalk", "feishu"])
        self.assertEqual(data["railPreview"][0]["senderName"], "小林")
        for name in bot_inbox.LABELS:
            self.assertGreater(data["sources"][name]["lastReceivedAt"], 0)
            self.assertEqual(data["sourceCounts"][name], 1)
            row, = self.request("inbox/candidates?source=" + name)[0]["candidates"]
            self.assertEqual(row["source"], name)
            cmd = "inbox/candidates/" + row["id"] + "/execute"
            answer, code = self.request(cmd, dict(runtime="pi", note="只查时间"))
            self.assertEqual((code, answer["action"]), (200, "created"))
            self.assertEqual(self.launch.call_args.args[3], name)
            self.assertIn("请核对报名页", self.launch.call_args.args[1])
            self.assertIn("只查时间", self.launch.call_args.args[1])
            self.assertEqual(self.request(cmd, {})[0]["action"], "existing")
        self.assertEqual(self.launch.call_count, 2)
        self.assertEqual(self.request("inbox/candidates")[0]["counts"]["confirmed"], 2)

    def test_noise_batch_does_not_affect_other_sources(self):
        for name in bot_inbox.LABELS:
            self.connect(name)[1](event(text="谢谢", mentioned=False))
        path = "inbox/batch-ignore-noise"
        self.assertEqual(self.request(path, {"source": "all"}, "")[0]["ignoredCount"], 0)
        self.assertEqual(self.request(path, {"source": "feishu"})[0]["ignoredCount"], 1)
        self.assertEqual(self.request("inbox/candidates")[0]["candidates"][0]["source"], "dingtalk")

    def test_failed_save_never_changes_receiver_or_acknowledges_message(self):
        stop, receive = self.connect("dingtalk")
        with patch.object(Path, "replace", side_effect=OSError("fixture-secret")):
            self.assertEqual(self.request("triggers/dingtalk", {"clear": True})[1], 503)
            self.assertFalse(stop.is_set())
            with self.assertRaises(OSError):
                receive(event())
            self.assertEqual(self.inbox.list_candidates(), [])
        receive(event())
        self.assertEqual(len(self.inbox.list_candidates()), 1)

    def test_reconnect_stops_cleanly_and_hides_sensitive_errors(self):
        listen = Mock(side_effect=[ConnectionError("fixture-secret"), ImportError("fixture-secret")])
        inbox = bot_inbox.BotInbox(self.root, listen)
        stop = Mock(spec=threading.Event)
        stop.is_set.return_value = stop.wait.return_value = False
        inbox._run("feishu", dict(appId="test", appSecret="fixture-secret"), stop)
        stop.wait.assert_called_once_with(2)
        self.assertEqual(listen.call_count, 2)
        cfg = inbox.get_config("feishu")
        self.assertEqual(cfg["state"], "error")
        self.assertNotIn("fixture-secret", str(cfg))
        self.assertIn("protobuf", cfg["error"])

    def test_unreadable_history_is_not_overwritten(self):
        path = self.root / "dingtalk-messages.json"
        path.write_text("{")
        inbox = self.open()
        self.assertEqual(inbox.get_config("dingtalk")["state"], "error")
        with self.assertRaises(OSError):
            inbox.update_config("dingtalk", {"clear": True})
        self.assertEqual(path.read_text(), "{")
