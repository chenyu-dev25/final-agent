"""Desktop routing previews use synthetic messages and intercepted HTTP only."""
from pathlib import Path
import unittest
from urllib.parse import urlsplit

from playwright.sync_api import expect, sync_playwright


class RoutingPreviewUI(unittest.TestCase):
    def setUp(self):
        pw = self.enterContext(sync_playwright())
        browser = pw.chromium.launch()
        self.addCleanup(browser.close)
        self.page = browser.new_page(viewport={"width": 980, "height": 720})
        self.page.set_default_timeout(4000)
        self.page.add_init_script("window.__FA_API__='http://127.0.0.1:9876';window.__FA_PROMPT_TOKEN__='fixture';")
        self.errors, self.posts = [], []
        self.page.on("pageerror", lambda e: self.errors.append(str(e)))
        self.page.route("**/*", self.handle)
        self.page.goto((Path(__file__).resolve().parents[1] / "prototype/openwork-preview/index.html").as_uri())
        self.page.click("#open-settings")
        self.page.click(".snav[data-page=routing]")
        self.field = self.page.get_by_label("测试消息", exact=True)
        self.run_button = self.page.locator("#routing-run")
        self.result = self.page.locator("#routing-result")
        self.status = self.page.locator("#routing-status")

    def handle(self, route):
        req = route.request
        if req.url.startswith("file:"):
            return route.continue_()
        if not req.url.startswith("http://127.0.0.1:9876/"):
            return route.abort()
        code, payload = 200, dict(ok=True, events=[], tasks=[], workspaces=[], candidates=[])
        if req.method == "POST":
            self.posts.append((urlsplit(req.url).path, req.headers.get("x-fa-prompt-token"), req.post_data_json))
            code, payload = self.response
        route.fulfill(status=code, json=payload, headers={"Access-Control-Allow-Headers": "*",
                                                         "Access-Control-Allow-Origin": "*"})

    def test_from_empty_input_to_candidate_evidence_without_dispatch(self):
        expect(self.field).to_have_value("")
        self.field.fill("   ")
        expect(self.run_button).to_be_disabled()
        query = "帮我排查首页推荐位偶尔不展示的问题"
        self.field.fill("  " + query + " ")
        self.assertEqual(self.posts, [])
        snippet = "<img src=x onerror=alert(1)>" + "fixture" * 60
        self.response = 200, dict(
            ok=True, elapsed_ms=143, task=dict(decision="TASK", reason="需要排查"),
            sessions=dict(engine="Memex", candidates=[
                dict(agent=a, title=a + " · 推荐位", session_id="shared", snippet=snippet, updated_at=1700000000)
                for a in ("pi", "codex")]),
            model=dict(model="example/Model", tier="standard", source="OpenSquilla"),
            recommendation=dict(action="RESUME", reason="同一个问题", agent="codex", session_id="shared"))
        self.run_button.click()
        expect(self.status).to_contain_text("143 ms")
        for text in ("建议继续原会话", "需要排查", "Memex", "example/Model", "OpenSquilla"):
            expect(self.result).to_contain_text(text)
        expect(self.result.locator("details")).to_have_count(2)
        expect(self.result.locator("summary strong")).to_have_count(1)
        chosen = self.result.locator("details").last
        expect(chosen).to_contain_text("建议续聊")
        chosen.locator("summary").click()
        expect(chosen).to_contain_text(snippet)
        expect(self.result.locator("img")).to_have_count(0)
        self.assertTrue(self.page.locator(".routing-page").evaluate("e=>e.scrollWidth<=e.clientWidth+1"))
        self.assertEqual(len(self.posts), 1)
        path, token, body = self.posts[0]
        self.assertEqual((path, token, body["text"]), ("/api/routing/preview", "fixture", query))
        self.assertLessEqual(body.keys(), {"text", "tierPreference", "tierModels"})
        self.field.fill("另一个问题")
        expect(self.result).to_be_empty()
        self.page.click("#back-home")
        self.page.click("#open-settings")
        self.page.click(".snav[data-page=routing]")
        expect(self.field).to_have_value("")
        self.assertFalse(self.errors)

    def test_no_token_failure_retry_and_fallbacks(self):
        self.page.evaluate("window.__FA_PROMPT_TOKEN__ = ''")
        self.field.fill("这个也帮我弄一下")
        self.run_button.click()
        expect(self.status).to_contain_text("桌面端")
        self.assertFalse(self.posts)
        self.page.evaluate("window.__FA_PROMPT_TOKEN__ = 'fixture'")
        self.response = 503, dict(ok=False, error="请先配置模型")
        self.run_button.click()
        expect(self.status).to_contain_text("请先配置模型")
        expect(self.field).to_be_enabled()
        for decision, action, label in [("UNCLEAR", "ASK", "建议先询问"), ("IGNORE", "IGNORE", "无需派发"),
                                        ("TASK", "NEW", "建议新开会话")]:
            ignore = decision == "IGNORE"
            self.response = 200, dict(
                ok=True, elapsed_ms=31, task=dict(decision=decision, reason="示例"),
                sessions=dict(engine="skipped" if ignore else "unavailable", candidates=[]),
                model=dict(model="example/Model", tier="fast", source="skipped" if ignore else "heuristic"),
                recommendation=dict(action=action, reason="示例"))
            self.run_button.click()
            expect(self.result).to_contain_text(label)
            if ignore:
                expect(self.result.locator("dt")).to_have_text(["任务判断"])
                expect(self.result).not_to_contain_text("example/Model")
            else:
                expect(self.result).to_contain_text("本机会话检索暂不可用")
                expect(self.result).to_contain_text("规则估算")
        self.assertEqual([p[0] for p in self.posts], ["/api/routing/preview"] * 4)
        self.assertFalse(self.errors)
