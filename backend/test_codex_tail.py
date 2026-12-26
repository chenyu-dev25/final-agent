"""Isolated sparse rollouts. No access to installed agents or personal history."""
import json
import os
import tempfile
import unittest
import uuid
from pathlib import Path
from unittest.mock import patch

import agent_sessions as sessions


def record(kind, **payload):
    return (json.dumps({"type": kind, "payload": payload}, ensure_ascii=False) + "\n").encode()


def message(role, text, **fields):
    return record("response_item", type="message", role=role, content=[
        {"type": "input_text" if role == "user" else "output_text", "text": text},
    ], **fields)


class RecentCodexTests(unittest.TestCase):
    def setUp(self):
        home = Path(self.enterContext(tempfile.TemporaryDirectory()))
        self.logs = home / "sessions"
        self.logs.mkdir()
        self.sid = str(uuid.uuid4())
        self.link = f"codex://threads/{self.sid}"
        self.enterContext(patch.object(Path, "home", return_value=home))
        self.enterContext(patch.object(sessions, "_agent_roots", return_value=[
            ("codex", "Codex", [self.logs]),
        ]))
        self.enterContext(patch.object(sessions, "_summary_cache", {}))
        self.enterContext(patch.object(sessions, "_MAX_FILE_BYTES", 8192))

    def rollout(self, *lines, sid=None, declared=None, source="vscode"):
        sid = sid or self.sid
        path = self.logs / f"rollout-{sid}_{uuid.uuid4()}.jsonl"
        with path.open("wb") as out:
            out.write(record("session_meta", id=declared or sid, cwd="/fixture", source=source))
            out.write(message("user", "OldQuestion"))
            out.seek(201 * 1024 * 1024)
            out.write(b"\n")
            out.writelines(lines)
        return path

    def test_recent_search_view_and_native_boundary(self):
        self.rollout(
            message("user", "RecentQuestion"),
            record("event_msg", type="user_message", message="RecentQuestion"),
            message("assistant", "RecentResult", phase="final_answer", status="completed"),
        )
        self.assertEqual(sessions._iter_session_files("codex"), [])
        self.assertIsNone(sessions.find_session_file(self.link))
        with self.assertRaises(sessions.SessionUnavailable):
            sessions.native_source(self.link)
        self.assertEqual(sessions.search_sessions("OldQuestion")["total_matched"], 0)
        result, = sessions.search_sessions("RecentQuestion", agent="codex")["sessions"]
        self.assertEqual(result["session_id"], self.sid)
        self.assertTrue(result["partial"])
        self.assertEqual(sessions.search_sessions(self.link)["sessions"][0]["url"], result["url"])
        for url in (self.link, result["url"], f"codex resume {self.sid}"):
            log = sessions.read_session_log(url, full_view=True)
            self.assertEqual([t["text"] for t in log["turns"]], ["RecentQuestion", "RecentResult"])
            self.assertIn("仅显示近期", sessions.render_session_html(log))

    def test_skip_hidden_and_sensitive_records_before_generating_snippets(self):
        self.rollout(
            message("user", "VisibleRequest"),
            message("system", "HiddenSystem"),
            message("developer", "HiddenDeveloper"),
            message("user", "# AGENTS.md instructions HiddenRules"),
            message("user", "password=HiddenValue"),
            message("assistant", "Authorization: Bearer HiddenValue", phase="final_answer"),
            message("assistant", "HiddenWork", phase="commentary"),
            record("response_item", type="function_call_output", output="HiddenOutput"),
            record("event_msg", type="user_message", message="HiddenEvent"),
            message("assistant", "VisibleReply", phase="final_answer"),
            b'{"type":"response_item","payload":',
        )
        self.assertFalse(sessions.search_sessions("Hidden")["sessions"])
        self.assertNotIn("Hidden", str(sessions.search_sessions("Visible")))
        self.assertEqual([t["text"] for t in sessions.read_session_log(self.link)["turns"]],
                         ["VisibleRequest", "VisibleReply"])

    def test_explicit_view_keeps_older_turns_inside_direct_limit(self):
        path = self.rollout(message("user", "RecentQuestion"))
        with path.open("r+b") as out:
            out.truncate(16384)
            out.seek(16384)
            out.write(b"\n" + message("assistant", "Hidden", phase="commentary"))
            out.write(message("user", "RecentQuestion"))
        log = sessions.read_session_log(self.link, full_view=True)
        self.assertFalse(log["partial"])
        self.assertEqual([t["text"] for t in log["turns"]], ["OldQuestion", "RecentQuestion"])

    def test_untrusted_metadata_and_subagents(self):
        for kwargs in (dict(declared=str(uuid.uuid4())), dict(source={"subagent": {}})):
            with self.subTest(kwargs=kwargs):
                path = self.rollout(message("user", "Untrusted"), **kwargs)
                self.assertIsNone(sessions.read_session_log(self.link))
                self.assertFalse(sessions.search_sessions("Untrusted")["sessions"])
                path.unlink()
        original = self.rollout(message("user", "NotLocal"))
        target = original.rename(self.logs.parent / original.name)
        original.symlink_to(target)
        self.assertIsNone(sessions.read_session_log(self.link))
        self.assertFalse(sessions.search_sessions("NotLocal")["sessions"])

    def test_resumed_rollouts_are_not_counted_twice_or_resumed_ambiguously(self):
        self.rollout(message("user", "SameThread"))
        self.rollout(message("user", "SameThread"))
        self.assertEqual(sessions.search_sessions("SameThread")["total_matched"], 1)
        self.assertIsNone(sessions.read_session_log(self.link))

    def test_bounded_scan_cache_and_append(self):
        for i in range(4):
            path = self.rollout(message("user", f"Question{i}"), sid=str(uuid.uuid4()))
            os.utime(path, (100 + i, 100 + i))
        with patch.object(sessions, "_recent_codex", wraps=sessions._recent_codex) as reader:
            hits = sessions.search_sessions("Question")["sessions"]
            self.assertEqual([row["title"] for row in hits], ["Question3", "Question2"])
            self.assertEqual(reader.call_count, 2)
            self.assertFalse(sessions.search_sessions("AddedLater")["sessions"])
            self.assertEqual(reader.call_count, 2)
            with path.open("ab") as out:
                out.write(message("user", "AddedLater"))
            self.assertEqual(sessions.search_sessions("AddedLater")["total_matched"], 1)
            self.assertEqual(reader.call_count, 3)

    def test_partial_history_counts_and_explicit_paging(self):
        self.rollout(*(message("user", f"Turn{i}") for i in range(8)))
        for query in ("Turn", "NothingMatched", self.link):
            self.assertEqual(sessions.search_sessions(query)["agents"][0]["session_count"], 1)
        latest = sessions.read_session_log(self.link, offset=None, limit=2)
        self.assertEqual((latest["total_turns"], latest["offset"]), (8, 6))
        self.assertEqual([t["text"] for t in latest["turns"]], ["Turn6", "Turn7"])
        first = sessions.read_session_log(self.link, offset=0, limit=2)
        self.assertEqual(first["turns"][0]["text"], "Turn0")
        self.assertEqual(sessions.read_session_log(self.link, query="Missing", offset=None)["turns"], [])
