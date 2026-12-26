"""Projection tests using in-memory conversations and synthetic, isolated imports."""
import json
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from portrait_graph import extract_traits
from portrait_service import snapshot


def message(seq, text, time=None):
    return {"kind": "user", "seq": seq, "text": text, "time": time}


def contents(graph):
    labels = {node["id"]: node["label"] for node in graph["nodes"]}
    return {facet["id"]: [labels[graph["edges"][i]["target"]] for i in facet["edges"]]
            for facet in graph["facets"]}


class FacetTests(unittest.TestCase):
    def test_six_stable_dimensions_and_multi_hop_evidence(self):
        graph = snapshot([
            message(1, "我是一个慢热的人。我重视诚实。"),
            message(2, "我喜欢摄影，也偏好直接的反馈"),
            message(3, "我的目标是学习法语"),
            message(4, "我的合伙人小林喜欢摄影"),
            message(5, "我毕业于星河大学"),
            message(6, "我用 Python 开发 项目甲"),
        ])
        facets = contents(graph)
        self.assertEqual(list(facets), ["personality", "interests", "habits", "goals", "people", "identity"])
        self.assertEqual(facets, {
            "personality": ["诚实", "慢热"], "interests": ["摄影"], "habits": ["直接的反馈"],
            "goals": ["项目甲", "学习法语"], "people": ["小林"], "identity": ["星河大学"],
        })
        self.assertEqual(list(contents(snapshot([])).values()), [[]] * 6)
        self.assertEqual(len(graph["edges"]), 10)
        direct = [i for i, edge in enumerate(graph["edges"]) if edge["source"] == "me"]
        self.assertCountEqual(direct, [i for f in graph["facets"] for i in f["edges"]])
        for facet in graph["facets"]:
            for i in facet["edges"]:
                self.assertEqual(graph["edges"][i]["facet"], facet["id"])
        self.assertTrue(all(e["basis"] == "explicit" for e in graph["edges"]))

    def test_no_personality_inference_and_retractions(self):
        events = [message(1, "我性格比较内向。我看重真实反馈。我的目标是参加马拉松。"),
                  message(2, "我的朋友是小林"), message(3, "我习惯先看原型。我希望听到直接的反馈")]
        self.assertCountEqual(contents(snapshot(events))["personality"], ["内向", "真实反馈"])
        events += [message(4, "我不再是一个内向的人了。我不再看重真实反馈了。"),
                   message(5, "我的目标不再是参加马拉松了。我的朋友不是小林。")]
        graph = snapshot(events)
        self.assertEqual(contents(graph)["personality"], [])
        self.assertEqual(set(graph["sources"]), {3})
        self.assertCountEqual(contents(graph)["habits"], ["先看原型", "直接的反馈"])
        for text in ("我性格开朗吗", "假设我的目标是旅行", "我的目标客户是程序员", "我很可能内向",
                     "我的性格是密码", "我的目标是使用 API Key", "我看重效率，别记"):
            with self.subTest(text=text):
                self.assertFalse(extract_traits(text))

    @patch("portrait_service.time.time", return_value=1000)
    def test_latest_real_date_only_across_repetitions_and_corrections(self, _):
        events = [message(i, "我喜欢摄影", value)
                  for i, value in enumerate((None, 800, 600, 1001, 0, False, "999", 8000000000000), 1)]
        self.assertEqual(snapshot(events)["edges"][0]["time"], 800)
        events += [message(9, "我不再喜欢摄影了", 900), message(10, "我喜欢摄影")]
        edge = snapshot(events)["edges"][0]
        self.assertEqual(edge["sources"], [10])
        self.assertIsNone(edge["time"])

    def test_import_focus_order_basis_and_unknown_time(self):
        def record(kind, relation, title, **kw):
            return dict(kind=kind, title=title, text="摘录", **kw,
                        traits=[{"source": "me", "relation": relation, "target": title}])
        profile = {"focus": ["项目甲", "简洁设计", "协作", "摄影"], "records": [
            record("待核验", "推进", "项目甲"), record("原话摘录", "偏爱", "简洁设计"),
            record("摘要", "采用", "协作", time=700), record("摘要", "喜欢", "摄影"),
        ]}
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "fixture.json"
            path.write_text(json.dumps(profile), encoding="utf-8")
            graph = snapshot([message(1, "我喜欢摄影", 900)], local_path=path)
        self.assertEqual(contents(graph)["interests"], ["简洁设计", "摄影"])
        self.assertEqual(contents(graph)["goals"], ["项目甲"])
        self.assertEqual(contents(graph)["habits"], ["协作"])
        self.assertEqual([e["basis"] for e in graph["edges"]], ["tentative", "explicit", "observed", "explicit"])
        self.assertEqual([e["time"] for e in graph["edges"]], [None, None, 700, 900])
        self.assertEqual(graph["edges"][-1]["sources"], [1, -4])
