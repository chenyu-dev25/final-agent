"""Optional billable integration checks. Only fixed fixtures leave the machine.
Run python3 scripts/check_siliconflow.py --live with FA's provider configured or
SILICONFLOW_API_KEY set. Never loads task state, session history or saved prompts.
"""
from __future__ import annotations

import argparse
import base64
from concurrent.futures import ThreadPoolExecutor, as_completed
import json
import os
from pathlib import Path
import sys
import time

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "backend"))
from check_image_sessions import sample_png
from router_llm import RouterLLM
from tier_router import TIER_DEFAULTS

BASES = ("https://api.siliconflow.cn/v1", "https://api.siliconflow.com/v1")


def provider():
    key = os.environ.get("SILICONFLOW_API_KEY")
    config = {} if key else json.loads((Path.home() / ".fa" / "provider.json").read_text())
    base = config.get("baseUrl", BASES[0]).rstrip("/")
    if base not in BASES or not (key or config.get("apiKey")):
        raise SystemExit("Please configure SiliconFlow first.")
    return dict(base_url=base, api_key=key or config["apiKey"], timeout=18), (
        config.get("routerModel") or TIER_DEFAULTS["standard"]["model"])


def check_model(llm):
    output = llm.chat_isolated("只输出 JSON。", "合成订单有红笔3支、蓝笔4支。请用 count 字段返回笔的总数，值为整数。", json_object=True)
    return json.loads(output) == {"count": 7}


def check_tools(llm):
    actions = []

    def capture(name, args):
        decisions = args.get("decisions", [])
        actions.append((name, [d.get("kind") for d in decisions]))
        if name == "orchestrator_route":
            return {"results": [{"decision": "accept"}]}
        return {"error": "disabled in test"}

    out = llm.orchestrate("没有在途任务。用户输入：新建任务，为示例项目编写排序函数及单元测试。",
                          capture, max_steps=2)
    return out.ok and actions == [("orchestrator_route", ["accept"])]


def check_vision(llm):
    img = base64.b64encode(sample_png((0, 0, 255))).decode()
    reply = llm._chat_messages([{"role": "user", "content": [
        {"type": "text", "text": "图像是什么颜色？只回答一个汉字。"},
        {"type": "image_url", "image_url": {"url": "data:image/png;base64," + img}}
    ]}])
    return reply["content"].strip() == "蓝"


def check_stream(llm):
    chunks = []
    result = llm.notify("test-001", True, "推荐位回归测试全部通过，共17项。",
                        on_delta=chunks.append, original_request="验证推荐位")
    return result.ok and len(chunks) > 1 and "17" in "".join(chunks) and "17" in result.text


def check_summary(llm):
    result = llm.synthesize_digest({"timeLabel": "今天", "pendingCount": 1, "highCount": 1,
                                    "focusTasks": [{"title": "排查首页推荐位重复问题"}]})
    return result.ok and "推荐位" in result.text


def cases(router):
    for tier, entry in TIER_DEFAULTS.items():
        yield tier, entry["model"], check_model
    yield "vision", "Qwen/Qwen3-VL-8B-Instruct", check_vision
    for tier in ("standard", "flagship"):
        yield "vision_" + tier, TIER_DEFAULTS[tier]["model"], check_vision
    yield "tools", router, check_tools
    yield "stream_delivery", router, check_stream
    yield "digest", router, check_summary
    yield "greeting", router, lambda llm: route(llm, "你好", "ignore")
    yield "new_task", router, lambda llm: route(llm, "新开任务，帮我排查首页推荐位重复的问题", "accept")
    yield "follow_up", router, lambda llm: route(llm, "接着修复同一处推荐位问题，再补个测试", "attach", "task-0001")


def route(llm, text, expected, target=None):
    decision, out = llm.route(text, "task-0001 正在修复首页推荐位重复" if target else "", task_hint=target)
    return out.ok and decision.action == expected and decision.task_id == target


def run_case(config, item):
    name, model, check = item
    started = time.monotonic()
    row = {"name": name, "model": model, "ok": False}
    try:
        row["ok"] = bool(check(RouterLLM(model=model, **config)))
    except Exception as exc:
        row["error"] = type(exc).__name__
        row["http_status"] = getattr(exc, "code", None)
    row["ms"] = round((time.monotonic() - started) * 1000)
    return row


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--live", action="store_true", required=True)
    config, router = provider()
    with ThreadPoolExecutor(max_workers=3) as pool:
        jobs = [pool.submit(run_case, config, case) for case in cases(router)]
        failed = 0
        for job in as_completed(jobs):
            row = job.result()
            print(json.dumps(row), flush=True)
            failed += not row["ok"]
    return int(failed > 0)


if __name__ == "__main__":
    sys.exit(main())
