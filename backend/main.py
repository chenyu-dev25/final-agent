"""FA Router TUI — dsh superagent 体验的最小可亲手感受版。

dsh 的形态：用户只面对主会话（这里就是 TUI 输入行）；任务派给后台 runtime
（这里固定 pi）；后台完成的消息"自己到达"主会话（effects relay 队列推送），
不需要用户再输入任何东西；运行中的任务可以追加输入（续接同一 pi 会话）。

体验清单（对照 dsh superagent 能力）：
  1. 输入即回执（ack），主会话立刻可以继续说话 —— 输入永不阻塞
  2. 后台 pi 完成时主动推送 ✓ 消息到主会话
  3. 多任务并行，互不干扰
  4. 给运行中任务追加输入 → 排队 → 当前轮结束后续接同一会话
  5. 失败如实回报原因，不静默

用法：
  python3 main.py                 # 用真实 pi
  python3 main.py --cli fake_pi.py  # 用替身（不联网）
命令：
  任意文本            新任务
  /append task-0001 文本   追加到任务
  /status            查看全部任务
  /quit              退出
"""
from __future__ import annotations

import argparse
import os
import sys
import threading
import time
from typing import Optional

import notices
from adapters import PiAdapter
from effects import Effects, make_launch_effect, make_relay_effect
from engine import COMPLETED, FAILED, STOPPED, TERMINAL, Engine
from router_llm import RouterLLM

PROMPT = "❯ "
_print_lock = threading.Lock()
_engine = Engine()
_effects = Effects()
_adapter: Optional[PiAdapter] = None
_router_llm: Optional[RouterLLM] = None
_runtime_name = "pi"
_active_lock = threading.Lock()
_active_workers = 0


def _worker_enter() -> None:
    global _active_workers
    with _active_lock:
        _active_workers += 1


def _worker_leave() -> None:
    global _active_workers
    with _active_lock:
        _active_workers -= 1


def print_main(text: str) -> None:
    """主会话显示：清掉输入行、打印、恢复提示符（后台推送不打断输入）。"""
    with _print_lock:
        sys.stdout.write("\r\033[2K" + text + "\n" + PROMPT)
        sys.stdout.flush()


def relay(text: str) -> None:
    """一条要进主会话的消息：经 effects 队列（对齐 dsh 的 relay kind）。"""
    _effects.enqueue("relay", text, {"text": text})


def _relay_terminal(task_id: str, ok: bool) -> None:
    """终态推送：Router LLM 转述优先（≤60 字新通知），失败降级模板，原结果不丢。

    对齐 dsh replies.md："the orchestrator extracts delivery facts and writes a
    new notification; it must not forward the report or compress it point by
    point."（转述在 worker 线程里调，LLM 延迟不阻塞输入行。）
    """
    task = _engine.get(task_id)
    outcome = _router_llm.notify(task_id, ok, task.result if ok else task.error)
    if outcome.ok:
        mark = "✓" if ok else "✗"
        relay(f"{mark} {task_id}（Router 转述）：{outcome.text}")
        return
    relay(notices.terminal_report(task))


def run_task_rounds(task_id: str) -> None:
    """一个任务的轮循环：跑一轮 pi → 终态 relay → 若有排队追加则续接同一会话再跑。"""
    _worker_enter()
    try:
        task = _engine.get(task_id)
        result = _adapter.run(task.text, task.session_id, task_id=task_id)
        reported = _engine.report(task_id, result.ok, result.output)
        if reported.state == STOPPED:
            return  # 人已显式停止：stop 回执已发，终态通知不再重复（dsh: do not repeat）
        _relay_terminal(task_id, result.ok)
        # 排队追加续跑（dsh 的 delivery：前一轮结束把等待输入交给同一 session）
        while _engine.has_appends(task_id):
            merged = _engine.claim_round(task_id)
            if merged is None:
                break
            relay(f"· {task_id} 续接第 {_engine.get(task_id).round + 1} 轮（同一会话）")
            result = _adapter.run(merged, task.session_id, task_id=task_id)
            reported = _engine.report(task_id, result.ok, result.output)
            if reported.state == STOPPED:
                return
            _relay_terminal(task_id, result.ok)
    finally:
        _worker_leave()


def launch_worker(task_id: str) -> None:
    thread = threading.Thread(target=run_task_rounds, args=(task_id,), daemon=True,
                              name=f"worker-{task_id}")
    thread.start()


def settle_before_quit(max_wait: float = 120.0) -> None:
    """退出前等后台收尾：无活跃 worker + engine 全终态 + effects 队列排空。

    对齐 dsh 的关闭语义（waits for passes, effects and agents）。活跃 worker 计数
    覆盖 report→relay 的窗口，避免完成推送在退出竞态中丢失。
    """
    deadline = time.time() + max_wait
    while time.time() < deadline:
        with _active_lock:
            idle = _active_workers == 0
        done = all(t.state in TERMINAL for t in _engine.snapshot())
        if os.environ.get("FA_DEBUG"):
            sys.stderr.write("[settle] idle=%s done=%s tasks=%s\n" % (
                idle, done, [(t.id, t.state) for t in _engine.snapshot()]))
        if idle and done:
            break
        time.sleep(0.1)
    _effects.drain()


