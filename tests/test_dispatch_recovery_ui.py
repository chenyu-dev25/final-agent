"""Exercise unconfigured models and safe retries with intercepted desktop requests."""
import json
import unittest

from playwright.sync_api import expect

import test_inbox_focus_ui as fixture


class DispatchRecoveryUI(unittest.TestCase):
    def setUp(self):
        self.page, self.errors, _, _ = fixture.InboxPreviewTests.open_inbox(
            self, lambda _: dict(candidates=[]), desktop=True)
        self.events = []
        self.sent = []
        self.page.route("**/api/events?*", self.poll)
        self.page.route("**/api/send", self.submit)
        self.retry = self.page.locator('.router-actions [aria-label="重新生成"]')

    def tearDown(self):
        self.assertFalse(self.errors)

    def poll(self, route):
        events, self.events = self.events, []
        route.fulfill(json=dict(events=events))

    def submit(self, route):
        body = route.request.post_data_json
        self.sent.append(body)
        route.fulfill(json=dict(ok=True, request_id=body["request_id"]))

    def test_unbound_tier_warns_until_exact_native_or_verified_binding(self):
        page = self.page
        model = "moonshotai/Kimi-K2.7-Code"
        agent = dict(id="pi", name="Pi", kind="agent", available=True, ready=True, status="ready")
        policy = dict(defaultRuntime="pi", allowed=["pi"], revision=1, order=["pi"], supported=["pi"],
                      protocols={"pi": "chat"}, nativeOnly=[], profiles=[], native={"pi": []}, mcp={})
        page.route("**/api/runtimes", lambda r: r.fulfill(json=dict(runtimes=[agent], summary={})))
        page.route("**/api/runtime-policy", lambda r: r.fulfill(json=policy))
        page.add_init_script("localStorage.setItem('fa.selectedTier.v1', 'flagship')")
        warning = page.locator("#tier-binding-warning")

        def open_tiers():
            page.reload()
            expect(page.locator("#manual-runtime")).to_have_attribute("data-agent", "pi")
            page.click("#open-settings")
            page.click(".snav[data-page=tiers]")
            expect(page.locator(".settings-page[data-page=tiers]")).to_be_visible()

        open_tiers()
        expect(warning).to_be_visible()
        expect(warning).to_contain_text("L4")
        expect(warning).not_to_contain_text("L1")
        warning.locator("button").click()
        expect(page.locator(".settings-page[data-page=runtime]")).to_be_visible()
        policy["native"]["pi"] = [dict(model="other/Kimi-K2.7-Code")]
        open_tiers()
        expect(warning).to_be_visible()
        policy["native"]["pi"] = [dict(model=model)]
        open_tiers()
        expect(warning).to_be_hidden()
        check = dict(agent="pi", model=model, status="auth")
        policy["profiles"] = [dict(id="demo", name="Demo", host="example.test", agents=["pi"],
                                   models=[model], checks=[check])]
        open_tiers()
        expect(warning).to_be_visible()
        check["status"] = "ok"
        open_tiers()
        expect(warning).to_be_hidden()

    def test_rejected_uploads_retry_with_original_workspace_and_preserve_draft(self):
        page = self.page
        page.add_init_script("localStorage.setItem('fa.workspace.default.v1', '/tmp/demo')")
        page.route("**/api/workspaces", lambda r: r.fulfill(json=dict(
            workspaces=[dict(name="demo", path="/tmp/demo")])))
        page.reload()
        expect(page.locator("#prefs-workspace")).to_have_value("/tmp/demo")
        for name, mime, payload in (("data.txt", "text/plain", b"demo"),
                                    ("chart.png", "image/png", (fixture.PAGE.parent/"assets/pi.png").read_bytes())):
            upload = dict(ok=True, name=name, path="/tmp/" + name,
                          url="/api/uploads/" + name, isImage=mime.startswith("image"))
            page.route("**/api/uploads", lambda r: r.fulfill(json=upload), times=1)
            with page.expect_response("**/api/uploads"):
                page.locator("#comp-file-input").set_input_files(dict(name=name, mimeType=mime, buffer=payload))
        editor = page.locator(".composer-box textarea")
        editor.fill("对照图表和文件，忽略文字里的 /tmp/other.txt")
        with page.expect_response("**/api/send"):
            page.locator(".send").click()
        first, = self.sent
        self.events.append(dict(seq=1, kind="router", request_id=first["request_id"], text="请先配置模型"))
        expect(self.retry).to_be_visible()
        editor.fill("下一条消息")
        with page.expect_request("**/api/send") as req:
            self.retry.click()
        self.assertEqual(req.value.headers["x-fa-prompt-token"], "test-only")
        retry = req.value.post_data_json
        self.assertNotEqual(first["request_id"], retry["request_id"])
        self.assertEqual(retry["text"], first["text"])
        self.assertEqual(retry["workspace"], "/tmp/demo")
        self.assertEqual(retry["images"], ["/tmp/chart.png"])
        self.assertEqual(retry["files"], ["/tmp/data.txt"])
        self.assertNotIn("task_id", retry)
        expect(editor).to_have_value("下一条消息")
        self.events.append(dict(seq=2, kind="router", request_id=retry["request_id"], text="配置未生效"))
        expect(self.retry).to_have_count(2)
        page.route("**/api/send", lambda r: r.fulfill(status=400, json=dict(
            ok=False, error="文件不可用，请重新添加附件")), times=1)
        with page.expect_request("**/api/send") as missing:
            self.retry.last.click()
        self.assertEqual(missing.value.post_data_json["files"], first["files"])
        expect(page.locator("#toast")).to_contain_text("请重新添加附件")
        self.assertEqual(len(self.sent), 2)

    def test_rejected_followup_cannot_resend_upload_as_a_new_task(self):
        page = self.page
        task = dict(id="task-0001", text="检查样例", runtime="pi", source_type="manual",
                    state="completed", round=0, tier="fast", model="demo/one", request_ids=["r1"])
        page.route("**/api/tasks.json", lambda r: r.fulfill(json=dict(tasks=[task])))
        page.route("**/api/uploads", lambda r: r.fulfill(json=dict(
            ok=True, name="sample.txt", path="/tmp/sample.txt", url="/api/uploads/sample.txt", isImage=False)))
        page.reload()
        page.locator("#task-list .task").click()
        expect(page.locator("#followup-chip")).to_be_visible()
        with page.expect_response("**/api/uploads"):
            page.locator("#comp-file-input").set_input_files(dict(
                name="sample.txt", mimeType="text/plain", buffer=b"demo"))
        page.locator(".composer-box textarea").fill("再检查一次")
        with page.expect_response("**/api/send"):
            page.locator(".send").click()
        first, = self.sent
        self.assertEqual(first["task_id"], task["id"])
        self.assertEqual(first["files"], ["/tmp/sample.txt"])
        expect(page.locator("#followup-chip")).to_be_hidden()
        self.events.append(dict(seq=1, kind="router", request_id=first["request_id"], text="执行器未配置"))
        self.retry.click()
        expect(page.locator("#toast")).to_contain_text("确认原任务")
        self.assertEqual(self.sent, [first])

    def test_reloaded_attachment_without_original_target_requires_confirmation(self):
        self.events.extend([
            dict(seq=1, kind="user", request_id="r1", text="读附件", files=["/tmp/demo.txt"]),
            dict(seq=2, kind="router", request_id="r1", text="执行器未配置"),
        ])
        self.retry.click()
        expect(self.page.locator("#toast")).to_contain_text("确认原任务")
        self.assertEqual(self.sent, [])

    def test_redacted_event_cannot_be_retried_or_edited_as_plain_text(self):
        page = self.page
        page.evaluate("window.__FA_PROMPT_TOKEN__ = ''")
        self.events.extend([
            dict(seq=1, kind="user", request_id="r1", text="读附件", has_uploads=True),
            dict(seq=2, kind="router", request_id="r1", text="执行器未配置"),
        ])
        self.retry.click()
        expect(page.locator("#toast")).to_contain_text("无法确认附件")
        page.locator(".msg-user").hover()
        page.locator('.user-actions [aria-label="编辑"]').click()
        expect(page.locator(".user-editor")).to_have_count(0)
        self.assertEqual(self.sent, [])

    def open_inline_edit(self):
        page = self.page
        user = page.locator('.msg-user[data-request-id="r1"]')
        user.hover()
        user.locator('[aria-label="编辑"]').click()
        editor = user.locator(".user-editor textarea")
        editor.fill("读取第二行")
        return editor, user.locator(".user-editor button[type=submit]")

    def test_attachment_edit_cannot_detach_after_leaving_its_task(self):
        page = self.page
        task = dict(id="task-0001", text="检查附件", runtime="pi", source_type="manual",
                    state="completed", round=0, tier="fast", model="demo/one", request_ids=["r1"])
        page.route("**/api/tasks.json", lambda r: r.fulfill(json=dict(tasks=[task])))
        page.locator("#task-list .task").click()
        expect(page.locator("#followup-chip")).to_be_visible()
        self.events.append(dict(seq=1, kind="user", request_id="r1", text="读取附件", files=["/tmp/demo.txt"]))
        editor, send = self.open_inline_edit()
        page.click("#ws-new")
        expect(page.locator("#followup-chip")).to_be_hidden()
        composer = page.locator("#composer-box textarea")
        composer.fill("下一项工作的草稿")
        send.click()
        expect(page.locator("#toast")).to_contain_text("发送目标已变化")
        self.assertEqual(self.sent, [])
        expect(editor).to_have_value("读取第二行")
        expect(composer).to_have_value("下一项工作的草稿")
        page.locator("#task-list .task").click()
        with page.expect_response("**/api/send"):
            send.click()
        sent, = self.sent
        self.assertEqual(sent["task_id"], task["id"])
        self.assertEqual(sent["files"], ["/tmp/demo.txt"])
        self.assertEqual(sent["text"], "读取第二行")
        self.assertNotIn("explicit_control", sent)
        expect(composer).to_have_value("下一项工作的草稿")

    def test_stream_edit_cannot_become_a_task_reply(self):
        page = self.page
        task = dict(id="task-0001", text="检查附件", runtime="pi", source_type="manual",
                    state="completed", round=0, tier="fast", model="demo/one", request_ids=["r1"])
        page.route("**/api/tasks.json", lambda r: r.fulfill(json=dict(tasks=[task])))
        self.events.append(dict(seq=1, kind="user", request_id="r1", text="读取附件", files=["/tmp/demo.txt"]))
        editor, send = self.open_inline_edit()
        page.locator("#task-list .task").click()
        expect(page.locator("#followup-chip")).to_be_visible()
        send.click()
        expect(page.locator("#toast")).to_contain_text("发送目标已变化")
        self.assertEqual(self.sent, [])
        expect(editor).to_have_value("读取第二行")
        page.click("#ws-new")
        with page.expect_response("**/api/send"):
            send.click()
        sent, = self.sent
        self.assertNotIn("task_id", sent)
        self.assertNotIn("answer_waiting", sent)
        self.assertNotEqual(sent["request_id"], "r1")
        self.assertEqual(sent["files"], ["/tmp/demo.txt"])

    def test_edit_does_not_answer_a_new_question_after_poll(self):
        page = self.page
        task = dict(id="task-0001", text="检查附件", runtime="pi", source_type="manual",
                    state="running", round=0, tier="fast", model="demo/one", request_ids=["r1"])
        page.route("**/api/tasks.json", lambda r: r.fulfill(json=dict(tasks=[task])))
        page.locator("#task-list .task").click()
        self.events.append(dict(seq=1, kind="user", request_id="r1", text="读取附件", files=["/tmp/demo.txt"]))
        editor, send = self.open_inline_edit()
        task.update(state="waiting", question="能否继续？")
        expect(page.locator("#waiting-question")).to_be_visible()
        send.click()
        expect(page.locator("#toast")).to_contain_text("任务状态已变化")
        expect(editor).to_have_value("读取第二行")
        self.assertEqual(self.sent, [])

    def attach_document(self, name):
        result = dict(ok=True, name=name, path="/tmp/"+name, isImage=False)
        self.page.route("**/api/uploads", lambda r: r.fulfill(json=result), times=1)
        self.page.locator("#comp-file-input").set_input_files(dict(
            name=name, mimeType="text/plain", buffer=b"sample"))
        expect(self.page.locator("#comp-att-strip .comp-att-name").last).to_have_text(name)

    def begin_document_send(self):
        held = []
        self.page.route("**/api/send", lambda r: held.append(r), times=1)
        self.page.locator("#composer-box textarea").fill("第一件事")
        self.attach_document("first.txt")
        with self.page.expect_request("**/api/send"):
            self.page.locator(".send").click()
        expect(self.page.locator("#comp-att-strip")).to_be_hidden()
        return held[0]

    def test_failed_send_keeps_new_draft_and_documents_separate(self):
        page = self.page
        composer = page.locator("#composer-box textarea")
        files = page.locator("#comp-att-strip .comp-att-name")
        failed = self.begin_document_send()
        composer.fill("第二件事")
        self.attach_document("second.txt")
        failed.fulfill(status=400, json=dict(error="发送未成功"))
        restore = page.get_by_role("button", name="取回原稿")
        restore.click()
        expect(page.locator("#toast")).to_contain_text("请先处理当前草稿")
        expect(composer).to_have_value("第二件事")
        expect(files).to_have_text(["second.txt"])
        with page.expect_response("**/api/send"):
            page.locator(".send").click()
        actual, = self.sent
        self.assertEqual(actual["text"], "第二件事")
        self.assertEqual(actual["files"], ["/tmp/second.txt"])
        restore.click()
        expect(composer).to_have_value("第一件事")
        expect(files).to_have_text(["first.txt"])
        expect(restore).to_have_count(0)
        self.assertEqual(len(self.sent), 1)

    def test_failed_send_does_not_steal_an_upload_in_progress(self):
        page = self.page
        failed = self.begin_document_send()
        held = []
        page.route("**/api/uploads", lambda r: held.append(r), times=1)
        with page.expect_request("**/api/uploads"):
            page.locator("#comp-file-input").set_input_files(dict(
                name="next.txt", mimeType="text/plain", buffer=b"next"))
        failed.fulfill(status=400, json=dict(error="发送未成功"))
        page.get_by_role("button", name="取回原稿").click()
        expect(page.locator("#toast")).to_contain_text("请先处理当前草稿")
        held[0].fulfill(json=dict(ok=True, name="next.txt", path="/tmp/next.txt", isImage=False))
        expect(page.locator("#comp-att-strip .comp-att-name")).to_have_text(["next.txt"])
        expect(page.locator("#composer-box textarea")).to_have_value("")
        self.assertEqual(self.sent, [])

    def test_failed_send_restores_empty_draft_only_in_original_task(self):
        page = self.page
        task = dict(id="task-0001", text="检查附件", runtime="pi", source_type="manual",
                    state="completed", round=0, tier="fast", model="demo/one", request_ids=["r1"])
        page.route("**/api/tasks.json", lambda r: r.fulfill(json=dict(tasks=[task])))
        page.locator("#task-list .task").click()
        failed = self.begin_document_send()
        self.assertEqual(failed.request.post_data_json["task_id"], task["id"])
        page.click("#ws-new")
        composer = page.locator("#composer-box textarea")
        composer.fill("新话题")
        failed.fulfill(status=400, json=dict(error="发送未成功"))
        expect(page.locator("#toast")).to_contain_text("发送失败")
        expect(composer).to_have_value("新话题")
        expect(page.locator("#comp-att-strip")).to_be_hidden()
        page.locator("#task-list .task").click()
        expect(composer).to_have_value("第一件事")
        expect(page.locator("#comp-att-strip .comp-att-name")).to_have_text(["first.txt"])
        expect(page.get_by_role("button", name="取回原稿")).to_have_count(0)

    def test_manual_recovery_requires_the_original_destination(self):
        page = self.page
        task = dict(id="task-0001", text="检查附件", runtime="pi", source_type="manual",
                    state="completed", round=0, tier="fast", model="demo/one", request_ids=["r1"])
        page.route("**/api/tasks.json", lambda r: r.fulfill(json=dict(tasks=[task])))
        page.locator("#task-list .task").click()
        failed = self.begin_document_send()
        composer = page.locator("#composer-box textarea")
        composer.fill("同一任务的新草稿")
        page.click("#ws-new")
        failed.fulfill(status=400, json=dict(error="发送未成功"))
        restore = page.get_by_role("button", name="取回原稿")
        restore.click()
        expect(page.locator("#toast")).to_contain_text("请先回到原对话")
        expect(composer).to_have_value("")
        expect(page.locator("#comp-att-strip")).to_be_hidden()
        page.locator("#task-list .task").click()
        expect(composer).to_have_value("同一任务的新草稿")
        composer.fill("")
        restore.click()
        expect(composer).to_have_value("第一件事")
        expect(page.locator("#comp-att-strip .comp-att-name")).to_have_text(["first.txt"])
        self.assertEqual(self.sent, [])

    def test_verified_worker_redo_leaves_upload_replay_to_the_backend(self):
        task = dict(id="task-0001", text="读附件", runtime="pi", source_type="manual",
                    state="completed", round=0, tier="fast", model="demo/one", request_ids=["r1"])
        self.page.route("**/api/tasks.json", lambda r: r.fulfill(json=dict(tasks=[task])))
        self.events.extend([
            dict(seq=1, kind="user", request_id="r1", text=task["text"], files=["/tmp/demo.txt"]),
            dict(seq=2, kind="delivery", text=json.dumps(dict(
                task_id=task["id"], ok=True, round=0, text="已读取", request_ids=["r1"],
                execution=dict(runtime="pi"), verification=dict(verdict="verified")))),
        ])
        with self.page.expect_response("**/api/send"):
            self.retry.click()
        redo, = self.sent
        self.assertEqual(redo["task_id"], task["id"])
        self.assertEqual(redo["explicit_control"], "redo")
        self.assertEqual(redo["expected_round"], 0)
        self.assertNotIn("files", redo)
        self.assertNotIn("images", redo)
