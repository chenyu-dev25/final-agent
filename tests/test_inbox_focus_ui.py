"""Exercise the packaged desktop page with synthetic, intercepted responses only."""
from pathlib import Path
import re
import unittest
from urllib.parse import parse_qs, urlsplit

from playwright.sync_api import expect, sync_playwright


PAGE = Path(__file__).resolve().parents[1] / "prototype/openwork-preview/index.html"


class InboxPreviewTests(unittest.TestCase):
    def open_inbox(self, candidates, *, clock=False, context=None, desktop=False):
        pw = self.enterContext(sync_playwright())
        browser = pw.chromium.launch()
        self.addCleanup(browser.close)
        page = browser.new_page(viewport={"width": 1200, "height": 800})
        page.set_default_timeout(5000)
        if clock:
            page.clock.install()
        errors, posts, reads = [], [], []
        page.on("pageerror", lambda e: errors.append(e.stack or str(e)))
        page.add_init_script("window.__FA_API__ = 'http://127.0.0.1:9876';")
        if desktop:
            page.add_init_script("window.__FA_PROMPT_TOKEN__ = 'test-only';")

        def endpoint(route):
            req = route.request
            url = urlsplit(req.url)
            if url.hostname != "127.0.0.1" or url.port != 9876:
                return route.abort()
            if req.method == "POST":
                posts.append((url.path, req.post_data_json))
            data = {"events": [], "tasks": [], "ok": True}
            if url.path == "/api/inbox/candidates":
                if desktop and req.headers.get("x-fa-prompt-token") != "test-only":
                    return route.fulfill(status=403, json={"ok": False})
                q = dict((k, v[0]) for k, v in parse_qs(url.query).items())
                reads.append(q)
                data = candidates(q)
            elif context and url.path.endswith("/context"):
                return context(route)
            return route.fulfill(json=data)

        page.route("http://**/*", endpoint)
        page.route("https://**/*", lambda route: route.abort())
        page.goto(PAGE.as_uri())
        return page, errors, posts, reads

    def test_focus_reading_and_manual_dispatch(self):
        rows = [{"id": i, "sender": "示例同事", "status": "pending", "direct": True,
                 "priority": "high" if i < 4 else "normal", "text": "消息 " + str(i),
                 "priorityReason": "有时限的请求", "recommendation": "先确认能否按时完成"}
                for i in range(1, 33)]
        rows.append({"id": 33, "sender": "示例", "status": "pending", "text": "收到，谢谢", "priority": "noise"})

        def candidates(q):
            subset = [c for c in rows if q["priority"] in ("all", c["priority"])
                      or (q["priority"] == "active" and c["priority"] != "noise")]
            start = int(q["offset"])
            return dict(sources={"local_inbox": {"enabled": True, "dshConnected": True}},
                        counts={"all": 33, "pending": 33}, sourceCounts={"all": 33, "local_inbox": 33},
                        priorityCounts={"all": 33, "high": 3, "normal": 29, "noise": 1},
                        offset=start, filteredCount=len(subset), focusCount=3,
                        focusPreview=[dict(id=c["id"], snippet=c["text"]) for c in rows[:2]],
                        candidates=[] if q.get("summary") else subset[start:start+int(q["limit"])])

        page, errors, posts, reads = self.open_inbox(candidates)
        rail = page.locator("#rail-inbox-list .ri-row")
        expect(rail).to_have_count(2)
        expect(page.locator("#rail-inbox-list")).to_have_css("mask-image", "none")
        for selector in ("#rail-inbox .rail-inbox-head", ".view-tab[data-view=inbox]"):
            expect(page.locator(selector + " svg use")).to_have_attribute("href", "#i-inbox")
        self.assertEqual(reads[0]["summary"], "1")
        expect(page.locator("#seg-inbox-cnt")).not_to_be_visible()
        rail.last.click()
        expect(page.locator(".ib-card:focus")).to_have_attribute("data-cand-id", "2")
        source = page.locator(".ib-card:focus").get_by_role("img", name=re.compile("本地收件箱"))
        expect(source.locator("img")).to_have_attribute("src", "assets/workspace-mark.png")
        self.assertGreater(source.locator("img").evaluate("async el => { await el.decode(); return el.naturalWidth }"), 0)
        expect(source).to_have_attribute("title", re.compile("先确认能否按时完成"))
        expect(page.locator(".ib-advice").first).to_contain_text("先确认能否按时完成")
        expect(page.locator("#rail-inbox")).not_to_be_visible()
        page.locator('[data-iprio="all"]').click()
        expect(page.locator("#ib-page-count")).to_contain_text("1–30 / 32")
        page.locator("#toggle-panel").click()
        expect(page.locator(".main")).to_have_css("width", re.compile(r"^(?:[1-3]\d{2}|4[0-7]\d)(?:\.\d+)?px$"))
        for selector in (".inbox-toolbar", ".ib-prio-bar", "#inbox-full-list", ".ib-acts", "#inbox-pages"):
            self.assertTrue(page.locator(selector).first.evaluate("e=>e.scrollWidth <= e.clientWidth+1"), selector)
        page.locator("#ib-next").click()
        expect(page.locator("#ib-page-count")).to_contain_text("31–32 / 32")
        expect(page.locator("#inbox-full-list")).not_to_contain_text("收到，谢谢")
        page.locator('[data-iprio="noise"]').click()
        expect(page.locator("#inbox-full-list")).to_contain_text("收到，谢谢")
        expect(page.locator("#ib-batch-ignore-noise")).to_be_visible()
        page.locator('[data-iprio="high"]').click()
        expect(page.locator("#ib-batch-ignore-noise")).not_to_be_visible()
        card = page.locator('.ib-card[data-cand-id="1"]')
        card.get_by_role("button", name="补充说明").click()
        card.get_by_role("textbox").fill("只整理依据")
        page.evaluate("window.__loadUnifiedInbox()")
        expect(card.get_by_role("textbox")).to_have_value("只整理依据")
        self.assertFalse([item for item in posts if item[0].startswith("/api/inbox/")], posts)
        page.evaluate("window.__FA_PROMPT_TOKEN__ = 'test-only'")
        with page.expect_request("**/inbox/candidates/1/execute") as req:
            card.get_by_role("button", name="执行", exact=True).click()
        self.assertEqual(req.value.post_data_json["note"], "只整理依据")
        self.assertEqual(req.value.headers["x-fa-prompt-token"], "test-only")
        self.assertEqual(errors, [])

    def test_send_and_regenerate_use_desktop_header(self):
        page, errors, _, _ = self.open_inbox(lambda q: dict(candidates=[]))
        page.evaluate("window.__FA_PROMPT_TOKEN__ = 'test-only'")
        page.locator(".composer-box textarea").fill("请看群消息")
        with page.expect_request("**/api/send") as sent:
            page.locator(".send").click()
        events = [dict(seq=1, kind="router", text="已查看", request_id=sent.value.post_data_json["request_id"])]
        page.route("**/api/events*", lambda route: route.fulfill(json=dict(events=events)))
        with page.expect_request("**/api/send") as retry:
            page.locator('.router-actions [aria-label="重新生成"]').click()
        for req in (sent.value, retry.value):
            self.assertEqual(req.headers["x-fa-prompt-token"], "test-only")
            self.assertEqual(req.post_data_json["text"], "请看群消息")
            self.assertNotIn("test-only", req.post_data)
        self.assertEqual(errors, [])

    def test_image_only_draft_uploads_retries_and_clears(self):
        page, errors, _, _ = self.open_inbox(lambda q: dict(candidates=[]))
        page.evaluate("window.__FA_PROMPT_TOKEN__ = 'test-only'")
        image = dict(ok=True, name="样例.png", isImage=True,
                     path="/tmp/测试 目录/样例.png", url="/api/uploads/photo.png")
        page.route("**/api/uploads", lambda route: route.fulfill(json=image))
        page.route("**/api/send", lambda route: route.fulfill(status=503, json={"error": "请重试"}), times=1)
        send = page.locator(".send")
        thumb = page.locator("#comp-att-strip .comp-att-thumb")
        expect(send).to_be_disabled()
        page.locator("#comp-file-input").set_input_files(
            dict(name=image["name"], mimeType="image/png", buffer=(PAGE.parent/"assets/pi.png").read_bytes()))
        expect(thumb).to_be_visible()
        expect(send).to_be_enabled()
        for _ in range(2):
            with page.expect_request("**/api/send") as req:
                send.click()
            body = req.value.post_data_json
            self.assertEqual(body["images"], [image["path"]])
            self.assertEqual(body["text"], "请查看这张图片。")
            self.assertEqual(req.value.headers["x-fa-prompt-token"], "test-only")
        expect(thumb).to_have_count(0)
        expect(send).to_be_disabled()
        page.locator(".composer-box textarea").fill("下一条消息")
        with page.expect_request("**/api/send") as plain:
            send.click()
        self.assertNotIn("images", plain.value.post_data_json)
        self.assertEqual(errors, [])

    def test_multiple_images_keep_selection_order_when_uploads_finish_in_reverse(self):
        page, errors, _, _ = self.open_inbox(lambda q: dict(candidates=[]))
        page.evaluate("window.__FA_PROMPT_TOKEN__ = 'test-only'")
        first, second = "第一张.png", "第二张.png"
        held = {}

        def release(name):
            held.pop(name).fulfill(json=dict(ok=True, name=name, isImage=True,
                                             path="/tmp/" + name, url="/api/uploads/" + name))

        def upload(route):
            held[route.request.post_data_json["name"]] = route
            if len(held) == 2:
                release(second)

        page.route("**/api/uploads", upload)
        png = (PAGE.parent / "assets/pi.png").read_bytes()
        page.locator("#comp-file-input").set_input_files(
            [dict(name=name, mimeType="image/png", buffer=png) for name in (first, second)])
        thumbs = page.locator("#comp-att-strip .comp-att-thumb img")
        expect(thumbs).to_have_attribute("alt", second)
        expect(page.locator(".send")).to_be_disabled()
        release(first)
        expect(thumbs).to_have_count(2)
        self.assertEqual(thumbs.evaluate_all("imgs => imgs.map(i => i.alt)"), [first, second])
        with page.expect_request("**/api/send") as sent:
            page.locator(".send").click()
        body = sent.value.post_data_json
        self.assertEqual(body["images"], ["/tmp/" + first, "/tmp/" + second])
        self.assertEqual(body["text"], "请查看这些图片。")
        self.assertEqual(errors, [])

    def test_file_only_draft_sends_without_typing(self):
        page, errors, _, _ = self.open_inbox(lambda q: dict(candidates=[]))
        file = dict(ok=True, name="说明.txt", isImage=False, path="/tmp/测试 目录/说明.txt")
        page.route("**/api/uploads", lambda route: route.fulfill(json=file))
        page.locator("#comp-file-input").set_input_files(
            dict(name=file["name"], mimeType="text/plain", buffer=b"sample"))
        expect(page.locator("#comp-att-strip .comp-att-name")).to_have_text(file["name"])
        expect(page.locator(".send")).to_be_enabled()
        with page.expect_request("**/api/send") as sent:
            page.locator(".composer-box textarea").press("Enter")
        body = sent.value.post_data_json
        self.assertEqual(body["text"], "请查看这个附件。")
        self.assertEqual(body["files"], [file["path"]])
        self.assertNotIn("images", body)
        expect(page.locator("#comp-att-strip")).to_be_hidden()
        expect(page.locator(".send")).to_be_disabled()
        self.assertEqual(errors, [])

    def open_group_inbox(self, rows, responses):
        calls = []

        def context(route):
            req = route.request
            calls.append((req.method, urlsplit(req.url).path, req.headers.get("x-fa-prompt-token")))
            status, data = responses.pop(0)
            return route.fulfill(status=status, json=data)

        def candidates(q):
            return dict(sources={"local_inbox": {"enabled": True, "dshConnected": True}},
                        counts={"pending": len(rows)}, railPreview=rows[:1],
                        candidates=[] if q.get("summary") else rows)

        page, errors, posts, reads = self.open_inbox(candidates, clock=True, context=context)
        page.evaluate("window.__FA_PROMPT_TOKEN__ = 'test-only'")
        page.locator("#rail-inbox-list .ri-row").click()
        expect(page.locator(".ib-card:focus")).to_have_attribute("data-cand-id", "1")
        self.assertEqual(calls, [])
        return page, errors, posts, reads, calls

    def test_desktop_sender_names_in_rail_and_cards_are_local_inbox_only(self):
        direct = dict(id=1, source="local_inbox", status="pending", direct=True,
                      sender="fixture.one", senderName="示例甲", text="私聊消息")
        group = dict(direct, id=2, direct=False, groupName="样例组", text="群消息")
        missing = dict(direct, id=3, sender="fixture.unknown", senderName="  ")
        git = dict(group, id=4, source="github", title="审查", sender="fixture.git")
        rows = [direct, group, missing, git]
        preview = [direct, dict(group, sender="fixture.two", senderName="示例乙"), missing, git]

        def candidates(q):
            return dict(sources={"local_inbox": {"enabled": True, "dshConnected": True}},
                        counts={"pending": len(rows)}, railPreview=preview,
                        candidates=[] if q.get("summary") else rows)

        page, errors, posts, _ = self.open_inbox(candidates, desktop=True)
        rail = page.locator("#rail-inbox-list .ri-row")
        senders = rail.locator(".ri-sender")
        expect(senders).to_have_text(["示例甲", "示例乙", "fixture.unknown", "fixture.git"])
        expect(senders.first).to_have_attribute("title", "fixture.one")
        expect(senders.nth(1)).to_have_attribute("title", "fixture.two")
        expect(rail.nth(1).locator(".ri-group")).to_have_text("样例组")
        rail.first.click()
        cards = page.locator("#inbox-full-list .ib-card")
        expect(cards.locator(".ib-title-text")).to_have_text(["示例甲", "样例组", "fixture.unknown", "审查"])
        expect(cards.first.locator(".ib-title-text")).to_have_attribute("title", "fixture.one")
        expect(cards.locator(".ib-meta-line")).to_have_text(["私聊", "示例甲", "私聊", "样例组 · fixture.git"])
        expect(cards.nth(1).locator(".ib-meta-line")).to_have_attribute("title", "fixture.one")
        self.assertEqual((errors, posts), ([], []))

    def test_group_sender_names_preserve_identity_when_clustering_and_reading_context(self):
        messages = [
            dict(id="m1", sender="fixture.one", text="第一条", timestamp=1),
            dict(id="m2", sender="fixture.one", senderName="同名示例", text="补充", timestamp=2),
            dict(id="m3", sender="fixture.two", senderName="同名示例", text="第二位", timestamp=3),
            dict(id="m4", sender="fixture.unknown", text="第三位", timestamp=4),
        ]
        group = dict(id=1, source="local_inbox", status="pending", direct=False, groupName="样例组",
                     sender="fixture.one", senderName="同名示例", contextAvailable=True, messages=messages)
        related = dict(available=True, messages=[
            dict(id="c1", sender="fixture.other", senderName="示例丙", text="追问"),
            dict(id="c2", sender="fixture.unknown", text="后续")])
        page, errors, posts, _, _ = self.open_group_inbox([group], [(200, related)])
        senders = page.locator(".ib-card > .ib-quote .ib-quote-sender")
        expect(senders).to_have_text(["同名示例", "同名示例", "fixture.unknown"])
        expect(senders.first).to_have_attribute("title", "fixture.one")
        expect(senders.nth(1)).to_have_attribute("title", "fixture.two")
        panel = page.locator(".ib-context")
        panel.locator("summary").click()
        expect(panel.locator(".ib-quote-sender")).to_have_text(["示例丙", "fixture.unknown"])
        expect(panel.locator(".ib-quote-sender").first).to_have_attribute("title", "fixture.other")
        self.assertEqual((errors, posts), ([], []))

    def test_long_selected_conversation_preserves_first_report_and_latest_correction(self):
        candidate = dict(id=1, source="local_inbox", status="pending", direct=False, groupName="示例群",
                         sender="同事", messageId="ping", text="@我 请确认", contextAvailable=True)
        texts = ["最初报告"] + ["补充第%d项" % i + "复现条件" * 40 for i in range(12)] + ["更正后的结论"]
        messages = [dict(id=str(i), sender="同事", timeLabel="12:30", text=text) for i, text in enumerate(texts)]
        page, errors, posts, _, calls = self.open_group_inbox(
            [candidate], [(200, dict(available=True, messages=messages))])
        panel = page.locator(".ib-context")
        panel.locator("summary").press("Enter")
        expect(panel.locator("summary")).to_have_text("相关对话 · 14 条")
        self.assertEqual(panel.locator(".ib-quote-txt").all_text_contents(), texts)
        self.assertTrue(panel.evaluate("el => el.scrollWidth <= el.clientWidth + 1"))
        self.assertEqual((len(calls), errors, posts), (1, [], []))

    def test_group_context_is_read_on_demand_as_plain_text(self):
        first = dict(id=1, source="local_inbox", status="pending", direct=False, groupName="示例群",
                     sender="同事", messageId="ping", text="@我 请确认", contextAvailable=True,
                     messages=[dict(id="prior", sender="同事", text="第一条"), dict(id="ping", sender="同事", text="@我 请确认")])
        rows = [first, dict(first, id=2, direct=True), dict(first, id=3, source="github"),
                dict(first, id=4, source="enterprise_git"), dict(first, id=5, contextAvailable=False),
                dict(first, id=6, contextAvailable="true")]
        url = "https://private.invalid/" + "a" * 300
        text = f'<img src="{url}" onerror="window.injected=true">\n{url}'
        original = dict(id="a", sender="<b>甲</b>", timeLabel="昨天 23:59", text=text,
                        attachments=[dict(type="image", previewUrl=url, url=url)])
        data = dict(available=True, uncertain=False, messages=[
            original, original, dict(original, id="prior"), dict(original, id="ping"),
            dict(id="b", sender="乙", timeLabel="00:02", text="[图片]")])
        page, errors, posts, reads, calls = self.open_group_inbox(rows, [(200, data), (200, dict(data, available=False))])
        attachments = []
        page.on("request", lambda req: attachments.append(req.url) if "private.invalid" in req.url else None)
        page.locator("#toggle-panel").click()
        expect(page.locator(".main")).to_have_css("width", re.compile(r"^(?:[1-3]\d{2}|4[0-7]\d)(?:\.\d+)?px$"))
        panel = page.locator(".ib-context")
        toggle = panel.locator("summary")
        expect(panel).to_have_count(1)
        expect(toggle).to_have_text("相关对话")
        toggle.press("Enter")
        expect(toggle).to_have_text("相关对话 · 2 条")
        self.assertEqual(calls, [("GET", "/api/local_inbox/candidates/1/context", "test-only")])
        expect(panel.locator(".ib-quote-sender")).to_have_text(["<b>甲</b>", "乙"])
        expect(panel.locator(".ib-quote-time")).to_have_text(["昨天 23:59", "00:02"])
        self.assertEqual(panel.locator(".ib-quote-txt").all_text_contents(), [text, "[图片]"])
        expect(panel.locator("a, img, script, b, iframe")).to_have_count(0)
        self.assertFalse(page.evaluate("window.injected"))
        for el in (panel, page.locator("#inbox-full-list")):
            self.assertTrue(el.evaluate("el => el.scrollWidth <= el.clientWidth + 1"))
        page.evaluate("document.activeElement.blur()")
        before = len(reads)
        page.clock.fast_forward(20_000)
        self.assertEqual(len(reads), before)
        expect(toggle).to_have_text("相关对话 · 2 条")
        toggle.click()
        expect(panel.locator(".ib-quote-txt")).to_have_count(0)
        toggle.click()
        expect(panel).to_contain_text("暂时无法读取相关对话")
        expect(panel).not_to_contain_text(url)
        self.assertEqual(len(calls), 2)
        self.assertFalse(attachments)
        self.assertFalse([path for path, _ in posts if path.startswith(("/api/inbox/", "/api/local_inbox/", "/api/send"))])
        self.assertEqual(errors, [])

    def test_group_context_uses_original_previews_and_file_chips(self):
        file = dict(type="file", name="统计.xlsx", sizeLabel="32 KB", url="https://files.example.com/demo.xlsx")
        rows = [dict(id=1, source="local_inbox", status="pending", direct=False, groupName="示例群",
                     sender="同事", messageId="ping", text="@我 请确认", attachments=[file], contextAvailable=True)]
        api = "http://127.0.0.1:9876"
        prefix = "/api/local_inbox/candidates/1/attachments/"
        path, missing = prefix + "9" * 35, prefix + "8" * 35
        remote = "https://images.example.com/demo.png"
        image = dict(type="image", name="图片", sizeLabel="12 KB",
                     previewUrl=path, url="https://private.invalid/original")
        unsafe = [dict(image, previewUrl=url) for url in (
            path.replace("/1/", "/2/"), path + "?redirect=1", prefix + "../outside", image["url"],
            remote.replace("https:", "http:"), remote.replace(".com/", ".com.invalid/"))]
        first = dict(id="a", sender="甲", timeLabel="10:35", text="[图片]", attachments=[image])
        data = dict(available=True, messages=[
            first, first, dict(first, id="ping"),
            dict(id="b", sender="乙", text="附图说明\n[图片]", attachments=[dict(image, previewUrl=missing)]),
            dict(id="c", sender="丙", attachments=[dict(image, previewUrl=remote, url=remote)]),
            dict(id="d", sender="丁", text="仅保留文字", attachments=unsafe),
            dict(id="e", sender="甲", attachments=[file, dict(file, name="说明.txt", url=image["url"])])])
        page, errors, posts, _, calls = self.open_group_inbox(rows, [(200, data)])
        requests = []
        page.on("request", lambda r: requests.append(r.url) if r.resource_type == "image" else None)
        page.route(api + path, lambda r: r.fulfill(path=PAGE.parent / "assets/workspace-mark.png"))
        page.route(remote, lambda r: r.fulfill(path=PAGE.parent / "assets/workspace-mark.png"))
        page.route(api + missing, lambda r: r.fulfill(status=404))
        page.locator("#toggle-panel").click()
        panel = page.locator(".ib-context")
        toggle = panel.locator("summary")
        expect(panel.locator("img")).to_have_count(0)
        toggle.press("Enter")
        expect(toggle).to_have_text("相关对话 · 5 条")
        expect(panel.locator(".ib-quote-txt")).to_have_text(["附图说明", "仅保留文字"])
        expect(panel.locator("a")).to_have_count(1)
        expect(panel.locator("a.ib-att-chip")).to_have_attribute("href", file["url"])
        expect(panel.locator("span.ib-att-chip")).to_contain_text("说明.txt")
        original = page.locator(".ib-card > .ib-quote .ib-att-chip")
        self.assertEqual(original.evaluate("el => el.outerHTML"),
                         panel.locator("a.ib-att-chip").evaluate("el => el.outerHTML"))
        cards = panel.locator(".ib-img-card")
        expect(cards).to_have_count(3)
        thumb = cards.first.get_by_role("img", name="图片")
        expect(thumb).to_have_attribute("src", api + path)
        expect(thumb).to_have_css("object-fit", "contain")
        self.assertGreater(thumb.evaluate("async el => { await el.decode(); return el.naturalWidth }"), 0)
        expect(cards.nth(1)).to_contain_text("图片暂不可预览")
        expect(cards.last.locator("img")).to_have_attribute("src", remote)
        cards.last.locator("img").evaluate("el => el.decode()")
        self.assertTrue(panel.evaluate("el => el.scrollWidth <= el.clientWidth + 1"))

        cards.first.press("Enter")
        preview = page.get_by_role("dialog", name="图片预览")
        expect(preview).to_be_visible()
        expect(preview.locator("img")).to_have_attribute("src", api + path)
        preview.locator("img").evaluate("el => el.decode()")
        expect(preview.get_by_role("link", name="原图打开")).to_have_attribute("href", api + path)
        expect(preview).to_contain_text("12 KB")
        page.keyboard.press("Escape")
        expect(preview).not_to_be_visible()
        toggle.click()
        expect(panel.locator(".ib-img-card, .ib-att-chip")).to_have_count(0)
        self.assertEqual(set(requests), {api + path, api + missing, remote})
        self.assertEqual(calls, [("GET", "/api/local_inbox/candidates/1/context", "test-only")])
        self.assertFalse([path for path, _ in posts if path.startswith(("/api/inbox/", "/api/local_inbox/", "/api/send"))])
        self.assertEqual(errors, [])

    def test_group_context_handles_denied_empty_and_late_responses(self):
        rows = [dict(id=1, source="local_inbox", status="pending", direct=False, groupName="群聊",
                     sender="同事", text="请确认", contextAvailable=True)]
        empty = dict(available=True, messages=[], uncertain=False)
        old = dict(empty, messages=[dict(id="a", sender="甲", timeLabel="08:00", text="旧内容")])
        new = dict(empty, messages=[dict(id="b", sender="乙", timeLabel="08:10", text="新内容")])
        responses = [(403, old), (500, old), (200, empty), (200, dict(empty, uncertain=True)),
                     (200, old), (200, old), (200, new)]
        page, errors, posts, reads, calls = self.open_group_inbox(rows, responses)
        panel = page.locator(".ib-context")
        toggle = panel.locator("summary")
        for status in ("暂时无法读取相关对话", "暂时无法读取相关对话", "暂无相关对话", "暂无可确认的相关对话"):
            toggle.click()
            expect(panel.locator(".ib-quote")).to_have_text(status)
            toggle.click()
            expect(panel.locator(".ib-quote")).to_be_empty()

        # Hold decoded replies even if fetch has already completed when the panel closes.
        page.evaluate("""() => {
            const request = window.fetch;
            window.fetch = async (...args) => {
                const response = await request(...args);
                if (!window.hold || !String(args[0]).includes(window.hold)) return response;
                window.hold = null;
                const data = await response.json();
                return {ok: true, json: () => new Promise(resolve => {
                    document.body.delayed = true;
                    window.release = () => { document.body.delayed = false; resolve(data); };
                })};
            };
            document.activeElement.blur();
            window.hold = '/api/inbox/candidates?';
        }""")
        page.clock.fast_forward(20_000)
        expect(page.locator("body")).to_have_js_property("delayed", True)
        toggle.click()
        expect(panel.locator(".ib-quote-txt")).to_have_text("旧内容")
        page.evaluate("window.release()")
        expect(panel.locator(".ib-quote-txt")).to_have_text("旧内容")
        toggle.click()
        page.evaluate("window.hold = '/context'")
        toggle.click()
        expect(page.locator("body")).to_have_js_property("delayed", True)
        expect(panel).to_contain_text("读取中")
        toggle.click()
        toggle.click()
        expect(panel.locator(".ib-quote-txt")).to_have_text("新内容")
        page.evaluate("window.release()")
        expect(panel.locator(".ib-quote-txt")).to_have_text("新内容")
        rows[0].update(id=2, text="另一条")
        page.evaluate("window.__loadUnifiedInbox()")
        expect(page.locator(".ib-card")).to_have_attribute("data-cand-id", "2")
        expect(panel.locator(".ib-quote")).to_be_empty()
        self.assertEqual(len(calls), 7)
        self.assertFalse([path for path, _ in posts if path.startswith(("/api/inbox/", "/api/local_inbox/", "/api/send"))])
        self.assertEqual(errors, [])

    def test_rail_fades_only_if_more_messages_are_below(self):
        preview = [dict(id=i, sender="示例同事", snippet=f"消息 {i}") for i in range(12)]

        def candidates(q):
            return dict(sources={"local_inbox": {"enabled": True, "dshConnected": True}},
                        counts={"pending": len(preview)}, railPreview=preview, candidates=[])

        page, errors, posts, _ = self.open_inbox(candidates)
        rail = page.locator("#rail-inbox-list")
        fade = re.compile("linear-gradient")
        expect(rail).to_have_css("mask-image", fade)
        rail.evaluate("el => el.scrollTop = el.scrollHeight")
        expect(rail).to_have_css("mask-image", "none")
        expect(rail.locator(".ri-row").last).to_be_in_viewport(ratio=1)
        rail.evaluate("el => el.scrollTop = 0")
        expect(rail).to_have_css("mask-image", fade)
        page.locator("#rail-inbox-all").focus()
        page.keyboard.press("Tab")
        expect(rail.locator(".ri-row").first).to_be_focused()
        expect(rail).to_have_css("mask-image", "none")
        page.keyboard.press("Shift+Tab")
        expect(rail).to_have_css("mask-image", fade)
        del preview[2:]
        page.evaluate("window.__loadUnifiedInbox()")
        expect(rail.locator(".ri-row")).to_have_count(2)
        expect(rail).to_have_css("mask-image", "none")
        self.assertFalse([path for path, _ in posts if path.startswith("/api/inbox/")])
        self.assertEqual(errors, [])

    def test_rail_opens_latest_at_top_and_aligns_later_messages_for_reading(self):
        rows = [dict(id=i, status="pending", source="local_inbox", groupName="示例群",
                     sender="小林", relativeTime=f"{i} 分钟前", text=f"请确认进度 {i}",
                     priority="normal") for i in range(1, 31)]
        rows[-1].update(priority="high", relativeTime="6 天前")

        def candidates(q):
            return dict(sources={"local_inbox": {"enabled": True, "dshConnected": True}},
                        counts={"pending": 30}, priorityCounts={"high": 1, "normal": 29},
                        railPreview=rows[:12], filteredCount=30,
                        candidates=[] if q.get("summary") else rows)

        page, errors, posts, reads = self.open_inbox(candidates, clock=True)
        rail = page.locator("#rail-inbox-list .ri-row")
        scroll = page.locator("#inbox-view .subview-scroll")
        selected = page.locator(".ib-card:focus")
        rail.nth(5).click()
        expect(selected).to_have_attribute("data-cand-id", "6")
        offset = selected.bounding_box()["y"] - scroll.bounding_box()["y"]
        self.assertTrue(0 <= offset <= 24, offset)
        page.locator('.view-tab[data-view="stream"]').click()
        rail.first.click()
        expect(selected).to_have_attribute("data-cand-id", "1")
        expect(page.locator("#inbox-full-list .ib-card").first).to_be_focused()
        expect(page.locator('#inbox-prio-tabs .is-active')).to_have_text("最新")
        expect(page.locator("#inbox-status-tabs")).to_be_in_viewport()
        self.assertEqual(scroll.evaluate("el => el.scrollTop"), 0)
        self.assertEqual(reads[-1]["priority"], "active")
        rows.insert(0, dict(rows[0], id=31, text="刚到的新消息"))
        page.clock.fast_forward(20_000)
        expect(page.locator("#inbox-full-list .ib-card").first).to_have_attribute("data-cand-id", "31")
        expect(selected).to_have_attribute("data-cand-id", "1")
        selected.get_by_role("button", name="补充说明").click()
        note = page.locator(".ib-note-box input")
        note.fill("只检查，不发送")
        before = len(reads)
        page.clock.fast_forward(20_000)
        expect(note).to_be_focused()
        expect(note).to_have_value("只检查，不发送")
        self.assertEqual(len(reads), before)
        self.assertFalse([path for path, _ in posts if path.startswith("/api/inbox/")])
        self.assertEqual(errors, [])

    def test_rail_opens_normal_message_across_pages_and_filters_by_source(self):
        rows = [dict(id=i, status="pending", source="local_inbox", direct=False, groupName="测试群",
                     sender="小林", relativeTime="2 分钟前", text=f"进度 {i}", priority="normal")
                for i in range(1, 33)]
        rows[0].update(source="github", title="修复评审", priority="high",
                       priorityReason="涉及故障修复", recommendation="先检查改动范围")
        # The rail skips repeated pings, so its fifth entry can land on page two.
        preview = [dict(id=c["id"], source=c["source"], direct=c["direct"], groupName=c["groupName"],
                        sender=c["sender"], relativeTime=c["relativeTime"], snippet=c["text"])
                   for c in rows[:4] + rows[-1:]]

        def candidates(q):
            subset = [c for c in rows if q["source"] in ("all", c["source"])]
            size, start = int(q["limit"]), int(q["offset"])
            if q.get("anchor"):
                index = next(i for i, c in enumerate(subset) if str(c["id"]) == q["anchor"])
                start = index // size * size
            high = sum(c["priority"] == "high" for c in subset)
            return dict(sources={"local_inbox": {"enabled": True, "dshConnected": True}, "github": {"enabled": True}},
                        counts={"pending": len(subset), "all": len(subset)},
                        sourceCounts={"all": 32, "local_inbox": 31, "github": 1},
                        priorityCounts={"all": len(subset), "normal": len(subset) - high, "high": high},
                        offset=start, filteredCount=len(subset), focusCount=1, railPreview=preview,
                        candidates=[] if q.get("summary") else subset[start:start+size])

        page, errors, posts, reads = self.open_inbox(candidates)
        rail = page.locator("#rail-inbox-list .ri-row:visible")
        expect(rail).to_have_count(5)
        expect(rail.first.locator(".ib-source-logo use")).to_have_attribute("href", "#icon-github")
        logo = rail.last.get_by_role("img", name=re.compile("本地收件箱")).locator("img")
        expect(logo).to_have_attribute("src", "assets/workspace-mark.png")
        self.assertGreater(logo.evaluate("async el => { await el.decode(); return el.naturalWidth }"), 0)
        expect(rail.last.locator(".ri-src > .ib-source-logo + .ri-group")).to_be_visible()
        expect(rail.last).to_contain_text("测试群")
        expect(rail.last).to_contain_text("小林")
        expect(rail.last).to_contain_text("进度 32")
        rail.last.hover()
        expect(rail.last.locator(".ri-time")).to_be_in_viewport()
        expect(rail.last.locator(".ri-time")).to_have_text(re.compile(r"2\s*(?:m|分钟)"))
        expect(rail.last.locator(".ri-time")).to_have_css("opacity", "1")
        rail.last.click()
        expect(page.locator(".ib-card:focus")).to_have_attribute("data-cand-id", "32")
        self.assertTrue(any(q.get("anchor") == "32" and q["source"] == "all" and
                            q["priority"] == "active" and q["status"] == "pending" for q in reads))
        expect(page.locator("#ib-page-count")).to_have_text("31–32 / 32")
        page.locator('.view-tab[data-view="stream"]').click()
        page.locator('.view-tab[data-view="inbox"]').click()
        expect(page.locator("#ib-page-count")).to_have_text("1–30 / 32")
        expect(page.locator("#inbox-status-tabs")).to_be_in_viewport()
        page.locator("#toggle-panel").click()
        expect(page.locator(".main")).to_have_css("width", re.compile(r"^(?:[1-3]\d{2}|4[0-7]\d)(?:\.\d+)?px$"))
        page.locator('[data-isource="github"]').click()
        expect(page.locator(".ib-card")).to_have_count(1)
        expect(page.locator(".ib-card")).to_contain_text("修复评审")
        expect(page.locator(".ib-card .ib-source-logo use")).to_have_attribute("href", "#icon-github")
        expect(page.locator(".ib-advice")).not_to_be_visible()
        self.assertEqual(reads[-1]["source"], "github")
        self.assertEqual(reads[-1]["offset"], "0")
        self.assertNotIn("anchor", reads[-1])
        page.locator('.view-tab[data-view="stream"]').click()
        page.locator('.view-tab[data-view="inbox"]').click()
        expect(page.locator('[data-isource="all"]')).to_have_attribute("aria-pressed", "true")
        expect(page.locator("#ib-page-count")).to_have_text("1–30 / 32")
        for selector in ("#inbox-source-tabs", ".inbox-toolbar", "#inbox-filters"):
            self.assertTrue(page.locator(selector).evaluate("e=>e.scrollWidth <= e.clientWidth+1"), selector)
        # Reselecting the active source refreshes the same page and resets its scroll.
        # Wait for the replacement cards since the page count is unchanged.
        old_card = page.locator(".ib-card").first.element_handle()
        page.locator('[data-isource="all"]').click()
        page.wait_for_function("card => !card.isConnected", arg=old_card)
        expect(page.locator("#ib-page-count")).to_have_text("1–30 / 32")
        scroll = page.locator("#inbox-view .subview-scroll")
        scroll.evaluate("el => el.scrollTop = el.scrollHeight")
        self.assertGreater(scroll.evaluate("el => el.scrollTop"), 0)
        page.locator('.view-tab[data-view="stream"]').click()
        page.locator("#rail-inbox-all").click()
        expect(page.locator("#inbox-status-tabs")).to_be_in_viewport()
        self.assertFalse([item for item in posts if item[0].startswith("/api/inbox/")], posts)
        self.assertEqual(errors, [])
