"""Workflow image messages, authenticated replay, lightbox and edit isolation."""
import unittest
from urllib.parse import parse_qs, urlsplit

from playwright.sync_api import expect

import test_inbox_focus_ui as fixture


class UserImageTests(unittest.TestCase):
    def test_edit_after_restart_preserves_document_and_image_separately(self):
        page, errors, _, _ = fixture.InboxPreviewTests.open_inbox(self, lambda q: dict(candidates=[]))
        page.add_init_script("window.__FA_PROMPT_TOKEN__ = 'test-only'")
        stored = dict(kind="user", seq=1, text="对比附件", request_id="old",
                      files=["/cache/" + "a"*32 + "-说明 文档.txt"], images=["/cache/" + "b"*32 + "-截图.png"])
        page.route("**/api/events*", lambda r: r.fulfill(json=dict(events=[stored])))
        page.route("**/api/uploads/*", lambda r: r.fulfill(content_type="image/png",
                   body=(fixture.PAGE.parent / "assets/pi.png").read_bytes()))
        page.reload()
        bubble = page.locator(".bubble-user")
        expect(bubble).to_have_text("对比附件")
        expect(bubble.locator(".comp-att-chip")).to_have_attribute("data-name", "说明 文档.txt")
        expect(bubble.locator("img")).to_have_count(1)
        bubble.hover()
        page.get_by_role("button", name="编辑", exact=True).click()
        page.locator(".user-editor textarea").fill("重新对比")
        with page.expect_request("**/api/send") as posted:
            page.locator(".user-editor button[type=submit]").click()
        new = posted.value.post_data_json
        self.assertEqual(new["text"], "重新对比")
        self.assertEqual(new["files"], stored["files"])
        self.assertEqual(new["images"], stored["images"])
        self.assertEqual(errors, [])

    def test_sent_images_survive_reload_and_edit_without_consuming_draft(self):
        page, errors, _, _ = fixture.InboxPreviewTests.open_inbox(self, lambda q: dict(candidates=[]))
        page.add_init_script("window.__FA_PROMPT_TOKEN__ = 'test-only'")
        png = (fixture.PAGE.parent / "assets/pi.png").read_bytes()
        uploads, history, sends = [], [], []

        def upload(route):
            name = route.request.post_data_json["name"]
            stored = f"{len(uploads):032x}-{name}"
            record = dict(ok=True, name=name, isImage=True, path="/cache/" + stored, url="/api/uploads/" + stored)
            uploads.append(record)
            route.fulfill(json=record)

        def events(route):
            since = int(parse_qs(urlsplit(route.request.url).query)["since"][0])
            authenticated = route.request.headers.get("x-fa-prompt-token") == "test-only"
            route.fulfill(json=dict(events=history[since:] if authenticated else []))

        def send(route):
            body = route.request.post_data_json
            sends.append(body)
            history.append(dict(kind="user", seq=len(history)+1, text=body["text"], images=body["images"],
                                request_id=body["request_id"]))
            route.fulfill(json=dict(ok=True, request_id=body["request_id"]))

        page.route("**/api/uploads", upload)
        page.route("**/api/uploads/*", lambda route: route.fulfill(content_type="image/png", body=png))
        page.route("**/api/events*", events)
        page.route("**/api/send", send)
        page.reload()

        def attach(name):
            page.locator("#comp-file-input").set_input_files(dict(name=name, mimeType="image/png", buffer=png))

        composer = page.locator("#composer-box textarea")
        composer.fill("对比一下")
        attach("一.png")
        expect(page.locator("#comp-att-strip img")).to_have_count(1)
        attach("二.png")
        expect(page.locator("#comp-att-strip img")).to_have_count(2)
        page.locator(".send").click()
        bubbles = page.locator(".msg-user .bubble-user")
        expect(bubbles.first.locator("img")).to_have_count(2)
        expect(page.locator(".msg-user[data-authoritative]")).to_have_count(1)
        expect(bubbles).to_have_text(["对比一下"])
        images = [item["path"] for item in uploads]
        self.assertEqual(sends[0]["images"], images)
        page.reload()
        expect(bubbles.first.locator("img")).to_have_count(2)
        self.assertEqual(bubbles.locator("img").evaluate_all("imgs => imgs.map(i => i.alt)"), ["一.png", "二.png"])
        bubbles.first.get_by_role("button", name="预览二.png").click()
        expect(page.locator("#ib-lightbox")).to_be_visible()
        self.assertTrue(page.locator("#ib-lb-img").evaluate("async el => { await el.decode(); return el.naturalWidth }"))
        page.locator("#ib-lb-close").click()

        composer.fill("保留这个草稿")
        attach("草稿.png")
        expect(page.locator("#comp-att-strip img")).to_have_count(1)
        bubbles.first.hover()
        page.get_by_role("button", name="编辑", exact=True).click()
        expect(page.locator(".user-editor img")).to_have_count(2)
        page.locator(".user-editor textarea").fill("对照第二张")
        page.get_by_role("button", name="重新发送", exact=True).click()
        expect(page.locator(".msg-user[data-authoritative]")).to_have_count(2)
        self.assertEqual(len(sends), 2)
        self.assertEqual(sends[1]["images"], images)
        self.assertEqual(sends[1]["text"], "对照第二张")
        self.assertNotEqual(sends[1]["request_id"], sends[0]["request_id"])
        expect(bubbles).to_have_text(["对比一下", "对照第二张"])
        expect(bubbles.last.locator("img")).to_have_count(2)
        expect(composer).to_have_value("保留这个草稿")
        expect(page.locator("#comp-att-strip img")).to_have_attribute("alt", "草稿.png")
        self.assertEqual(errors, [])
