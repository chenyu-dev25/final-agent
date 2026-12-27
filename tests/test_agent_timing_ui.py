"""Per-round execution timing, using intercepted local traffic and no real sessions."""
import json
import os
from pathlib import Path
import time
import unittest

from playwright.sync_api import expect

import test_inbox_focus_ui as fixture


def timing(phase, launch=None, run=None, back=None, elapsed=0, *, started=None):
    if started is None:
        started = time.time() - elapsed / 1000
    return dict(phase=phase, launch_ms=launch, run_ms=run, return_ms=back, elapsed_ms=elapsed,
                started_at=started, phase_at=started + ((launch or 0) + (run or 0)) / 1000)


class AgentTimingUI(unittest.TestCase):
    def setUp(self):
        self.page, self.errors, _, _ = fixture.InboxPreviewTests.open_inbox(
            self, lambda _: dict(candidates=[], counts={"pending": 0}, filteredCount=0), desktop=True)
        self.events = []
        self.seq = 0
        self.tasks = []
        self.page.route("**/api/events?*", self.poll)
        self.page.route("**/api/tasks.json", lambda r: r.fulfill(json=dict(tasks=self.tasks)))

    def tearDown(self):
        self.assertFalse(self.errors)

    def poll(self, route):
        events, self.events = self.events, []
        route.fulfill(json=dict(events=events))

    def emit(self, kind, text="", rid="req-1", round_no=0, task_id="task-1", **more):
        self.seq += 1
        self.events.append(dict(seq=self.seq, kind=kind, text=text, task_id=task_id,
                                request_id=rid, round=round_no, runtime="codex", **more))

    def deliver(self, data, rid="req-1", round_no=0):
        answer = dict(task_id="task-1", round=round_no, request_ids=[rid], artifacts=[],
                      execution=dict(runtime="codex", model="demo-model", timing=data),
                      text="已补充第 6 页的新增用户数。", ok=True)
        self.emit("delivery", json.dumps(answer), rid, round_no)

    def shot(self, name):
        if directory := os.environ.get("FA_TIMING_SHOTS"):
            self.page.screenshot(path=Path(directory) / (name + ".png"))

    def test_progress_stream_and_delivery_share_one_timing(self):
        self.emit("user", "把今天的新增用户数补到昨天的项目汇报里。")
        self.emit("ack", "已交给 Codex，继续昨天的项目汇报。")
        started = time.time()
        self.emit("agent_timing", timing=timing("starting", started=started))
        strip = self.page.locator(".thread .agent-timing")
        expect(strip.locator(".is-current")).to_contain_text("进程启动")
        self.emit("agent_timing", timing=timing("running", 182, elapsed=182, started=started))
        expect(strip.locator(".is-current")).to_contain_text("Agent 处理")
        expect(strip).to_contain_text("182 ms")
        expect(strip).to_contain_text("—")
        current = strip.locator(".is-current b")
        expect(current).not_to_have_text(current.inner_text())
        self.shot("agent-running")
        self.emit("agent_timing", timing=timing("returning", 182, 3890, elapsed=4072, started=started))
        self.emit("delivery_delta", "task-1:0:正在汇总")
        expect(self.page.locator(".router-delivery .is-current")).to_contain_text("结果回传")
        expect(strip).to_have_count(1)
        self.deliver(timing("done", 182, 3890, 72, 4144, started=started))
        expect(strip.locator("b")).to_have_text(["182 ms", "3.89 秒", "72 ms", "4.14 秒"])
        expect(strip.locator(".is-current")).to_have_count(0)
        expect(self.page.locator(".router-delivery .bubble-assistant")).to_have_text("已补充第 6 页的新增用户数。")
        self.shot("agent-completed")
        self.emit("user", "再改一下图例", rid="req-2", round_no=1)
        self.emit("ack", "继续昨天的项目汇报", rid="req-2", round_no=1)
        self.emit("agent_timing", rid="req-2", round_no=1, timing=timing("running", 37, elapsed=120))
        expect(strip).to_have_count(2)
        expect(strip.last).to_contain_text("37 ms")
        self.deliver(timing("stopped", 37, 512, None, 549), rid="req-2", round_no=1)
        expect(strip.last.locator("b")).to_have_text(["37 ms", "512 ms", "—", "549 ms"])
        expect(strip.first).to_contain_text("4.14 秒")
        expect(strip.last).to_contain_text("已停止")
        self.emit("agent_timing", rid="req-2", round_no=1, timing=timing("running", 37, elapsed=120))
        self.deliver(None, rid="req-3", round_no=2)
        expect(self.page.locator(".router-delivery")).to_have_count(3)
        expect(strip).to_have_count(2)
        expect(self.page.locator(".agent-timing.is-live")).to_have_count(0)

    def test_waiting_for_exit_keeps_the_answer_duration_fixed(self):
        self.emit("user", "生成图例")
        self.emit("ack", "交给 Codex")
        self.emit("agent_timing", timing=timing("finishing", 12, 1780, elapsed=2150))
        strip = self.page.locator(".thread .agent-timing")
        expect(strip.locator(".is-current")).to_contain_text("进程收尾")
        clock = strip.locator(".is-current b")
        expect(clock).not_to_have_text(clock.inner_text())
        expect(strip).to_contain_text("1.78 秒")
        self.deliver(dict(timing("done", 12, 1780, 3, 4125), finish_ms=2330))
        expect(strip.locator("b")).to_have_text(["12 ms", "1.78 秒", "2.33 秒", "3 ms", "4.13 秒"])
        expect(strip.locator(".is-current")).to_have_count(0)

    def test_receipt_uses_only_its_own_round_and_handles_missing_data(self):
        for n, model in enumerate(["model-a","model-b"]):
            rid = "receipt-" + str(n)
            self.emit("user","任务",rid=rid, round_no=n)
            fields = dict(runtime="codex",model=model,actual_model=model if not n else "",
                          tier="standard",routing_reason="手动指定" if not n else "保留原模型")
            if n == 0:
                fields["timing"] = dict(timing("done", 12, 943, 34, 1000),finish_ms=11,dispatch_ms=260)
            self.emit("delivery",json.dumps(dict(task_id="task-1",round=n,execution=fields,
                      request_ids=[rid],text="已完成",ok=True)),rid=rid,round_no=n)
        trigger = self.page.locator(".delivery-model")
        expect(trigger).to_have_count(2)
        trigger.first.click()
        dialog = self.page.get_by_role("dialog", name="本轮执行详情")
        expect(dialog).to_contain_text("手动指定")
        expect(dialog).to_contain_text("model-a")
        expect(dialog).not_to_contain_text("model-b")
        expect(dialog.locator(".receipt-total")).to_contain_text("1.26 秒")
        expect(dialog.locator(".receipt-track")).to_have_count(5)
        self.page.keyboard.press("Escape")
        expect(trigger.first).to_be_focused()
        trigger.last.click()
        expect(dialog).to_contain_text("执行器未回报")
        expect(dialog).to_contain_text("model-b")
        expect(dialog.locator(".receipt-total")).to_have_count(0)
        dialog.get_by_role("button", name="关闭").click()
        expect(dialog).to_have_count(0)

    def test_task_snapshot_restores_current_round(self):
        task = dict(id="task-1", text="继续项目汇报", state="running", runtime="codex", question="",
                    request_ids=["req-1"], round=0, timing=timing("running", 215, elapsed=1500))
        self.tasks = [task]
        self.emit("user", task["text"])
        self.emit("ack", "已交给 Codex")
        self.page.reload()
        expect(self.page.locator(".router-ack .agent-timing")).to_contain_text("215 ms")
        task.update(state="completed", timing=timing("done", 215, 1050, 83, 1348))
        self.deliver(task["timing"])
        self.page.locator(".delivery-task").click()
        expect(self.page.locator(".task-detail .agent-timing b")).to_have_text(
            ["215 ms", "1.05 秒", "83 ms", "1.35 秒"])

    def test_overlapping_requests_keep_timing_separate(self):
        self.emit("user", "更新汇报")
        self.emit("router_phase", "正在准备执行")
        self.emit("agent_timing", timing=timing("running", 80, elapsed=1000))
        expect(self.page.locator(".live-typing .agent-timing")).to_contain_text("80 ms")
        self.emit("ack", "已交给 Codex")
        self.emit("user", "检查导出问题", rid="other", task_id="other-task")
        self.emit("ack", "已接收任务", rid="other", task_id="other-task")
        self.emit("agent_timing", rid="other", task_id="other-task", timing=timing("running", 190, elapsed=500))
        expect(self.page.locator(".router-ack .agent-timing")).to_have_count(2)
        self.deliver(timing("done", 80, 1843, 29, 1952))
        expect(self.page.locator(".router-delivery .agent-timing")).to_contain_text("80 ms")
        expect(self.page.locator(".agent-timing.is-live")).to_contain_text("190 ms")
        self.page.locator("#toggle-panel").click()
        self.assertTrue(self.page.locator(".agent-timing.is-live").evaluate(
            "el => el.scrollWidth <= el.clientWidth + 1"))

    def test_send_before_receipt_through_queue_to_result(self):
        held = []
        self.page.route("**/api/send", lambda route: held.append(route))
        self.page.locator(".composer-box textarea").fill("继续整理项目汇报")
        with self.page.expect_request("**/api/send"):
            self.page.locator(".send").click()
        status = self.page.locator(".live-typing")
        expect(status.locator("[role=status]")).to_have_text("正在发送")
        clock = status.locator(".dispatch-clock")
        expect(clock).not_to_have_text(clock.inner_text())
        route, = held
        rid = route.request.post_data_json["request_id"]
        route.fulfill(json=dict(ok=True, request_id=rid))
        expect(status).to_contain_text("FA 正在调度")
        self.emit("user", "继续整理项目汇报", rid=rid, time=time.time() - 1)
        self.emit("router_phase", "正在核对历史任务", rid=rid)
        expect(status).to_contain_text("正在核对历史任务")
        expect(status.locator(".dispatch-note")).to_have_count(0)
        self.tasks = [dict(id="task-1", text="继续整理项目汇报", state="queued", runtime="codex",
                           request_ids=[rid], round=0)]
        self.emit("ack", "已排队", rid=rid)
        queued = self.page.locator(".router-ack .dispatch-clock")
        expect(queued).to_be_visible()
        expect(status).to_have_count(0)
        self.tasks[0]["state"] = "running"
        self.emit("agent_timing", rid=rid, timing=dict(timing("running", 8, elapsed=64), dispatch_ms=1463))
        strip = self.page.locator(".thread .agent-timing")
        expect(strip.locator(".timing-dispatch")).to_contain_text("1.46 秒")
        expect(self.page.locator(".dispatch-clock")).to_have_count(0)
        self.deliver(dict(timing("done", 8, 2510, 19, 2537), dispatch_ms=1463), rid)
        expect(strip.locator("b")).to_have_text(["1.46 秒", "8 ms", "2.51 秒", "19 ms", "4.00 秒"])
        expect(strip.locator(".is-current")).to_have_count(0)
        self.page.set_viewport_size({"width": 860, "height": 750})
        self.assertTrue(strip.evaluate("el => el.scrollWidth <= el.clientWidth + 1"))

    def test_legacy_round_uses_only_its_received_time_and_respects_explicit_null(self):
        for n, duration in enumerate([{}, {"dispatch_ms": None}, {"dispatch_ms": 0}]):
            rid = "history-" + str(n)
            self.emit("user", "更新图例", rid=rid, round_no=n, time=100.0)
            self.deliver(dict(timing("done", 8, 2490, 2, 2500, started=100.198), **duration), rid, n)
        rows = self.page.locator(".thread .router-delivery .agent-timing")
        expect(rows).to_have_count(3)
        expect(rows.nth(0).locator(".timing-dispatch b")).to_have_text("198 ms")
        expect(rows.nth(0).locator(".timing-total b")).to_have_text("2.70 秒")
        expect(rows.nth(1).locator(".timing-dispatch")).to_have_count(0)
        expect(rows.nth(1).locator(".timing-total")).to_contain_text("执行合计")
        expect(rows.nth(2).locator(".timing-dispatch b")).to_have_text("0 ms")
        expect(rows.nth(2).locator(".timing-total b")).to_have_text("2.50 秒")

    def test_failed_send_retires_progress(self):
        self.page.route("**/api/send", lambda r: r.fulfill(status=400, json=dict(error="请检查附件")))
        self.page.locator(".composer-box textarea").fill("发一条带附件的任务")
        with self.page.expect_response("**/api/send"):
            self.page.locator(".send").click()
        expect(self.page.locator(".dispatch-clock, .live-typing")).to_have_count(0)
        expect(self.page.locator(".thread")).to_contain_text("请检查附件")
