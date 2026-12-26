"""Offline desktop settings. All responses, failures and changes live in this test."""
from pathlib import Path
import unittest
from urllib.parse import urlsplit

from playwright.sync_api import expect, sync_playwright


class SettingsFeedbackTests(unittest.TestCase):
    def test_settings_retain_edits_and_report_failed_writes(self):
        pw = self.enterContext(sync_playwright())
        browser = pw.chromium.launch()
        self.addCleanup(browser.close)
        page = browser.new_page(viewport={"width": 1200, "height": 760})
        page.set_default_timeout(4000)
        page.add_init_script("window.__FA_API__='http://127.0.0.1:9876';window.__FA_PROMPT_TOKEN__='sample';")
        errors, synced = [], []
        page.on("pageerror", lambda e: errors.append(e.stack or str(e)))
        long = "example/" + "document" * 18
        memory = dict(userMd="原文", memoryMd="记录", userPath=long)
        automation = dict(id="a", name=long, prompt=long, workspace=long, enabled=True, cron="0 9 * * *")
        github = dict(enabled=False, repos=["org/repo"], events={"reviewRequests": True, "mentions": True})
        fail = True

        def handle(route):
            req = route.request
            if req.url.startswith("file:"):
                return route.continue_()
            if not req.url.startswith("http://127.0.0.1:9876/"):
                return route.abort()
            path = urlsplit(req.url).path
            code = 200
            data = {
                "/api/local_inbox/config": dict(enabled=False, groups=[], knownGroups=[]),
                "/api/memory": memory,
                "/api/prompts": dict(values=dict(communication="原提示", skills={long: "内容"}), revision=1, main="正文"),
                "/api/diagnostics": dict(router=long, tools=True, promptRevision=2),
                "/api/automations": dict(automations=[automation]),
                "/api/triggers/config": dict(github=github, enterprise_git=dict(enabled=False)),
                "/api/inbox/candidates": dict(candidates=[], counts=dict(all=0), priorityCounts=dict(all=0)),
            }.get(path, dict(events=[], tasks=[], ok=True))
            if req.method == "POST":
                if fail and (path in ("/api/memory", "/api/prompts", "/api/triggers/github")
                             or path.startswith("/api/automations")):
                    code, data = 503, dict(ok=False, error="保存失败")
                elif path == "/api/memory":
                    memory.update(req.post_data_json)
                    data = dict(ok=True, **memory)
                elif path == "/api/triggers/github":
                    github["enabled"] = req.post_data_json["enabled"]
                elif path == "/api/triggers/sync":
                    synced.append(req.post_data_json["source"])
            route.fulfill(status=code, json=data, headers={"Access-Control-Allow-Headers": "*",
                                                        "Access-Control-Allow-Origin": "*"})

        page.route("**/*", handle)
        page.goto((Path(__file__).resolve().parents[1] / "prototype/openwork-preview/index.html").as_uri())
        page.click("#open-settings")
        loc = page.locator

        def select(name):
            page.click(".snav[data-page=" + name + "]")
            expect(loc(".settings-page[data-page=" + name + "]")).to_be_visible()

        def check_width():
            self.assertTrue(loc(".settings-page:visible").evaluate("e=>e.scrollWidth <= e.clientWidth+1"))

        select("runtime")
        check_width()
        select("appearance")
        page.click('[data-set-rail-theme="dark"]')
        expect(loc("#window")).to_have_attribute("data-rail-theme", "dark")
        check_width()
        select("memory")
        expect(loc("#mem-user-editor")).to_have_value("原文")
        check_width()
        page.fill("#mem-user-editor", "保留这条")
        page.click("#mem-user-save")
        expect(loc("#toast")).to_contain_text("草稿已保留")
        select("about")
        expect(loc("#about-connection")).to_contain_text("模板版本 2")
        check_width()
        select("memory")
        expect(loc("#mem-user-editor")).to_have_value("保留这条")
        select("prompts")
        expect(loc("#prompt-text")).to_have_value("原提示")
        check_width()
        page.fill("#prompt-text", "未生效草稿")
        page.click("#prompt-save")
        expect(loc("#prompt-state")).to_contain_text("保存失败")
        expect(loc("#prompt-text")).to_have_value("未生效草稿")
        select("automations")
        toggle = loc(".auto-acts input")
        expect(toggle).to_be_checked()
        check_width()
        loc(".auto-acts .d-toggle").click()
        expect(loc("#toast")).to_contain_text("开关状态")
        expect(toggle).to_be_checked()
        page.click('[aria-label="删除定时任务"]')
        expect(loc("#toast")).to_contain_text("未能确认删除")
        page.fill("#auto-name", "演示任务")
        page.fill("#auto-prompt", "示例内容")
        page.click("#auto-save-btn")
        expect(loc("#toast")).to_have_text("保存失败")
        expect(loc("#auto-prompt")).to_have_value("示例内容")
        select("triggers")
        check_width()
        page.click('.trigger-actions [data-config="github"]')
        expect(loc("#drawer-save")).to_be_enabled()
        loc('label:has(#gh-cfg-enabled)').click()
        expect(loc("#gh-cfg-enabled")).to_be_checked()
        page.click("#drawer-save")
        expect(loc("#drawer-save")).to_be_enabled()
        expect(loc("#trigger-drawer")).to_be_visible()
        self.assertFalse(synced)
        fail = False
        page.click("#drawer-save")
        expect(loc("#trigger-drawer")).not_to_be_visible()
        self.assertEqual(synced, ["github"])
        select("memory")
        page.click("#mem-user-save")
        expect(loc("#toast")).to_have_text("已保存 USER.md")
        self.assertEqual(memory["userMd"], "保留这条")
        self.assertFalse(errors, errors)
