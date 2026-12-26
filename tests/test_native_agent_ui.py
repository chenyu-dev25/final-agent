"""Native model selection stays separate from FA's saved execution tiers."""
import json
import unittest

from playwright.sync_api import expect

import test_inbox_focus_ui as fixture


class NativeAgentUI(unittest.TestCase):
    def setUp(self):
        self.page, self.errors, self.posts, _ = fixture.InboxPreviewTests.open_inbox(
            self, lambda q: dict(candidates=[]))
        self.page.add_init_script("window.__FA_PROMPT_TOKEN__ = 'test-only'")
        self.agents = [dict(id=key, name=label, kind="agent", available=True, ready=True,
                            status="ready", authNote="本机已登录")
                       for key, label in (("pi", "Pi"), ("antigravity", "Antigravity"))]
        self.policy = dict(defaultRuntime="pi", allowed=["pi", "antigravity"], revision=1,
                           order=["pi", "antigravity"], supported=["pi"], protocols={"pi": "chat"},
                           nativeOnly=["antigravity"], profiles=[], mcp={}, native={})
        self.page.route("**/api/runtimes", lambda r: r.fulfill(json=dict(runtimes=self.agents, summary={})))

        def policy(route):
            data = route.request.post_data_json
            if data.get("save"):
                self.policy.update(allowed=data["allowed"], defaultRuntime=data["defaultRuntime"],
                                   revision=self.policy["revision"] + 1)
            route.fulfill(json=self.policy)

        self.page.route("**/api/runtime-policy", policy)

    def select(self, agent):
        self.page.click("#manual-runtime")
        option = self.page.locator(f"#runtime-options [data-agent={agent}]")
        expect(option.locator(".rt-ico svg")).to_have_count(1)
        option.click()
        expect(self.page.locator("#manual-runtime")).to_have_attribute("data-agent", agent)

    def test_native_selection_skips_api_binding_and_keeps_previous_tier(self):
        page = self.page
        page.reload()
        expect(page.locator("#manual-runtime")).to_have_attribute("data-agent", "pi")
        page.click("#tier-btn")
        page.click('#tier-menu [data-tier="flagship"]')
        previous = page.evaluate("window.__faTierState()")
        self.assertEqual(previous["tier_preference"], "flagship")
        self.select("antigravity")
        expect(page.locator("#manual-runtime")).to_contain_text("Antigravity")
        expect(page.locator("#tier-picker")).to_be_hidden()
        page.fill("#composer-box textarea", "读取当前目录的项目说明")
        with page.expect_request("**/api/send") as sent:
            page.locator(".send").click()
        body = sent.value.post_data_json
        self.assertEqual(body["tier_preference"], "auto")
        self.assertNotIn("tier_models", body)
        self.assertNotIn("runtime", body)
        self.assertEqual(self.policy["defaultRuntime"], "antigravity")
        page.click("#open-settings")
        page.click('.snav[data-page=runtime]')
        expect(page.locator("#rt-item-antigravity")).to_be_visible()
        page.click("#rt-compat-start")
        expect(page.locator("#rp-agents")).to_contain_text("Pi")
        expect(page.locator("#rp-agents")).not_to_contain_text("Antigravity")
        page.click("#rp-cancel")
        page.click("#back-home")
        self.select("pi")
        expect(page.locator("#tier-picker")).to_be_visible()
        self.assertEqual(page.evaluate("window.__faTierState()"), previous)
        self.assertEqual(self.errors, [])

    def test_waiting_native_session_opens_only_on_click_and_keeps_reply(self):
        page = self.page
        task = dict(id="task-0001", text="读取项目说明", state="waiting", round=1,
                    runtime="antigravity", routing_mode="runtime_default", session_id="fa-session",
                    question="请确认读取权限。", needs_decision=True, request_ids=["r1"])
        events = [dict(seq=1, kind="ack", text="已派发给 Antigravity 【使用指定执行器的默认模型】",
                       request_id="r1"),
                  dict(seq=2, kind="router", purpose="attention", task_id=task["id"], round=0,
                       request_id="r0", text="上一轮问题"),
                  dict(seq=3, kind="router", purpose="attention", task_id=task["id"], round=1,
                       request_id="r1", text=task["question"])]

        def poll(route):
            batch = events.copy()
            events.clear()
            route.fulfill(json=dict(events=batch))

        page.route("**/api/tasks.json*", lambda r: r.fulfill(json=dict(tasks=[task])))
        page.route("**/api/events*", poll)
        page.reload()
        expect(page.locator(".router-ack .bubble-assistant")).to_have_text("已派发给 Antigravity")
        row = page.locator('.decision-row[data-round="1"]')
        expect(row.locator(".decision-reply")).to_be_visible()
        expect(row.locator(".native-open")).to_have_count(0)
        task["native_id"] = "bound-session"
        link = row.locator(".native-open")
        expect(link).to_be_visible()
        expect(link).to_have_text("在 Antigravity 中打开")
        expect(page.locator('.decision-row[data-round="0"] .native-open')).to_have_count(0)
        self.assertNotIn("/api/open-native-session", [url for url, _ in self.posts])
        with page.expect_request("**/api/open-native-session") as opened:
            link.click()
        self.assertEqual(opened.value.post_data_json, dict(task_id=task["id"], session_id="fa-session"))
        row.locator(".decision-reply").click()
        expect(page.locator("#followup-chip")).to_be_visible()
        self.assertNotIn("/api/send", [url for url, _ in self.posts])
        task.update(needs_decision=False, state="running")
        expect(link).to_have_count(0)
        self.assertEqual(self.errors, [])

    def test_result_preparation_stays_visible_after_worker_exits(self):
        page = self.page
        task = dict(id="task-0001", text="调研两个项目", state="completed", round=1,
                    runtime="antigravity", request_ids=["r1"], reporting=True)
        events = [dict(seq=1, kind="ack", text="已派发给 Antigravity", request_id="r1")]

        def poll(route):
            route.fulfill(json=dict(events=events.copy()))
            events.clear()

        page.route("**/api/tasks.json*", lambda r: r.fulfill(json=dict(tasks=[task])))
        page.route("**/api/events*", poll)
        page.reload()
        status = page.locator(".router-ack .dispatch-activity")
        item = page.locator('#task-list .task[data-id="task-0001"]')
        expect(status.locator(".typing-label")).to_have_text("正在整理结果…")
        expect(status.locator(".dispatch-route")).to_have_text("第 2 轮")
        expect(item).to_contain_text("整理中")
        task.pop("reporting")
        expect(status).to_have_count(0)
        expect(item).to_contain_text("已完成")

    def test_tool_permission_only_for_current_round_and_explicit_click(self):
        page = self.page
        detail = "<img src=x onerror=alert(1)>\n" + ("cat /workspace/README.md\n" * 60) + "end"
        permission = dict(id="request-A", tool="读取文件", detail=detail, round=1)
        task = dict(id="task-0001", text="读取项目说明", state="running", round=1,
                    runtime="antigravity", permission=permission)
        other = dict(task, id="task-0002", text="另一个任务", round=2)
        calls, headers = [], []

        def poll(route):
            headers.append(route.request.headers.get("x-fa-prompt-token"))
            route.fulfill(json=dict(tasks=[other, task]))

        def decide(route):
            req = route.request
            calls.append((req.method, req.headers.get("x-fa-prompt-token"), req.post_data_json))
            route.fulfill(status=200 if len(calls) == 1 else 409, json={"ok": len(calls) == 1})

        page.route("**/api/tasks.json*", poll)
        page.route("**/api/tool-permission", decide)
        page.reload()
        card = page.locator(".tool-permission")
        expect(card).to_have_count(1)
        expect(card).to_contain_text("Antigravity 请求读取文件")
        self.assertEqual(card.locator("pre").text_content(), detail)
        expect(card.locator("pre img")).to_have_count(0)
        page.click('#task-list .task[data-id="task-0002"]')
        expect(card).to_be_hidden()
        item = page.locator('#task-list .task[data-id="task-0001"]')
        expect(item).to_contain_text("待授权")
        item.click()
        expect(card.locator("pre")).to_be_focused()
        card.locator("pre").evaluate("el => el.scrollTop = 100")
        with page.expect_response("**/api/tasks.json*"):
            card.locator(".allow-once").evaluate("el => el.click()")
        self.assertEqual(card.locator("pre").evaluate("el => el.scrollTop"), 100)
        self.assertEqual(calls, [])
        card.get_by_role("button", name="允许一次").click()
        expect(card).to_have_count(0)
        expect(item).not_to_contain_text("待授权")
        with page.expect_response("**/api/tasks.json*"):
            pass
        expect(card).to_have_count(0)
        permission.update(id="request-B", detail="read /workspace/LICENSE")
        expect(card.locator("pre")).to_have_text(permission["detail"])
        card.get_by_role("button", name="拒绝").click()
        expect(card).to_have_count(0)
        self.assertEqual(set(headers), {"test-only"})
        self.assertEqual(calls, [
            ("POST", "test-only", dict(task_id=task["id"], round=1, id="request-A", allow=True)),
            ("POST", "test-only", dict(task_id=task["id"], round=1, id="request-B", allow=False)),
        ])
        self.assertNotIn("request-A", page.evaluate("JSON.stringify(localStorage)"))
        self.assertEqual(self.errors, [])

    def test_tool_permission_disappears_on_stop_or_expiry_and_retry_requires_click(self):
        page = self.page
        task = dict(id="task-0001", text="任务", state="running", round=0, runtime="antigravity",
                    permission=dict(id="pending", tool="读取文件", detail="/workspace", round=0))
        calls = []

        def decide(route):
            calls.append(route.request.post_data_json)
            route.fulfill(status=503, json={"ok": False})

        page.route("**/api/tasks.json*", lambda r: r.fulfill(json=dict(tasks=[task])))
        page.route("**/api/tool-permission", decide)
        page.reload()
        card = page.locator(".tool-permission")
        card.locator(".deny-once").click()
        expect(card).to_contain_text("请重试")
        expect(card.locator(".deny-once")).to_be_enabled()
        task["state"] = "stopping"
        expect(card).to_have_count(0)
        task.update(state="running", permission=dict(id="next", tool="读取文件", detail="/a", round=0))
        expect(card).to_be_visible()
        del task["permission"]
        expect(card).to_have_count(0)
        self.assertEqual(calls, [dict(task_id=task["id"], round=0, id="pending", allow=False)])
        self.assertEqual(self.errors, [])

    def test_display_native_model_only_and_hide_unready_agent(self):
        page = self.page
        self.agents[1].update(ready=False, status="needs_auth")
        execution = dict(runtime="antigravity", model="", actual_model="gemini-4-neon-high", routing_mode="runtime_default")
        task = dict(id="task-0001", text="读取项目说明", state="completed", round=0,
                    native_id="native-receipt", session_id="fa-session", **execution)
        events = [dict(seq=1, kind="delivery", text=json.dumps(dict(
            task_id=task["id"], round=0, ok=True, text="已读取", execution=execution)))]
        page.route("**/api/tasks.json*", lambda r: r.fulfill(json=dict(tasks=[task])))
        page.route("**/api/events*", lambda r: r.fulfill(json=dict(events=events)))
        page.reload()
        expect(page.locator(".delivery-worker")).to_contain_text("Antigravity")
        expect(page.locator(".delivery-model")).to_have_text("gemini-4-neon-high")
        expect(page.locator("#task-list .task-tier")).to_have_count(0)
        expected_open = dict(task_id=task["id"], session_id=task["session_id"])
        with page.expect_request("**/api/open-native-session") as opened:
            page.locator("button.delivery-worker").click()
        self.assertEqual(opened.value.post_data_json, expected_open)
        expect(page.locator("#manual-runtime")).to_have_attribute("data-agent", "pi")
        page.click("#manual-runtime")
        expect(page.locator("#runtime-options [data-agent=antigravity]")).to_have_count(0)
        page.keyboard.press("Escape")
        page.click("#task-list .task")
        expect(page.locator(".task-detail-meta")).to_contain_text("Antigravity")
        expect(page.locator(".task-detail-meta")).to_contain_text("gemini-4-neon-high")
        expect(page.locator(".native-open")).to_have_text("在 Antigravity 中打开")
        with page.expect_request("**/api/open-native-session") as opened:
            page.locator(".native-open").click()
        self.assertEqual(opened.value.post_data_json, expected_open)
        self.assertEqual(self.errors, [])