def handle_line(line: str) -> bool:
    """主会话输入分发。返回 False 表示退出。"""
    text = line.strip()
    if not text:
        return True
    if text in ("/quit", "/exit"):
        settle_before_quit()
        return False
    if text == "/status":
        relay(notices.status_view(_engine.snapshot()))
        return True
    if text.startswith("/stop "):
        task_id = text[len("/stop "):].strip()
        try:
            stopped = _engine.stop(task_id)
        except KeyError:
            relay(f"✗ 没有这个任务：{task_id}")
            return True
        _adapter.stop(task_id)
        relay(notices.stopped_notice(task_id))
        return True
    if text.startswith("/append "):
        rest = text[len("/append "):].split(None, 1)
        if len(rest) < 2:
            relay("用法：/append task-0001 要补充的话")
            return True
        task_id, append_text = rest[0], rest[1].strip()
        try:
            task = _engine.append(task_id, append_text)
        except KeyError:
            relay(f"✗ 没有这个任务：{task_id}")
            return True
        if task is None:
            relay(notices.append_refused_notice(task_id))
            return True
        relay(notices.task_queued(task_id, append_text))
        if task.state in (COMPLETED, FAILED):
            _effects.enqueue("launch", task.id, {"task_id": task.id})
        return True
    # Router 大脑研判（dsh 主会话六种决定：accept/attach/stop/inspect/status/ignore）。
    # LLM 不可用或失败 → 全部降级为 accept + 模板回执（FA 退化为纯任务分发器）。
    decision, outcome = _router_llm.route(text, notices.status_view(_engine.snapshot()))
    if decision.action == "ignore":
        relay(decision.chat_reply or "我在。要说任务直接说，想看进展可以问我。")
        return True
    if decision.action == "status":
        relay(notices.status_view(_engine.snapshot()))
        return True
    if decision.action == "inspect" and decision.task_id:
        try:
            detail = _engine.get(decision.task_id).detail()
        except KeyError:
            relay(f"没有这个任务：{decision.task_id}")
            return True
        answer = _router_llm.inspect_answer(text, detail)
        relay(answer.text if answer.ok else notices.inspect_view(_engine.get(decision.task_id)))
        return True
    if decision.action == "stop" and decision.task_id:
        try:
            stopped = _engine.stop(decision.task_id)
        except KeyError:
            relay(f"没有这个任务：{decision.task_id}")
            return True
        _adapter.stop(decision.task_id)
        relay(decision.ack or notices.stopped_notice(decision.task_id))
        return True
    if decision.action == "attach" and decision.task_id:
        try:
            existing = _engine.get(decision.task_id)
        except KeyError:
            relay(f"没有这个任务：{decision.task_id}，我按新任务处理。")
            existing = None
        if existing is not None and existing.state == STOPPED:
            relay(notices.append_refused_notice(decision.task_id))
            return True
        if existing is not None:
            task = _engine.append(decision.task_id, text)
            relay(decision.ack or notices.task_queued(decision.task_id, text))
            if task.state in (COMPLETED, FAILED):
                # 已结束任务的追加：恢复运行，续接同一会话（dsh 的人的消息恢复 Ticket）
                _effects.enqueue("launch", task.id, {"task_id": task.id})
            return True
        # 任务不存在：落到下方按新任务处理
    task = _engine.create(text)
    relay(decision.ack or notices.task_accepted(task, _runtime_name))
    _effects.enqueue("launch", task.id, {"task_id": task.id})
    return True


def main() -> None:
    global _adapter, _runtime_name, _router_llm
    parser = argparse.ArgumentParser(description="FA Router TUI (dsh superagent 行为的最小体验)")
    parser.add_argument("--cli", default="pi", help="runtime 可执行文件（默认 pi；测试可用 fake_pi.py）")
    parser.add_argument("--timeout", type=float, default=None, help="指定每轮硬超时秒数，默认按活动计时")
    parser.add_argument("--router-model", default=None, help="Router 研判模型（默认 GLM-5.3-Flash；key 走环境变量 FA_ROUTER_API_KEY）")
    args = parser.parse_args()
    _adapter = PiAdapter(cli=args.cli, timeout=args.timeout)
    _router_llm = RouterLLM(model=args.router_model) if args.router_model else RouterLLM()
    _runtime_name = "pi" if args.cli == "pi" else args.cli

    _effects.handle("launch", make_launch_effect(_engine, launch_worker))
    _effects.handle("relay", make_relay_effect(print_main))
    _effects.start()

    print("FA Router（dsh superagent 模式 · runtime=%s）" % _runtime_name)
    print("Router 大脑：%s" % ("LLM " + _router_llm._model if _router_llm.configured else "未配置（降级：纯任务分发器，回执用模板）"))
    print("输入任务直接回车；/append task-0001 文本 追加；/status 查看；/quit 退出")
    print(PROMPT, end="", flush=True)
    try:
        for line in sys.stdin:
            if not handle_line(line.rstrip("\n")):
                break
    except KeyboardInterrupt:
        pass
    finally:
        _effects.close()
        print("\r\033[2Kbye")


if __name__ == "__main__":
    main()
