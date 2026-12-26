"""Opt-in routing checks using live synthetic questions and read-only local search.

Only test inputs are sent to SiliconFlow. Output omits all history and identifiers.
"""
import argparse
import json
import sys

from check_siliconflow import provider, RouterLLM
from routing_preview import preview

CASES = (
    ("homepage", "首页推荐位在切换城市后仍显示上一座城市的内容，帮我查下缓存刷新逻辑", "TASK"),
    ("edit", "继续昨天的项目汇报，把今天的新增用户数补到第六页。", "TASK"),
    ("new", "单独开一个新会话，生成一个虚构书店的库存测试脚本。", "TASK"),
    ("thanks", "好的，谢谢。", "IGNORE"),
    ("no_context", "这个也帮我弄一下", "UNCLEAR"),
    ("social", "刚喝完咖啡，今天阳光很好。", "IGNORE"),
    ("investigate", "麻烦排查一下为什么切换语言后首页导航栏消失了。", "TASK"),
    ("continue_code", "接着修复上周提到的订单导出乱码，再补几组回归测试。", "TASK"),
    ("retrospective", "昨天的上线很顺利，和你说一声。", "IGNORE"),
    ("missing", "那个也一样。", "UNCLEAR"),
    ("separate", "新开一个会话，给我的演示仓库加一个词频统计命令。", "TASK"),
    ("which_one", "就还是上次那个，照着改吧。", "UNCLEAR"),
)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--live", required=True, action="store_true")
    parser.add_argument("--local-search", required=True, action="store_true")
    parser.parse_args()
    config, model = provider()
    router = RouterLLM(model=model, **config)
    failed = False
    for key, text, expected in CASES:
        result = preview({"text": text}, router)
        sessions = result["sessions"]
        candidates = sessions["candidates"]
        decision = result["task"]["decision"]
        action = result["recommendation"]["action"]
        ok = (decision == expected and not result["degraded"] and result["elapsed_ms"] < 5000
              and sessions["engine"] != "unavailable"
              and (key not in ("new", "separate") or action == "NEW")
              and (key not in ("edit", "continue_code") or action != "NEW")
              and (expected != "IGNORE" or (action == "IGNORE" and not candidates))
              and (expected != "UNCLEAR" or action == "ASK"))
        summary = dict(case=key, ok=ok, decision=decision, action=action,
                       ms=result["elapsed_ms"], timings=result["timings_ms"], degraded=result["degraded"], candidates=len(candidates),
                       engine=sessions["engine"], model=result["model"]["model"],
                       tier_source=result["model"]["source"])
        if key == "homepage":
            summary["visible_topic_matches"] = sum("推荐位" in (c["title"] + c["snippet"]) for c in candidates)
        print(json.dumps(summary), flush=True)
        failed |= not ok
    return int(failed)


if __name__ == "__main__":
    sys.exit(main())
