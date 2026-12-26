"""Desktop-only robot inbox checks. All traffic is intercepted by the preview fixture."""
import unittest

from playwright.sync_api import expect

import test_inbox_focus_ui as fixture


def disabled():
    return dict(enabled=False, appId="", hasSecret=False, state="disabled", error="", lastReceivedAt=0)


class RobotInboxTests(unittest.TestCase):
    def setUp(self):
        self.sources = dict(feishu=disabled(), dingtalk=disabled())
        self.requests = []

    def open_page(self, rows=(), *, desktop=True):
        def candidates(query):
            visible = [row for row in rows if query["source"] in ("all", row["source"])]
            counts = {key: sum(row["source"] == key for row in rows) for key in self.sources}
            return dict(sources=self.sources, counts=dict(all=len(visible), pending=len(visible)),
                        sourceCounts=dict(counts, all=len(rows)),
                        priorityCounts=dict(all=len(visible), noise=sum(r["priority"] == "noise" for r in visible)),
                        filteredCount=len(visible), railPreview=list(rows),
                        candidates=[] if query.get("summary") else visible)

        page, self.errors, self.posts, self.reads = fixture.InboxPreviewTests.open_inbox(
            self, candidates, desktop=desktop)
        self.addCleanup(self.assertEqual, self.errors, [])
        self.loc = page.locator
        self.click = page.click
        self.page = page
        api = "http://127.0.0.1:9876/api/triggers/"

        def triggers(route):
            req = route.request
            kind = req.url.removeprefix(api)
            self.requests.append((kind, req.headers.get("x-fa-prompt-token"), req.post_data_json))
            if kind == "sync":
                return route.fulfill(json=dict(ok=True))
            if kind == "config":
                return route.fulfill(json=self.sources)
            if kind not in self.sources or req.method != "POST":
                return route.fulfill(status=400, json={"ok": False})
            body = req.post_data_json
            if body.get("clear"):
                self.sources[kind] = disabled()
            else:
                self.sources[kind].update(appId=body["appId"], enabled=body["enabled"], hasSecret=True,
                                          state="connecting" if body["enabled"] else "disabled")
            return route.fulfill(json=dict(ok=True, config=self.sources[kind]))

        page.route(api + "*", triggers)
        self.click('[data-view="inbox"]')

    def test_configure_switch_disable_and_clear(self):
        self.open_page()
        self.click('#inbox-start [data-config="feishu"]')
        expect(self.loc("#bot-status")).to_have_text("未启用")
        expect(self.loc("#bot-setup")).to_contain_text("im.message.receive_v1")
        expect(self.loc("#bot-secret")).to_have_attribute("type", "password")
        self.loc("#bot-app-id").fill("example-fs")
        self.loc("#bot-secret").fill("synthetic-temporary")
        self.click('[data-switch-cfg="dingtalk"]')
        expect(self.loc("#bot-setup")).to_contain_text("Stream")
        expect(self.loc("#bot-secret")).to_have_value("")
        expect(self.loc("#bot-app-id")).to_have_value("")
        expect(self.loc("#drawer-save")).to_be_enabled()
        self.click("#drawer-save")
        expect(self.loc("#bot-validation")).to_contain_text("应用标识")
        self.assertFalse(any(body for _, _, body in self.requests))
        self.loc("#bot-app-id").fill("example-dt")
        self.loc("#bot-secret").fill("synthetic-secret")
        self.click("#bot-fields .d-toggle-track")
        self.click("#drawer-save")
        expect(self.loc("#trigger-drawer")).to_be_hidden()
        expect(self.loc("#bot-secret")).to_have_value("")
        expect(self.loc("#inbox-start")).to_be_hidden()
        expect(self.loc("#trig-dingtalk-state")).to_have_text("连接中")
        self.assertEqual(self.requests[-1], ("dingtalk", "test-only",
                                            dict(enabled=True, appId="example-dt", appSecret="synthetic-secret")))
        self.assertNotIn("synthetic-", self.page.evaluate("JSON.stringify(localStorage)"))
        self.assertNotIn("synthetic-", self.page.content())
        self.click("#ws-config")
        self.click('#settings-view [data-config="dingtalk"]')
        expect(self.loc("#bot-app-id")).to_have_value("example-dt")
        expect(self.loc("#bot-secret")).to_have_value("")
        expect(self.loc("#bot-secret")).to_have_attribute("placeholder", "已保存，留空沿用")
        self.loc("#bot-app-id").fill("other-app")
        self.click("#drawer-save")
        expect(self.loc("#bot-validation")).to_contain_text("应用密钥")
        self.loc("#bot-app-id").fill("example-dt")
        self.click("#bot-fields .d-toggle-track")
        self.click("#drawer-save")
        expect(self.loc("#trigger-drawer")).to_be_hidden()
        self.assertEqual(self.requests[-1][2], dict(enabled=False, appId="example-dt", appSecret=""))
        self.click('#settings-view [data-config="dingtalk"]')
        self.loc("#bot-clear").check()
        expect(self.loc("#bot-app-id")).to_be_disabled()
        self.click("#drawer-save")
        expect(self.loc("#trigger-drawer")).to_be_hidden()
        self.assertEqual(self.requests[-1][2], {"clear": True})
        self.assertTrue(all(token == "test-only" for _, token, _ in self.requests))

    def test_desktop_required_and_no_automatic_connection(self):
        self.open_page(desktop=False)
        self.click('#inbox-start [data-config="feishu"]')
        expect(self.loc("#bot-status")).to_contain_text("桌面端")
        expect(self.loc("#bot-secret")).to_be_disabled()
        expect(self.loc("#drawer-save")).to_be_disabled()
        self.assertEqual(self.requests, [])
        self.assertFalse(any(path.startswith("/api/triggers/") for path, _ in self.posts))

    def test_slow_config_read_does_not_overwrite_another_robot(self):
        self.open_page()
        held = []
        self.page.route("**/api/triggers/config", lambda route: held.append(route), times=1)
        with self.page.expect_request("**/api/triggers/config"):
            self.click('#inbox-start [data-config="feishu"]')
        expect(self.loc("#drawer-save")).to_be_disabled()
        self.click('[data-switch-cfg="dingtalk"]')
        self.loc("#bot-app-id").fill("my-robot")
        self.loc("#bot-secret").fill("synthetic-draft")
        with self.page.expect_response("**/api/triggers/config"):
            held[0].fulfill(json=dict(feishu=dict(disabled(), appId="late-id")))
        expect(self.loc("#bot-app-id")).to_have_value("my-robot")
        expect(self.loc("#bot-secret")).to_have_value("synthetic-draft")
        self.click("#drawer-close")
        expect(self.loc("#bot-secret")).to_have_value("")

    def test_sync_and_noise_cleanup_use_desktop_header(self):
        row = dict(id="dt-noise", source="dingtalk", direct=True, sender="dt-one", text="收到",
                   status="pending", priority="noise")
        self.open_page([row])
        with self.page.expect_request("**/api/triggers/sync") as sync:
            self.click("#inbox-sync-btn")
        self.assertEqual(sync.value.headers["x-fa-prompt-token"], "test-only")
        self.click('[data-isource="dingtalk"]')
        self.click('[data-iprio="noise"]')
        with self.page.expect_request("**/api/inbox/batch-ignore-noise") as batch:
            self.click("#ib-batch-ignore-noise")
        self.assertEqual(batch.value.headers["x-fa-prompt-token"], "test-only")
        self.assertEqual(batch.value.post_data_json["source"], "dingtalk")
        self.assertEqual(batch.value.post_data_json["candidateIds"], ["dt-noise"])

    def test_status_refresh_keeps_draft_and_failure_is_not_connected(self):
        self.sources["feishu"].update(enabled=True, appId="fs", hasSecret=True, state="connecting")
        self.open_page()
        self.click("#ws-config")
        self.click('#settings-view [data-config="feishu"]')
        expect(self.loc("#bot-status")).to_have_text("连接中")
        self.loc("#bot-secret").fill("synthetic-rotation")
        self.sources["feishu"].update(state="error", error="订阅权限不足")
        self.page.evaluate("window.__loadUnifiedInbox()")
        expect(self.loc("#bot-status")).to_have_text("连接失败")
        expect(self.loc("#bot-error")).to_have_text("订阅权限不足")
        expect(self.loc("#bot-secret")).to_have_value("synthetic-rotation")
        self.sources["feishu"].update(state="connected", error="", lastReceivedAt=1780000000)
        self.page.evaluate("window.__loadUnifiedInbox()")
        expect(self.loc("#bot-status")).to_have_text("已连接")
        expect(self.loc("#bot-received")).to_contain_text("最近收信")
        self.page.route("**/api/triggers/feishu", lambda r: r.fulfill(
            status=400, json=dict(ok=False, error="密钥错误 synthetic-rotation")), times=1)
        self.click("#drawer-save")
        expect(self.loc("#bot-validation")).to_contain_text("未能保存")
        expect(self.loc("#bot-secret")).to_have_value("")
        expect(self.loc("#trigger-drawer")).not_to_contain_text("synthetic-rotation")
        self.loc("#bot-secret").fill("synthetic-retry")
        self.click("#drawer-save")
        expect(self.loc("#trigger-drawer")).to_be_hidden()
        self.assertEqual(self.requests[-1], ("feishu", "test-only",
                                            dict(enabled=True, appId="fs", appSecret="synthetic-retry")))

    def test_filters_sender_names_notes_ignore_and_manual_dispatch(self):
        direct = dict(id="fs-sample", source="feishu", sourceLabel="飞书", direct=True, sender="fs-one",
                      senderName="小林", text="核对报名表", status="pending", priority="normal")
        group = dict(direct, id="dt-sample", source="dingtalk", sourceLabel="钉钉", direct=False,
                     sender="dt-two", senderName="小杨", groupName="项目组", text="请检查版本", contextAvailable=True)
        self.open_page([direct, group])
        for key, label in (("feishu", "飞书"), ("dingtalk", "钉钉")):
            expect(self.loc("#ib-src-cnt-" + key)).to_have_text("1")
            expect(self.loc(f'.ib-index-row [aria-label="{label}"] use')).to_have_attribute("href", "#icon-" + key)
        self.click('[data-isource="dingtalk"]')
        card = self.loc(".ib-card:visible")
        expect(card).to_have_attribute("data-cand-id", "dt-sample")
        expect(card.locator(".ib-title-text")).to_have_text("项目组")
        expect(card.locator(".ib-meta-line")).to_have_text("小杨")
        expect(card.locator(".ib-context")).to_have_count(0)
        self.click("#inbox-sync-btn")
        expect(self.loc("#toast")).to_have_text("收件箱已刷新")
        self.assertFalse(any(body for _, _, body in self.requests))
        self.assertFalse(any(path.startswith("/api/inbox/") for path, _ in self.posts))
        card.locator(".ib-note-trigger").click()
        card.locator(".ib-note-box input").fill("只读")
        with self.page.expect_request("**/api/inbox/candidates/dt-sample/note") as note:
            card.get_by_role("button", name="保存", exact=True).click()
        with self.page.expect_request("**/api/inbox/candidates/dt-sample/ignore") as ignore:
            card.get_by_role("button", name="忽略", exact=True).click()
        self.click('[data-isource="feishu"]')
        expect(card).to_have_attribute("data-cand-id", "fs-sample")
        expect(card.locator(".ib-title-text")).to_have_text("小林")
        expect(card.locator(".ib-meta-line")).to_have_text("私聊")
        self.assertEqual(self.reads[-1]["source"], "feishu")
        with self.page.expect_request("**/api/inbox/candidates/fs-sample/execute") as execute:
            card.get_by_role("button", name="执行", exact=True).click()
        for req in (note.value, ignore.value, execute.value):
            self.assertEqual(req.headers["x-fa-prompt-token"], "test-only")
        rail = self.loc("#rail-inbox-list .ri-row").first
        expect(rail).to_contain_text("飞书私聊")
        expect(rail).to_contain_text("小林")
        rail.click()
        expect(card).to_have_attribute("data-cand-id", "fs-sample")
        self.assertTrue(any(q.get("anchor") == "fs-sample" for q in self.reads))
