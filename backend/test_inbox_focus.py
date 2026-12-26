"""No source sync, real databases, models or external requests."""
import io
import json
import unittest
from unittest.mock import Mock, patch

import server
from assistant_features import classify_candidate_priority


def message(i, text, **fields):
    return {"id": i, "timestamp": i, "status": "pending", "text": text, **fields}


class InboxFocusTests(unittest.TestCase):
    def setUp(self):
        self.jm = Mock()
        self.git = Mock()
        self.jm.get_config.return_value = {}
        self.git.get_config.return_value = {}
        self.git.list_candidates.return_value = []
        self.enterContext(patch.multiple(server, _desk=None, _local_inbox_source=self.jm, _git_source=self.git))

    def test_addressing_and_channel_are_not_urgency(self):
        for text, extra in [
            ("周会资料已更新", {"direct": True}),
            ("同步一下进展", {"mentioned": True}),
            ("[PR #42] docs: new examples", {"source": "github", "mentioned": True}),
            ("[MR !2] 调整样式", {"source": "enterprise_git", "mentioned": True}),
            ("例行通知，生产异常已恢复", {"direct": True}),
            ("能上线吗？", {}), ("群公告：排班表更新", {}),
            ("谢谢", {"attachments": [1]}), ("收到", {"messageCount": 2}),
            ("收到", {"note": "有后续"}), ("谢谢", {"mentioned": True}),
            ("[语音]", {}), ("1", {}), ("", {}),
        ]:
            with self.subTest(text=text, fields=extra):
                self.assertEqual(classify_candidate_priority(message(1, text, **extra))["priority"], "normal")
        for text in ["收到，谢谢！", "好的", "👍"]:
            self.assertEqual(classify_candidate_priority(message(1, text))["priority"], "noise")

    def test_old_blocker_precedes_chatter_and_history_with_paging(self):
        rows = [message(i, "普通动态") for i in range(205, 3, -1)]
        rows.extend([message(3, "请在今天下班前确认排期"), message(2, "生产环境异常", status="confirmed"),
                     message(1, "紧急通知：支付服务不可用", attachments=[{"name": "sample"}])])
        self.jm.list_candidates.return_value = {"candidates": rows}
        self.git.list_candidates.return_value = [
            message(206, "[MR !1] 新增文档", source="enterprise_git", mentioned=True),
            message(207, "[PR #2] hotfix", source="github", mentioned=True),
        ]
        data = server.list_unified_inbox(limit=3)
        self.assertIsNone(self.jm.list_candidates.call_args.kwargs["limit"])
        self.assertEqual([c["id"] for c in data["candidates"]], [1, 3, 207])
        self.assertTrue(all(c["recommendation"] for c in data["candidates"]))
        self.assertEqual(data["filteredCount"], 206)
        self.assertEqual(server.list_unified_inbox(offset=3)["candidates"][0]["id"], 206)
        self.assertEqual(server.list_unified_inbox(offset=999, limit=30)["offset"], 180)
        compact = server.list_unified_inbox(summary=True, source="github")
        self.assertEqual(compact["candidates"], [])
        self.assertEqual(compact["focusCount"], 3)
        self.assertEqual([c["id"] for c in compact["focusPreview"]], [1, 3])
        self.assertEqual(set(compact["focusPreview"][0]), {"id", "priorityReason", "snippet"})
        self.assertNotIn("priority", rows[0])
        self.jm.mark_ignored.assert_not_called()
        self.jm.mark_confirmed.assert_not_called()

    def test_recent_preview_uses_last_sender_and_skips_receipts_without_changing_original(self):
        body = "[图片] https://example.com/runs/123\n@同事 服务挂了，能帮忙看下吗？"
        rows = [
            message(9, "谢谢"), message(8, "已处理", status="confirmed"),
            message(7, "不再跟进", status="ignored"), message(6, "例行通知", folded=True),
            message(5, "请发文档", direct=True, sender="小王", relativeTime="2 分钟前"),
            message(4, "合并消息", sender="小陈", groupName="测试群", note="内部备注",
                    messages=[{"sender": "小陈", "text": "前文"}, {"sender": "小李", "text": body}]),
            message(3, "重复提醒", sessionId="a"), message(2, "重复提醒", sessionId="a"),
            message(1, "", attachments=[{"type": "image", "url": "private"}]),
        ]
        self.jm.list_candidates.return_value = {"candidates": rows}
        self.git.list_candidates.return_value = [
            dict(message(20, "完整正文", source="github", snippet="[PR #20] 修复评审", groupName="org/repo"),
                 id="gh-20"),
        ]
        data = server.list_unified_inbox(summary=True, source="github", status="ignored")
        self.assertEqual(data["candidates"], [])
        rail = data["railPreview"]
        self.assertEqual([c["id"] for c in rail], ["gh-20", 5, 4, 3, 1])
        self.assertEqual(rail[0]["snippet"], "[PR #20] 修复评审")
        self.assertTrue(rail[1]["direct"])
        self.assertEqual(rail[1]["relativeTime"], "2 分钟前")
        self.assertEqual(rail[2]["sender"], "小李")
        self.assertEqual(rail[2]["snippet"], "服务挂了，能帮忙看下吗？")
        self.assertEqual(rail[-1]["snippet"], "[图片]")
        self.assertFalse(any(set(c) & {"attachments", "messages", "text", "note"} for c in rail))
        self.assertEqual(rows[5]["messages"][-1]["text"], body)

    def test_recent_message_located_after_priority_sort_and_paging(self):
        self.jm.list_candidates.return_value = {"candidates": [
            message(40, "能帮忙发一下文档吗？"),
            *[message(i, "服务不可用") for i in range(1, 34)],
        ]}
        rail = server.list_unified_inbox(summary=True)["railPreview"]
        self.assertEqual(len(rail), 30)
        self.assertEqual(rail[0]["id"], 40)
        page = server.list_unified_inbox(priority="all", limit=30, anchor="40")
        self.assertEqual(page["offset"], 30)
        self.assertEqual(page["candidates"][-1]["id"], 40)
        other = server.list_unified_inbox(priority="high", limit=30, anchor="40")
        self.assertEqual(other["offset"], 0)
        self.assertNotIn(40, [c["id"] for c in other["candidates"]])

        # Desktop opens the newest message first, even if older alerts fill a page.
        latest = server.list_unified_inbox(priority="active", limit=30, offset=30, anchor="40")
        self.assertEqual(latest["offset"], 0)
        self.assertEqual([c["id"] for c in latest["candidates"]], [c["id"] for c in rail])
        # The same preview can move to the next page between rendering and clicking.
        self.jm.list_candidates.return_value["candidates"].extend(
            message(i, "新的普通动态") for i in range(41, 72)
        )
        moved = server.list_unified_inbox(priority="active", limit=30, anchor="40")
        self.assertEqual(moved["offset"], 30)
        self.assertEqual([c["id"] for c in moved["candidates"][:3]], [41, 40, 33])

    def test_latest_inbox_and_preview_share_stable_order_across_sources(self):
        rows = [
            message(1, "服务不可用", timestamp=10),
            message(2, "请在今天下班前确认排期", timestamp=20),
            message(3, "例行更新", sessionId="a", timestamp=30),
            message(4, "例行更新", sessionId="a", timestamp=30),
            message(5, "收到", timestamp=50),
        ]
        self.jm.list_candidates.return_value = {"candidates": rows}
        self.git.list_candidates.return_value = [
            message("gh-1", "新文档", source="github", timestamp=40),
        ]
        for _ in range(2):
            handler = Mock(path="/api/inbox/candidates?status=pending&priority=active")
            server.Handler.do_GET(handler)
            data = handler._json.call_args.args[0]
            self.assertEqual([c["id"] for c in data["candidates"]], ["gh-1", 4, 3, 2, 1])
            self.assertEqual([c["id"] for c in data["railPreview"]], ["gh-1", 4, 2, 1])
            self.assertEqual([c["id"] for c in data["focusPreview"]], [1, 2])
            self.assertEqual(data["priorityCounts"]["noise"], 1)
            rows.reverse()
        high = server.list_unified_inbox(priority="high")
        self.assertEqual([c["id"] for c in high["candidates"]], [1, 2])

    def test_latest_uses_same_instant_as_time_labels_with_mixed_source_units(self):
        self.jm.list_candidates.return_value = {"candidates": [
            message(1, "请确认时间", timestamp=1704067200),
            message(2, "发布说明更新", timestamp=None, createdAt="2024-01-01T00:01:00Z"),
            message(3, "历史记录", timestamp=0, createdAt="unknown"),
        ]}
        self.git.list_candidates.return_value = [
            message("gh-old", "旧版本", source="github", timestamp=1704000000000),
            message("gh-new", "新版本", source="github", timestamp=1704067200123),
        ]
        data = server.list_unified_inbox(priority="active")
        for key in ("candidates", "railPreview"):
            self.assertEqual([c["id"] for c in data[key]], [2, "gh-new", 1, "gh-old", 3])

    def test_all_and_history_tabs_sort_by_time_regardless_of_priority_or_status(self):
        self.jm.list_candidates.return_value = {"candidates": [
            message(9, "服务不可用", timestamp=1),
            message(8, "已派发", status="confirmed", timestamp=2),
            message(7, "已忽略", status="ignored", timestamp=3),
            message(6, "新动态", timestamp=4),
            message(5, "已忽略", status="ignored", timestamp=5),
            message(4, "已派发", status="confirmed", timestamp=6),
        ]}
        for status, ids in (("all", [4, 5, 6, 7, 8, 9]), ("confirmed", [4, 8]), ("ignored", [5, 7])):
            with self.subTest(status=status):
                data = server.list_unified_inbox(status=status)
                self.assertEqual([c["id"] for c in data["candidates"]], ids)

    def test_rail_reason_and_snippet_use_the_same_update(self):
        def thread(i, first, last):
            return message(i, first + "\n" + last, snippet=first, direct=True, messageCount=2,
                           messages=[{"text": first}, {"text": last}])
        rows = [thread(1, "服务不可用，请排查", "已经恢复"),
                thread(2, "昨天有故障", "帮我发一下文档"),
                thread(3, "收到", "支付服务不可用"),
                thread(4, "今晚前", "帮我发一下文档")]
        self.jm.list_candidates.return_value = {"candidates": rows}
        data = server.list_unified_inbox()
        self.assertEqual(data["focusCount"], 1)
        self.assertEqual(data["focusPreview"][0]["snippet"], "支付服务不可用")
        self.assertEqual(data["candidates"][0]["text"], "收到\n支付服务不可用")
        self.assertEqual(len(data["candidates"]), 4)

    def test_duplicate_pings_share_only_the_preview(self):
        self.jm.list_candidates.return_value = {"candidates": [
            message(3, "服务不可用", sessionId="a"), message(2, "服务不可用", sessionId="a"),
            message(1, "服务不可用", sessionId="b"),
        ]}
        page = server.list_unified_inbox(priority="high")
        self.assertEqual([c["id"] for c in page["focusPreview"]], [3, 1])
        self.assertEqual([c["id"] for c in page["candidates"]], [3, 2, 1])

    def test_receipts_cannot_create_an_empty_last_page(self):
        self.jm.list_candidates.return_value = {"candidates": [
            message(i, "谢谢" if i > 30 else "其他消息") for i in range(1, 90)
        ]}
        page = server.list_unified_inbox(priority="active", offset=30, limit=30)
        self.assertEqual(page["offset"], 0)
        self.assertEqual(page["filteredCount"], 30)
        self.assertEqual(len(page["candidates"]), 30)
        self.assertEqual(page["priorityCounts"]["noise"], 59)
        self.assertEqual(server.list_unified_inbox(priority="noise")["filteredCount"], 59)

    def test_batch_ignore_only_visible_still_eligible_ids(self):
        self.jm.list_candidates.return_value = {"candidates": [
            message(3, "收到"), message(2, "收到，请帮我确认", direct=True), message(1, "谢谢"),
        ]}
        payload = json.dumps({"candidateIds": [1, 2]}).encode()
        handler = Mock(path="/api/inbox/batch-ignore-noise", headers={"Content-Length": str(len(payload))},
                       rfile=io.BytesIO(payload))
        server.Handler.do_POST(handler)
        self.jm.mark_ignored.assert_called_once_with("1")
        self.git.mark_ignored.assert_not_called()
        handler._json.assert_called_once_with({"ok": True, "ignoredCount": 1})
