from __future__ import annotations

import unittest

from portrait_graph import build_graph, extract_traits, is_user_event


def user(seq, text="", **extra):
    return {"kind": "user", "seq": seq, "text": text, **extra}


def triples(graph):
    labels = {node["id"]: node["label"] for node in graph["nodes"]}
    return {(labels[e["source"]], e["relation"], labels[e["target"]]): e["sources"]
            for e in graph["edges"]}


class PortraitGraphTests(unittest.TestCase):
    def test_remember_and_compound_statements(self):
        self.assertEqual(extract_traits("请帮我记住：我喜欢摄影、徒步和阅读，也在学插画。我偏好简洁回答。"), [
            {"source": "me", "relation": "喜欢", "target": "摄影"},
            {"source": "me", "relation": "喜欢", "target": "徒步"},
            {"source": "me", "relation": "喜欢", "target": "阅读"},
            {"source": "me", "relation": "学习", "target": "插画"},
            {"source": "me", "relation": "偏好", "target": "简洁回答"},
        ])

    def test_people_and_shared_interest(self):
        graph = build_graph([user(3, "我的同事小林喜欢摄影"), user(5, "我的同事是小林"),
                             user(1, "我喜欢摄影"), user(3, "我的同事小林喜欢摄影")])
        self.assertEqual(triples(graph), {
            ("我", "同事", "小林"): [5, 3], ("小林", "喜欢", "摄影"): [3],
            ("我", "喜欢", "摄影"): [1],
        })
        self.assertEqual({n["label"]: n["sources"] for n in graph["nodes"]},
                         {"我": [5, 3, 1], "小林": [5, 3], "摄影": [3, 1]})
        self.assertEqual(graph["nodes"][0]["id"], "me")

    def test_project_to_tool_and_stable_ids(self):
        events = [user(9, "我用 Python 开发 Final Agent"), user(2, "我正在做 Final Agent"),
                  user(1, "我在学 python")]
        graph = build_graph(events)
        self.assertEqual(triples(graph), {
            ("我", "在做", "Final Agent"): [2], ("我", "开发", "Final Agent"): [9],
            ("Final Agent", "使用", "Python"): [9], ("我", "学习", "Python"): [1],
        })
        self.assertEqual(graph, build_graph(events[::-1]))
        before = build_graph(events[-1:])
        self.assertEqual(before["nodes"][1]["id"],
                         next(n["id"] for n in graph["nodes"] if n["label"] == "Python"))

    def test_shared_project_across_several_statements(self):
        events = [user(1, "我的项目 Final Agent 使用 Python。我的项目 Final Agent 依赖 SQLite"),
                  user(2, "我的同事小林负责 Final Agent"), user(3, "我在学 Python")]
        self.assertEqual(triples(build_graph(events)), {
            ("我", "项目", "Final Agent"): [1], ("Final Agent", "使用", "Python"): [1],
            ("Final Agent", "依赖", "SQLite"): [1], ("我", "同事", "小林"): [2],
            ("小林", "负责", "Final Agent"): [2], ("我", "学习", "Python"): [3],
        })

    def test_interests_across_sentences(self):
        events = [user(1, "我的爱好是摄影"), user(2, "我喜欢摄影，也喜欢旅行")]
        self.assertEqual(triples(build_graph(events)),
                         {("我", "喜欢", "摄影"): [2, 1], ("我", "喜欢", "旅行"): [2]})

    def test_extend_existing_entity_without_inventing_personal_traits(self):
        branch = user(1, "记住关系：摄影 → 常用 → 胶片相机 → 使用 → 黑白胶卷")
        self.assertEqual(triples(build_graph([branch])), {})
        self.assertEqual(triples(build_graph([branch, user(2, "我喜欢摄影")])), {
            ("我", "喜欢", "摄影"): [2], ("摄影", "常用", "胶片相机"): [1],
            ("胶片相机", "使用", "黑白胶卷"): [1],
        })
        self.assertEqual(extract_traits("记住关系：我 → 喜欢 → 摄影 → 空"), [])
        self.assertEqual(extract_traits("记住关系：我 → 使用 → 密码"), [])
        self.assertEqual(extract_traits("关系：我 → 喜欢 → 摄影"), [])
        self.assertEqual(extract_traits("我是说这个事情"), [])
        self.assertEqual(triples(build_graph([user(3, "我在北京工作，我在做一个项目，叫 Final Agent")])), {
            ("我", "工作于", "北京"): [3], ("我", "在做", "Final Agent"): [3],
        })

    def test_corrections_are_per_subject_and_predicate(self):
        events = [user(1, "我喜欢摄影"), user(2, "我的朋友小周喜欢摄影"),
                  user(3, "我不再喜欢摄影了"), user(4, "我在学摄影")]
        self.assertEqual(triples(build_graph(events)), {
            ("我", "朋友", "小周"): [2], ("小周", "喜欢", "摄影"): [2],
            ("我", "学习", "摄影"): [4],
        })
        self.assertEqual(triples(build_graph(events + [user(5, "我喜欢摄影")]))["我", "喜欢", "摄影"], [5])
        self.assertEqual(build_graph([user(1, "我不喜欢摄影")]), build_graph([]))

    def test_cache_is_authoritative_even_if_empty(self):
        saved = extract_traits("我喜欢游泳")
        events = [user(2, "我喜欢读书", portrait_traits=[]),
                  user(1, "我喜欢开车", portrait_traits=saved), user(3, "我喜欢旅行")]
        self.assertEqual(triples(build_graph(events)),
                         {("我", "喜欢", "游泳"): [1], ("我", "喜欢", "旅行"): [3]})

    def test_other_roles_and_automations_cannot_contribute_cached_traits(self):
        cached = extract_traits("我喜欢画画")
        events = [user(1, request_id=prefix + "test", portrait_traits=cached)
                  for prefix in ("trigger-", "auto-", "req-local_inbox-", "cron-", "automation-", "schedule-")]
        events.extend({"kind": kind, "seq": 1, "text": "我喜欢读书"}
                      for kind in ("assistant", "delivery", "router", "system"))
        self.assertFalse(any(map(is_user_event, events)))
        self.assertEqual(build_graph(events), {"nodes": [{"id": "me", "label": "我", "sources": []}], "edges": []})

    def test_skip_ambiguous_or_sensitive_context(self):
        for text in ("假设我喜欢摄影", "我喜欢摄影吗", "你猜我喜欢什么？", "如果是真的，我喜欢画画。",
                     "我喜欢摄影，可能只是暂时的", "我在学校上课", "我在学习", "我的同事在北京", "小林喜欢摄影", "我的同事说，我喜欢摄影",
                     "请翻译：我喜欢摄影", "我喜欢这样的示例：\n我喜欢摄影", "记住：“我喜欢摄影”",
                     "我喜欢摄影。\n```\n我喜欢编程\n```", "我使用 API Key", "我喜欢明文密码",
                     "我使用 sk-example", "我用测试密钥开发小项目", "我喜欢摄影。" + "文" * 65536):
            with self.subTest(text=text[:40]):
                self.assertEqual(extract_traits(text), [])

    def test_malformed_or_disconnected_evidence_is_skipped(self):
        facts = [{"source": "me", "relation": "喜欢", "target": "密码"},
                 {"source": "小林", "relation": "喜欢", "target": "摄影"},
                 {"source": "me", "relation": "开发", "target": []}, None, {}]
        self.assertEqual(build_graph([user(1, portrait_traits=facts), user(2, portrait_traits=None),
                                      user("3", "我喜欢读书"), user(True, "我喜欢读书")]), build_graph([]))


if __name__ == "__main__":
    unittest.main()
