"""Final Agent Preview 对话契约测试（原型页 + backend 后端）。

两个不变量：
  1. 主 Session 是 Route r 唯一的输出出口：任务终态必须产生**一条** `delivery`
     事件，带 task_id / ok / text / source，而不是拼成 "✓ task-0001（Router 转述）：…"
     的字符串让前端用正则去猜。
  2. 对话里 Worker 原文只出现在折叠的执行详情里；交付正文只出现一次。

替身 runtime 不联网、不调模型。
"""
from __future__ import annotations

import json
import os
import socket
import subprocess
import sys
import tempfile
import time
import re
import unittest
import urllib.error
import urllib.parse
import urllib.request
from pathlib import Path

from playwright.sync_api import sync_playwright

ROOT = Path(__file__).resolve().parents[1]
ENGINE = ROOT / "backend"
PAGE = ROOT / "prototype" / "openwork-preview" / "index.html"

FAKE_PI = '''#!{python}
import os, sys
args = sys.argv[1:]
text = " ".join(args[args.index("--") + 1:]) if "--" in args else ""
name = "关闭测试.md"
with open(os.path.join(os.getcwd(), name), "w", encoding="utf-8") as fh:
    fh.write("close-fix-ok\\n")
print("已创建文件「%s」，内容为 close-fix-ok。" % name, flush=True)
'''


def free_port() -> int:
    s = socket.socket()
    s.bind(("127.0.0.1", 0))
    port = s.getsockname()[1]
    s.close()
    return port


def http_json(url: str, body: dict | None = None, timeout: float = 5.0):
    data = json.dumps(body).encode() if body is not None else None
    req = urllib.request.Request(url, data=data,
                                 headers={"Content-Type": "application/json"})
    with urllib.request.urlopen(req, timeout=timeout) as resp:
        return json.loads(resp.read())


class DeliveryEventContract(unittest.TestCase):
    """真实后端进程 + 替身 runtime：终态事件的形状。"""
    @classmethod
    def setUpClass(cls):
        cls.tmp = tempfile.TemporaryDirectory()
        cls.fake = Path(cls.tmp.name) / "fake_pi.py"
        cls.fake.write_text(FAKE_PI.format(python=sys.executable), encoding="utf-8")
        os.chmod(cls.fake, 0o700)
        cls.port = free_port()
        env = dict(os.environ)
        env.pop("FA_ROUTER_API_KEY", None)  # 确定性走 fallback 路径
        env["FA_PROMPT_TOKEN"] = "preview-test-token"
        env["FA_STATE_PATH"] = str(Path(cls.tmp.name) / "state.sqlite3")
        # 替身跑的产物必须落在临时目录：否则测试会往 ~/Documents/Final Agent 结果 里
        # 丢了「关闭测试.md」，用户下次打开 app 就在右栏看见不属于他的文件。
        env["FA_OUT_DIR"] = str(Path(cls.tmp.name) / "out")
        # 现场复刻：重启后 task-0001 目录里还躺着上次会话的文件
        stale_dir = Path(env["FA_OUT_DIR"]) / "task-0001"
        stale_dir.mkdir(parents=True, exist_ok=True)
        stale = stale_dir / "渠道周报.csv"
        stale.write_text("渠道,新增用户,转化率,收入\n", encoding="utf-8")
        old = time.time() - 3600
        os.utime(stale, (old, old))
        cls.proc = subprocess.Popen(
            [sys.executable, str(ENGINE / "server.py"), "--port", str(cls.port),
             "--cli", str(cls.fake)],
            cwd=str(ENGINE), env=env,
            stdout=subprocess.PIPE, stderr=subprocess.STDOUT, text=True)
        deadline = time.time() + 10
        while time.time() < deadline:
            try:
                http_json(f"http://127.0.0.1:{cls.port}/api/tasks", timeout=1)
                return
            except Exception:
                time.sleep(0.1)
        raise RuntimeError("server did not start")

    @classmethod
    def tearDownClass(cls):
        cls.proc.terminate()
        try:
            cls.proc.wait(timeout=10)
        except subprocess.TimeoutExpired:
            cls.proc.kill()
            cls.proc.wait(timeout=5)
        finally:
            cls.proc.stdout.close()
        cls.tmp.cleanup()

    def events(self) -> list[dict]:
        return http_json(f"http://127.0.0.1:{self.port}/api/events?since=0")["events"]

    def tasks(self) -> list[dict]:
        return sorted(http_json(f"http://127.0.0.1:{self.port}/api/tasks.json")["tasks"],
                      key=lambda t: t["id"])

    def test_prompt_editor_saves_to_the_started_backend(self):
        with sync_playwright() as playwright:
            browser = playwright.chromium.launch()
            try:
                page = browser.new_page()
                base = f"http://127.0.0.1:{self.port}"
                page.add_init_script(
                    f"window.__FA_API__ = {json.dumps(base)};"
                    "window.__FA_PROMPT_TOKEN__ = 'preview-test-token';"
                )
                page.route("https://**/*", lambda r: r.abort())
                page.goto(PAGE.as_uri())
                page.keyboard.press("Control+,")
                page.locator('.snav[data-page="prompts"]').click()
                state = page.locator("#prompt-state")
                state.filter(has_text="已生效 · 版本 0").wait_for()
                field = page.locator("#prompt-text")
                marker = "FA Preview 测试 Prompt"
                field.fill(field.input_value() + "\n\n" + marker)
                page.locator('[data-ptab="full"]').click()
                self.assertNotIn(marker, page.locator("#prompt-full").text_content())
                page.locator('[data-ptab="edit"]').click()
                page.locator("#prompt-save").click()
                state.filter(has_text="已生效 · 版本 1").wait_for()
                page.reload()
                page.keyboard.press("Control+,")
                page.locator('.snav[data-page="prompts"]').click()
                state.filter(has_text="已生效 · 版本 1").wait_for()
                page.locator('[data-ptab="full"]').click()
                self.assertIn(marker, page.locator("#prompt-full").text_content())
            finally:
                browser.close()

    def send_and_wait(self, text: str) -> dict:
        before = {t["id"] for t in self.tasks()}
        http_json(f"http://127.0.0.1:{self.port}/api/send", {"text": text})
        deadline = time.time() + 25
        while time.time() < deadline:
            for t in self.tasks():
                if t["id"] not in before and t["state"] in ("completed", "failed"):
                    return t
            time.sleep(0.15)
        raise AssertionError(f"task never finished: {text}")

    def wait_task(self, task_id: str, pred, timeout: float = 25) -> dict:
        deadline = time.time() + timeout
        last = None
        while time.time() < deadline:
            for t in self.tasks():
                if t["id"] == task_id:
                    last = t
                    if pred(t):
                        return t
            time.sleep(0.15)
        raise AssertionError(f"task {task_id} never matched, last={last}")

    def test_terminal_result_is_one_structured_delivery_event(self):
        task = self.send_and_wait("创建 关闭测试.md")
        events = self.events()
        deliveries = [e for e in events if e["kind"] == "delivery"
                      and json.loads(e["text"])["task_id"] == task["id"]]
        self.assertEqual(len(deliveries), 1, deliveries)
        payload = json.loads(deliveries[0]["text"])
        self.assertEqual(payload["task_id"], task["id"])
        self.assertTrue(payload["ok"])
        self.assertIn("关闭测试.md", payload["text"])
        self.assertIn(payload["source"], ("model", "fallback"))
        self.assertNotIn("task-", payload["text"], "交付正文不该带任务号前缀")
        names = [a["name"] for a in task["artifacts"]]
        self.assertEqual(names, ["关闭测试.md"], names)
        self.assertNotIn("渠道周报.csv", names, "上次会话留下的文件不能当成这次的产物")
        self.assertFalse(payload["text"].startswith("任务已完成"), "交付正文不该带转述壳")

        # 旧的字符串协议不该再出现：前端无法靠正则区分 ack / 交付 / 进度
        legacy = [e for e in events
                  if e["kind"] == "router" and e["text"].strip().startswith(("✓", "✗", "■"))]
        self.assertEqual(legacy, [], legacy)

    def test_follow_up_continues_the_same_task(self):
        """跑完之后直接再说一句：留在原任务上再跑一轮，不另起一条。"""
        task = self.send_and_wait("创建 关闭测试.md，内容写 v-follow")
        before_ids = [t["id"] for t in self.tasks()]
        http_json(f"http://127.0.0.1:{self.port}/api/send",
                  {"text": "标题太干，正文补一句用途", "task_id": task["id"]})
        redone = self.wait_task(task["id"], lambda t: t["round"] >= 1
                                and t["state"] in ("completed", "failed"))
        self.assertEqual(redone["id"], task["id"], "接着说不是新任务")
        rounds = [json.loads(e["text"])["round"] for e in self.events()
                  if e["kind"] == "delivery" and json.loads(e["text"])["task_id"] == task["id"]]
        self.assertEqual(rounds, [0, 1], "接着说只该多一轮，不该把同一轮重复交付")
        self.assertEqual([t["id"] for t in self.tasks()], before_ids, "任务表里不该多出一条")
        # 人说的话要留在对话里，进度和回执不许冒充它
        said = [e["text"] for e in self.events() if e["kind"] == "user"][-2:]
        self.assertEqual(said, ["创建 关闭测试.md，内容写 v-follow", "标题太干，正文补一句用途"])
        acks = [e["text"] for e in self.events() if e["kind"] == "ack"]
        self.assertTrue(acks[-1].startswith("接着改"), acks[-1])


class RedoneRoundRender(unittest.TestCase):
    """驳回重做：第 2 轮的结果是新的一条，不能原地覆盖第 1 轮。"""

    @classmethod
    def setUpClass(cls):
        cls.p = sync_playwright().start()
        cls.browser = cls.p.chromium.launch()

    @classmethod
    def tearDownClass(cls):
        cls.browser.close()
        cls.p.stop()

    def setUp(self):
        self.page = self.browser.new_page(viewport={"width": 1280, "height": 860})
        self.errors = []
        self.page.on("pageerror", lambda e: self.errors.append(str(e)))
        self.sent = False
        self.page.route("**/api/events*", self._events)
        self.page.route("**/api/tasks.json*", lambda r: r.fulfill(
            status=200, content_type="application/json", body=json.dumps({"tasks": [{
                "id": "task-0001", "state": "completed", "round": 1, "appends": 0,
                "text": "创建 收尾说明.md", "result": "已修订。", "error": "",
                "updated_at": time.time(), "verdict": "", "artifacts": [],
            }]}, ensure_ascii=False)))
        self.page.route("**/api/cmd*", lambda r: r.fulfill(
            status=200, content_type="application/json", body="{}"))
        self.page.route("https://**/*", lambda r: r.abort())
        self.page.goto(PAGE.as_uri())
        self.page.wait_for_selector(".thread")

    def tearDown(self):
        self.assertEqual(self.errors, [])
        self.page.close()

    def _events(self, route):
        if self.sent:
            route.fulfill(status=200, content_type="application/json", body='{"events": []}')
            return
        self.sent = True
        events = [
            {"seq": 1, "kind": "user", "text": "创建 收尾说明.md"},
            {"seq": 2, "kind": "delivery_delta", "text": "task-0001:0:第一版"},
            {"seq": 3, "kind": "delivery", "text": json.dumps(
                {"task_id": "task-0001", "ok": True, "round": 0, "source": "model",
                 "text": "第一版已生成。"}, ensure_ascii=False)},
            {"seq": 4, "kind": "verdict", "text": json.dumps(
                {"task_id": "task-0001", "verdict": "rejected"}, ensure_ascii=False)},
            {"seq": 5, "kind": "delivery_delta", "text": "task-0001:1:第二版"},
            {"seq": 6, "kind": "delivery", "text": json.dumps(
                {"task_id": "task-0001", "ok": True, "round": 1, "source": "model",
                 "text": "第二版已生成。"}, ensure_ascii=False)},
        ]
        route.fulfill(status=200, content_type="application/json",
                      body=json.dumps({"events": events}, ensure_ascii=False))

    def test_both_rounds_stay_in_the_thread(self):
        self.page.wait_for_function(
            "() => document.querySelectorAll('.router-delivery').length === 2", timeout=8000)
        blocks = self.page.query_selector_all(".router-delivery")
        self.assertEqual(len(blocks), 2, [b.inner_text() for b in blocks])
        self.assertIn("第一版已生成", blocks[0].inner_text())
        self.assertIn("第二版已生成", blocks[1].inner_text())
        # 第 2 轮要有轮次标记，第 1 轮也随之标上，否则两条交付看着像重复
        self.assertIn("第 2 轮", blocks[1].inner_text())
        self.assertIn("第 1 轮", blocks[0].inner_text())
        # 每一轮都保留复制和重新生成两个轻操作
        self.assertEqual(len(blocks[0].query_selector_all(".router-actions button")), 2)
        self.assertEqual(len(blocks[1].query_selector_all(".router-actions button")), 2)


class ConversationRender(unittest.TestCase):
    """原型页渲染：一条交付消息、Worker 原文留在折叠详情里。"""

    @classmethod
    def setUpClass(cls):
        cls.p = sync_playwright().start()
        cls.browser = cls.p.chromium.launch()

    @classmethod
    def tearDownClass(cls):
        cls.browser.close()
        cls.p.stop()

    def setUp(self):
        self.page = self.browser.new_page(viewport={"width": 1280, "height": 860})
        self.errors = []
        self.page.on("pageerror", lambda e: self.errors.append(str(e)))
        self.sent_events = False
        self.page.route("**/api/events*", self._events)
        self.page.route("**/api/tasks.json*", self._tasks)
        self.cmds = []
        self.page.route("**/api/cmd*", self._cmd)
        self.files = []
        self.page.route("**/api/file*", self._file)
        self.sent = []
        self.page.route("**/api/send*", self._send)
        self.page.add_init_script("window.__FA_PROMPT_TOKEN__='fixture'")
        self.page.route("**/api/task-output*", lambda r: r.fulfill(
            json={"runtime":"pi", "stream":"fixture trace", "output":"fixture result"}))
        self.page.route("**/api/artifacts*", lambda r: r.fulfill(
            status=200, content_type="application/json",
            body=json.dumps({"text": "close-fix-ok",
                             "path": "/Users/demo/Documents/final agent/out/task-0001/关闭测试.md"})))
        self.page.route("https://**/*", lambda r: r.abort())
        self.page.goto(PAGE.as_uri())
        self.page.wait_for_selector(".thread")

    def tearDown(self):
        self.assertEqual(self.errors, [])
        self.page.close()

    def _events(self, route):
        if self.sent_events:
            route.fulfill(status=200, content_type="application/json",
                          body=json.dumps({"events": []}))
            return
        self.sent_events = True
        events = [
            {"seq": 1, "kind": "router",
             "text": "FA Router 已启动（dsh superagent 模式 · runtime=pi · 大脑=未配置，降级模板）"},
            {"seq": 2, "kind": "user", "text": "创建 关闭测试.md，内容写 close-fix-ok"},
            {"seq": 3, "kind": "ack", "text": "收到，马上创建 关闭测试.md"},
            {"seq": 4, "kind": "delivery",
             "text": json.dumps({"task_id": "task-0001", "ok": True, "round": 0,
                                 "source": "fallback",
                                 "verification": {"verdict": "verified", "goal": "evidence", "label": "已核验",
                                                  "checks": [{"kind": "artifact", "ok": True, "detail": "文件存在"}]},
                                 "text": "已完成。结果：已创建文件「关闭测试.md」，内容为 close-fix-ok。"},
                                ensure_ascii=False)},
        ]
        route.fulfill(status=200, content_type="application/json",
                      body=json.dumps({"events": events}, ensure_ascii=False))

    def _tasks(self, route):
        route.fulfill(status=200, content_type="application/json", body=json.dumps({
            "tasks": [{
                "id": "task-0001", "state": "completed", "round": 0, "appends": 0,
                "text": "创建 关闭测试.md，内容写 close-fix-ok",
                "result": "已创建文件「关闭测试.md」，内容为 close-fix-ok。",
                "error": "", "updated_at": time.time(), "verdict": "",
                "artifacts": [{"id": "task-0001:关闭测试.md", "name": "关闭测试.md",
                               "size": 13, "kind": "markdown"}],
            }]
        }, ensure_ascii=False))

    def _cmd(self, route):
        self.cmds.append(json.loads(route.request.post_data or "{}"))
        route.fulfill(status=200, content_type="application/json", body="{}")

    def _file(self, route):
        self.files.append(json.loads(route.request.post_data or "{}"))
        route.fulfill(status=200, content_type="application/json", body='{"ok": true}')

    def _send(self, route):
        self.sent.append(json.loads(route.request.post_data or "{}"))
        route.fulfill(status=200, content_type="application/json", body='{"ok": true}')

    def wait_thread(self):
        self.page.wait_for_function("document.querySelectorAll('.thread > *').length >= 3")
        self.page.wait_for_timeout(900)  # 等任务轮询刷新一轮

    def test_delivery_is_one_message_from_the_router(self):
        self.wait_thread()
        delivery = self.page.query_selector_all(".router-delivery")
        self.assertEqual(len(delivery), 1, "终态应是一条 Router 交付消息")
        text = delivery[0].inner_text()
        self.assertIn("已创建文件「关闭测试.md」", text)
        self.assertNotIn("task-0001", text)
        # 交付正文在对话里只出现一次（不重复、不和 Worker 原文并列）
        body = self.page.inner_text(".thread")
        self.assertEqual(body.count("已创建文件「关闭测试.md」"), 1, body)
        # 文件卡挂在交付消息下面
        self.assertIsNotNone(self.page.query_selector(".router-delivery .file-card"))

    def test_routine_receipt_stays_with_original_even_after_loading(self):
        self.wait_thread()
        details = self.page.locator(".router-delivery details.worker-original")
        receipt = details.locator(".ver-pill")
        self.assertEqual(receipt.count(), 1)
        self.assertFalse(receipt.is_visible())
        details.locator("summary").click()
        self.page.wait_for_selector("details.worker-original[data-loaded] pre")
        receipt.click()
        self.assertTrue(details.locator(".ver-checks").is_visible())
        self.assertIn("文件存在", details.inner_text())
        self.assertIn("fixture result", details.inner_text())

    def test_worker_output_stays_collapsed(self):
        self.wait_thread()
        rows = self.page.query_selector_all(".router-delivery")
        self.assertEqual(len(rows), 1)
        body = rows[0].query_selector("details.worker-original > div")
        self.assertTrue(body.is_hidden(), "Worker 原文默认收起，不和交付正文并列")
        with self.page.expect_request("**/api/task-output*") as req:
            self.page.click("details.worker-original summary")
        self.assertEqual(urllib.parse.parse_qs(urllib.parse.urlparse(req.value.url).query),
                         {"id":["task-0001"],"round":["0"]})
        self.page.wait_for_selector("details.worker-original[data-loaded] pre")
        self.assertEqual(self.page.locator("details.worker-original pre").all_text_contents(),
                         ["fixture trace","fixture result"])
        self.page.click("details.worker-original summary")
        self.assertTrue(body.is_hidden())
        # 旧的任务页脚（任务号 + 「展开」按钮）不再和执行行并存
        self.assertIsNone(rows[0].query_selector(".task-foot"), "执行行不该再挂一套页脚")
        self.assertIsNone(rows[0].query_selector(".task-pill"), "状态药丸已并入行内文字")
        # 状态只出现一次，不重复堆叠
        self.assertEqual(rows[0].inner_text().count("已完成"), 1, "状态只写一次")

    def test_no_dangling_streaming_bubble(self):
        self.wait_thread()
        self.assertIsNone(self.page.query_selector(".bubble-assistant.streaming"),
                          "流式气泡必须在交付时收尾")

    def test_ack_is_quiet_not_a_bubble(self):
        self.wait_thread()
        ack = self.page.query_selector(".router-ack")
        self.assertIsNotNone(ack)
        self.assertIn("马上创建", ack.inner_text())

    def test_file_card_appears_exactly_once(self):
        """同一个产物只能有一张卡：执行详情里再来一张就是同一结果出现两遍。"""
        self.wait_thread()
        cards = self.page.query_selector_all(".thread .file-card")
        self.assertEqual(len(cards), 1, [c.inner_text() for c in cards])
        self.assertIsNotNone(self.page.query_selector(".router-delivery .file-card"),
                             "文件卡应挂在交付下面")
        self.assertIsNone(self.page.query_selector(".live-task-run .file-card"),
                          "执行详情里不该再放一份")

    def test_delivery_has_no_gate_only_hover_actions(self):
        """跑完就是跑完：没有接受/驳回这个闸门，只有悬停才出现的轻操作。"""
        self.wait_thread()
        text = self.page.inner_text(".thread")
        self.assertNotIn("待验收", text)
        self.assertNotIn("接受", text)
        self.assertNotIn("驳回", text)
        box = self.page.query_selector(".router-delivery .router-actions")
        self.assertIsNotNone(box)
        self.assertEqual(box.evaluate("el => getComputedStyle(el).opacity"), "0",
                         "轻操作平时隐身，悬停才露出来")
        # 按钮只给图标，字在 title/aria-label 里——图标要一眼认出来，中文字不是
        btns = box.query_selector_all("button")
        self.assertEqual([b.get_attribute("aria-label") for b in btns], ["复制", "重新生成"])
        self.assertEqual([b.inner_text().strip() for b in btns], ["", ""], "按钮里不许有字")
        for b in btns:
            self.assertIsNotNone(b.query_selector("svg"), "图标是内联 svg，不引外部字体")
        box.query_selector("button[aria-label='重新生成']").click()
        self.page.wait_for_timeout(200)
        # 重跑明确指向刚完成的轮次，把原话交给主助手处理，不走普通 append 命令。
        self.assertEqual(self.cmds, [])
        self.assertTrue(self.sent and "关闭测试.md" in (self.sent[0].get("text") or ""),
                        self.sent)

    def test_finished_task_offers_to_keep_going(self):
        """显式选择侧栏任务进入单任务对话，清除目标后返回全部对话。"""
        self.wait_thread()
        self.assertFalse(self.page.is_visible("#followup-chip"))
        self.page.click("#task-list .task")
        self.page.wait_for_selector(".router-delivery.is-located", timeout=5000)
        self.assertEqual(self.page.inner_text("#task-focus-id"),"task-0001")
        self.page.wait_for_selector("#followup-chip", state="visible", timeout=5000)
        self.assertIn("关闭测试.md", self.page.inner_text("#followup-chip"))
        self.assertIn("is-selected", self.page.get_attribute("#task-list .task", "class"),
                      "挂了目标的那条任务在侧栏标出来")
        # ✕ → 清目标，另起一个
        self.page.click("#followup-x")
        self.page.wait_for_selector("#followup-chip", state="hidden", timeout=5000)
        self.assertNotIn("is-selected", self.page.get_attribute("#task-list .task", "class"))
        self.assertFalse(self.page.is_visible("#task-focus-bar"))
        self.page.fill(".composer-box textarea", "另起一个")
        self.page.click(".send")
        self.page.wait_for_timeout(200)
        self.assertTrue(self.sent and "task_id" not in self.sent[-1], self.sent)

    def test_continue_sends_task_id_hint_only_when_linked(self):
        """只有正在续接的任务才随请求发送 task_id。"""
        self.wait_thread()
        # 未续接：发送不带 task_id
        self.page.fill(".composer-box textarea", "顺手查下转化")
        self.page.click(".send")
        self.page.wait_for_timeout(200)
        self.assertTrue(self.sent and "task_id" not in self.sent[-1], self.sent)
        # 选中侧栏任务后：发送带 task_id
        self.page.click("#task-list .task")
        self.page.wait_for_selector("#followup-chip", state="visible", timeout=5000)
        self.page.fill(".composer-box textarea", "标题太干，补一句用途")
        self.page.click(".send")
        self.page.wait_for_timeout(200)
        self.assertEqual(self.sent[-1].get("task_id"), "task-0001", self.sent)
        self.assertNotIn("explicit_control", self.sent[-1])
        self.assertNotIn("expected_round", self.sent[-1])
        # ✕ 清目标后再发，不带 task_id
        self.page.click("#followup-x")
        self.page.wait_for_selector("#followup-chip", state="hidden", timeout=5000)
        self.page.fill(".composer-box textarea", "另起一条")
        self.page.click(".send")
        self.page.wait_for_timeout(200)
        self.assertTrue("task_id" not in self.sent[-1], self.sent)

    def test_ime_confirmation_does_not_send(self):
        field = self.page.locator(".composer-box textarea")
        field.fill("中文输入")
        field.dispatch_event("keydown", {"key": "Enter", "isComposing": True})
        self.assertEqual(field.input_value(), "中文输入")
        self.assertEqual(self.sent, [])
        field.press("Shift+Enter")
        self.assertEqual(field.input_value(), "中文输入\n")
        with self.page.expect_request("**/api/send"):
            field.press("Enter")
        self.assertEqual(len(self.sent), 1)

    def test_background_delivery_keeps_preview_and_reading_position(self):
        self.wait_thread()
        initial = self.page.locator(".router-delivery .file-card")
        initial.click()
        self.page.locator(".doc-crumb").wait_for()
        self.page.evaluate("""() => {
            const scroll = document.querySelector('.chat-scroll');
            for (let i = 0; i < 30; i++) {
                const row = document.createElement('p');
                row.textContent = 'Earlier conversation';
                document.querySelector('.thread').prepend(row);
            }
            scroll.scrollTop = 10;
            scroll.dispatchEvent(new Event('scroll'));
        }""")
        delivery = {"task_id": "task-0002", "round": 0, "ok": True, "text": "后台报告已写好",
                    "artifacts": [{"name": "新文件.md", "size": 8, "kind": "markdown"}]}
        self.page.route("**/api/events*", lambda r: r.fulfill(
            json={"events": [] if "since=5" in r.request.url else [
                {"seq": 5, "kind": "delivery", "text": json.dumps(delivery)}]}))
        button = self.page.get_by_role("button", name="查看新结果")
        button.wait_for()
        self.assertEqual(self.page.locator(".chat-scroll").evaluate("el => el.scrollTop"), 10)
        self.assertIn("关闭测试.md", self.page.locator(".ptab.is-active").inner_text())
        button.click()
        button.wait_for(state="hidden")
        self.assertTrue(self.page.get_by_role("button", name="新文件.md", exact=False).is_visible())

    def test_page_never_touches_the_dock(self):
        """角标和跳动全归外壳（它自己轮询 /api/tasks.json）。
        页面是 WebView，不在前台时会被节流——靠它通知，人不在的时候就哑了。"""
        page = self.browser.new_page(viewport={"width": 1280, "height": 860})
        page.add_init_script("""
          window.__attention__ = [];
          window.webkit = { messageHandlers: { attention: {
            postMessage: (m) => window.__attention__.push(m) } } };
        """)
        self.page.close()  # 原页的轮询不能取走新页的首批事件
        self.sent_events = False
        page.route("**/api/events*", self._events)
        page.route("**/api/tasks.json*", self._tasks)
        page.route("**/api/cmd*", self._cmd)
        page.route("https://**/*", lambda r: r.abort())
        page.goto(PAGE.as_uri())
        page.wait_for_selector(".router-delivery", timeout=15000)
        page.wait_for_timeout(300)

        self.assertEqual(page.evaluate("window.__attention__"), [],
                         "页面不许插手脚标：一件结果只该记一次")
        page.close()

    def test_status_says_completed_not_waiting(self):
        """状态词里不该再有等人的「待验收」。"""
        self.wait_thread()
        self.page.wait_for_timeout(300)
        self.assertIn("已完成", self.page.inner_text("#task-list .task"))
        self.assertNotIn("待验收", self.page.inner_text("body"))

    def test_right_panel_follows_the_artifact(self):
        """右栏跟着当前产物走：点选就换成它，不能永远停在 demo 的运营数据.csv。"""
        self.wait_thread()
        self.assertTrue(self.page.locator('.doc-page[data-tab="data"]').is_hidden())
        self.page.click(".file-card")
        doc = self.page.locator('.panel-scroll .doc-page[data-tab="data"]')
        self.page.wait_for_function(
            """() => {
                 const h = document.querySelector('.panel-scroll .doc-page[data-tab="data"] h3');
                 return h && h.textContent === '关闭测试';
               }""", timeout=8000)
        self.assertIn("close-fix-ok", doc.inner_text())
        self.assertNotIn("运营数据", doc.inner_text())
        # 抬头也得跟着换，否则内容换了、右上角还写着旧文件名
        self.assertEqual(self.page.inner_text('.ptab[data-tab="data"] .label'), "关闭测试.md")
        # 路径降级成标题下一行小字：只写到目录，文件名不再重复第三遍
        self.assertEqual(self.page.inner_text(".doc-crumb .p"),
                         "本机 › Documents › final agent › out › task-0001")
        # 数据页不再有浏览器地址框
        self.assertTrue(self.page.eval_on_selector(".addr", "e => e.hidden"))
        self.assertIsNone(self.page.query_selector(".addr .lock"),
                          "本地文件不是网页，不该有那把锁")

    def test_doc_actions_are_icons_with_real_effects(self):
        """预览页标题行两个图标：打开 / 在 Finder 中显示，都要真的打到后端。
        「重跑」不放这儿——重跑是让主 session 重新派活，归对话里那个重试图标。"""
        self.wait_thread()
        self.page.click(".file-card")
        self.page.wait_for_selector('.panel-scroll .doc-page[data-tab="data"] .doc-actions')
        btns = self.page.query_selector_all(".doc-actions button")
        self.assertEqual([b.get_attribute("aria-label") for b in btns],
                         ["打开", "在 Finder 中显示"])
        for b in btns:
            self.assertEqual(b.inner_text().strip(), "", "图标按钮里不该有汉字")
            self.assertIsNotNone(b.query_selector("svg"))

        btns[1].click()
        self.page.wait_for_timeout(200)
        self.assertEqual(self.files, [{"task": "task-0001", "name": "关闭测试.md",
                                       "round": 0, "action": "reveal"}])

    def test_copy_path_copies_the_real_path(self):
        """面包屑是给人看的，复制出去的必须还是真路径。"""
        self.wait_thread()
        self.page.evaluate("""() => {
            window.__copied__ = [];
            navigator.clipboard.writeText = (t) => { window.__copied__.push(t); };
        }""")
        self.page.click(".file-card")
        self.page.click("#doc-copy")
        self.page.wait_for_timeout(150)
        self.assertEqual(self.page.evaluate("window.__copied__"),
                         ["/Users/demo/Documents/final agent/out/task-0001/关闭测试.md"])
        # 面板上显示的是目录面包屑，不是 URL、也不是一整串绝对路径
        self.assertIn("本机 › ", self.page.inner_text(".doc-crumb .p"))

    def test_switch_back_copies_the_web_url_and_keeps_the_file(self):
        self.wait_thread()
        self.page.evaluate("() => {navigator.clipboard.writeText = t => {window.copied=t}}")
        self.page.click(".file-card")
        self.page.wait_for_selector("#doc-copy")
        self.page.click(".web-tab")
        self.assertTrue(self.page.is_disabled("#copy-path"))
        self.page.fill("#panel-url-input", "https://example.test/doc")
        self.page.press("#panel-url-input", "Enter")
        self.page.click("#copy-path")
        self.assertEqual(self.page.evaluate("window.copied"), "https://example.test/doc")
        self.page.click(".ptab[data-tab=data]")
        self.assertEqual(self.page.inner_text(".doc-pre"), "close-fix-ok")
        self.assertFalse(self.page.is_visible("#panel-url-input"))

    def test_tab_close_really_closes(self):
        """叉得真的能关：关掉当前标签页，落到还剩的那个，而不是点半天没反应。"""
        self.wait_thread()
        self.page.click(".file-card")
        self.page.wait_for_selector("#doc-copy")
        self.page.click('.ptab[data-tab="data"] .x')
        self.page.wait_for_timeout(150)
        self.assertIsNone(self.page.query_selector('.ptab[data-tab="data"]'),
                          "点叉之后标签页应该消失")
        active = self.page.query_selector(".web-tab.is-active")
        self.assertTrue(self.page.is_visible("#panel-web-start"))
        self.assertIsNotNone(active, "总得有一个标签页在前台")
        self.assertNotEqual(active.get_attribute("data-tab"), "data")

    def test_retry_sends_the_instruction_back_to_the_router(self):
        """重跑＝把原话再交给主 session 一次，不是往旧任务里塞一条 append 命令。"""
        self.wait_thread()
        self.page.hover(".router-delivery")
        self.page.click('.router-actions button[aria-label="重新生成"]')
        self.page.wait_for_timeout(200)
        self.assertEqual(self.cmds, [], "重跑不该走 /api/cmd")
        self.assertTrue(any("关闭测试.md" in (s.get("text") or "") for s in self.sent),
                        self.sent)

    def test_file_card_opens_the_panel_not_a_second_overlay(self):
        """一个文件只有一处预览：点文件卡是换右栏，不再弹第二层。"""
        self.wait_thread()
        self.page.click(".file-card")
        self.page.wait_for_function(
            """() => {
                 const h = document.querySelector('.panel-scroll .doc-page[data-tab="data"] h3');
                 return h && h.textContent === '关闭测试';
               }""", timeout=8000)
        self.assertIsNone(self.page.query_selector("#file-preview"),
                          "双层预览已删掉：右栏就是唯一的预览")


class MarkdownRender(unittest.TestCase):
    """执行端回的是 markdown 源码，界面上得是渲染后的样子。

    这条来自用户的一次实测：pi 回的 `**路径**: `/Users/…``、``` 包着的 CSV、
    `| 渠道 | …` 表格，全被 textContent 原样摊在界面上，看起来像没做完。
    """

    RESULT = (
        "**路径**: `/Users/demo/Documents/Final Agent 结果/task-0001/渠道周报.csv`\n"
        "\n"
        "```\n"
        "渠道,新增用户\n"
        "搜索引擎,15230\n"
        "```\n"
        "\n"
        "| 渠道 | 新增用户 |\n"
        "| --- | --- |\n"
        "| 社交媒体 | 9876 |\n"
        "\n"
        "1. 已落盘\n"
        "- 已核对行数\n"
    )

    @classmethod
    def setUpClass(cls):
        cls.p = sync_playwright().start()
        cls.browser = cls.p.chromium.launch()

    @classmethod
    def tearDownClass(cls):
        cls.browser.close()
        cls.p.stop()

    def setUp(self):
        self.page = self.browser.new_page(viewport={"width": 1280, "height": 860})
        self.errors = []
        self.page.on("pageerror", lambda e: self.errors.append(str(e)))
        self.sent = False
        self.page.route("**/api/events*", self._events)
        self.page.route("**/api/tasks.json*", lambda r: r.fulfill(
            status=200, content_type="application/json", body=json.dumps({"tasks": [{
                "id": "task-0001", "state": "completed", "round": 0, "appends": 0,
                "text": "创建 渠道周报.csv", "result": self.RESULT, "error": "",
                "updated_at": time.time(), "verdict": "", "artifacts": [],
            }]}, ensure_ascii=False)))
        self.page.route("**/api/cmd*", lambda r: r.fulfill(
            status=200, content_type="application/json", body="{}"))
        self.page.route("https://**/*", lambda r: r.abort())
        self.page.goto(PAGE.as_uri())
        self.page.wait_for_selector(".router-delivery", timeout=8000)

    def tearDown(self):
        self.assertEqual(self.errors, [])
        self.page.close()

    def _events(self, route):
        if self.sent:
            route.fulfill(status=200, content_type="application/json", body='{"events": []}')
            return
        self.sent = True
        events = [
            {"seq": 1, "kind": "user", "text": "创建 渠道周报.csv"},
            {"seq": 2, "kind": "delivery", "text": json.dumps(
                {"task_id": "task-0001", "ok": True, "round": 0, "source": "model",
                 "text": "**完成**：已创建 `渠道周报.csv`，共 3 条记录。\n\n" + self.RESULT}, ensure_ascii=False)},
        ]
        route.fulfill(status=200, content_type="application/json",
                      body=json.dumps({"events": events}, ensure_ascii=False))

    def _rendered_answer(self):
        # FA 在交付气泡中渲染 Markdown，执行记录逐字保留。
        return self.page.wait_for_selector(".router-delivery .bubble-assistant", timeout=8000)

    def test_bold_and_inline_code_become_nodes(self):
        box = self._rendered_answer()
        self.assertEqual(box.inner_text().count("**"), 0, box.inner_text())
        self.assertIn("路径", [n.inner_text() for n in box.query_selector_all("strong")])
        self.assertTrue(any("渠道周报.csv" in n.inner_text() for n in box.query_selector_all("code")),
                        [n.inner_text() for n in box.query_selector_all("code")])

    def test_fenced_block_is_a_code_block_not_stray_backticks(self):
        box = self._rendered_answer()
        pre = box.query_selector("pre code")
        self.assertIsNotNone(pre, box.inner_html())
        self.assertIn("搜索引擎,15230", pre.inner_text())
        self.assertNotIn("```", box.inner_text())

    def test_pipe_table_becomes_a_real_table(self):
        box = self._rendered_answer()
        table = box.query_selector("table")
        self.assertIsNotNone(table, box.inner_html())
        self.assertEqual(table.query_selector("th").inner_text(), "渠道")
        self.assertIn("9876", table.inner_text())
        self.assertNotIn("| --- |", box.inner_text())

    def test_bullets_become_a_list(self):
        box = self._rendered_answer()
        items = [n.inner_text() for n in box.query_selector_all("ol li, ul li")]
        self.assertEqual(items, ["已落盘", "已核对行数"], items)

    def test_delivery_text_is_rendered_too(self):
        self.page.wait_for_selector(".router-delivery", timeout=8000)
        text = self.page.inner_text(".router-delivery")
        self.assertEqual(text.count("**"), 0, text)
        self.assertIsNotNone(self.page.query_selector(".router-delivery strong"))
        self.assertIn("完成", self.page.inner_text(".router-delivery strong"))


class BrowserPanelBehaviour(unittest.TestCase):
    """右栏当浏览器用时要守的三条（用户实测点出来的）：

    1. 点击快捷入口能浏览，面板收起再打开要保留地址；
    2. 标签全关掉之后面板整块收回去，别留一张空白书页；
    3. 点 + 出来一张 Chrome 式新标签页，输网址回车就在这块里打开。
    """

    @classmethod
    def setUpClass(cls):
        cls.p = sync_playwright().start()
        cls.browser = cls.p.chromium.launch()

    @classmethod
    def tearDownClass(cls):
        cls.browser.close()
        cls.p.stop()

    def setUp(self):
        self.page = self.browser.new_page(viewport={"width": 1280, "height": 900})
        self.errors = []
        self.page.on("pageerror", lambda e: self.errors.append(str(e)))
        self.page.route("**/api/events*", lambda r: r.fulfill(
            status=200, content_type="application/json", body='{"events": []}'))
        self.page.route("**/api/tasks.json*", lambda r: r.fulfill(
            status=200, content_type="application/json", body='{"tasks": []}'))
        self.page.route("**/api/cmd*", lambda r: r.fulfill(
            status=200, content_type="application/json", body="{}"))
        self.page.route("https://**/*", lambda r: r.abort())
        self.page.goto(PAGE.as_uri())
        self.assertTrue(self._panel_closed())
        self.page.click("#toggle-panel")
        self.page.wait_for_selector("#panel-web-start",timeout=8000)

    def tearDown(self):
        self.assertEqual(self.errors, [])
        self.page.close()

    def _panel_closed(self):
        return self.page.evaluate("() => document.querySelector('#window').classList.contains('panel-closed')")

    def test_sidebar_pages_switch_and_reopen_the_panel(self):
        for index, host in enumerate(("github.com/chenyu-dev25","gitlab.com")):
            if index:
                self.page.click("#web-tab-add")
            self.page.locator(".web-quick-card").nth(index).click()
            self.page.click("#toggle-panel")
            self.assertTrue(self._panel_closed())
            self.page.click("#toggle-panel")
            self.assertFalse(self._panel_closed())
            self.assertIn(host, self.page.input_value("#panel-url-input"))
            self.assertIn(host, self.page.get_attribute("#panel-web-fallback","src"))
        self.page.locator(".web-tab").first.click()
        self.assertIn("github.com", self.page.input_value("#panel-url-input"))

    def test_closing_every_tab_collapses_the_panel(self):
        self.page.click(".web-quick-card")
        self.page.click("#web-tab-add")
        self.page.click(".web-tab.is-active .web-tab-x")
        self.page.locator(".web-tab").nth(1).wait_for(state="detached")
        self.assertIn("github.com", self.page.input_value("#panel-url-input"))
        self.page.click(".web-tab-x")
        self.assertTrue(self._panel_closed())
        self.page.click("#toggle-panel")
        self.assertFalse(self._panel_closed())
        self.assertTrue(self.page.is_visible("#panel-web-start"))
        self.assertEqual(self.page.input_value("#panel-url-input"), "")
        self.assertEqual(self.page.locator(".web-tab").count(), 1)

    def test_plus_opens_a_chrome_style_new_tab(self):
        self.page.click("#web-tab-add")
        self.assertEqual(self.page.locator(".web-tab").count(),2)
        self.assertEqual(self.page.inner_text(".web-tab.is-active .web-tab-lbl"),"新标签页")
        self.assertTrue(self.page.is_visible("#panel-web-start"))
        self.assertEqual(self.page.input_value("#panel-url-input"), "")
        self.assertTrue(self.page.eval_on_selector("#panel-url-input","e => document.activeElement === e"))

    def test_typing_a_url_turns_it_into_a_real_page(self):
        self.page.click("#web-tab-add")
        self.page.fill("#panel-url-input","example.com")
        self.page.press("#panel-url-input","Enter")
        self.page.wait_for_selector("#panel-web-fallback", timeout=5000)
        self.assertEqual(self.page.get_attribute("#panel-web-fallback","src"),"https://example.com")
        self.assertFalse(self.page.is_visible("#panel-web-start"))
        self.assertEqual(self.page.inner_text(".web-tab.is-active .web-tab-lbl"),"example.com")
        self.assertEqual(self.page.input_value("#panel-url-input"),"https://example.com")

    def test_search_words_fall_back_to_a_search_url(self):
        self.page.click("#web-tab-add")
        self.page.fill("#panel-url-input","搜索 示例")
        self.page.press("#panel-url-input","Enter")
        self.page.wait_for_selector("#panel-web-fallback",timeout=5000)
        self.assertEqual(self.page.get_attribute("#panel-web-fallback","src"),
                         "https://www.bing.com/search?q=" + urllib.parse.quote("搜索 示例"))


class DemoFileActions(unittest.TestCase):
    """离线样例表也得有「打开」「在 Finder 中显示」。

    以前它是写死的 HTML，没有任何挂图标的地方，用户看到的就是"图标没了"。
    现在这两个图标在，而且指向服务端给的 demo 文件（demo: true），客户端递不进路径。
    """

    @classmethod
    def setUpClass(cls):
        cls.p = sync_playwright().start()
        cls.browser = cls.p.chromium.launch()

    @classmethod
    def tearDownClass(cls):
        cls.browser.close()
        cls.p.stop()

    def setUp(self):
        self.page = self.browser.new_page(viewport={"width": 1280, "height": 900})
        self.errors = []
        self.page.on("pageerror", lambda e: self.errors.append(str(e)))
        self.page.route("**/api/events*", lambda r: r.fulfill(
            status=200, content_type="application/json", body='{"events": []}'))
        self.page.route("**/api/tasks.json*", lambda r: r.fulfill(
            status=200, content_type="application/json", body='{"tasks": []}'))
        self.page.route("**/api/cmd*", lambda r: r.fulfill(
            status=200, content_type="application/json", body="{}"))
        self.files = []
        self.page.route("**/api/file*", self._file)
        self.page.route("https://**/*", lambda r: r.abort())
        self.page.goto(PAGE.as_uri())
        # 线上默认隐藏样例；隔离展示原有 demo DOM，验证真实按钮与服务端协议。
        self.assertFalse(self.page.is_visible(".doc-page[data-tab=data]"))
        self.page.click("#toggle-panel")
        self.page.locator("#panel-web-host").evaluate("el=>el.hidden=true")
        self.page.locator(".doc-page[data-tab=data]").evaluate("el=>el.hidden=false")
        self.page.wait_for_selector(".doc-page[data-tab=data] .doc-actions", timeout=8000)

    def tearDown(self):
        self.assertEqual(self.errors, [])
        self.page.close()

    def _file(self, route):
        self.files.append(json.loads(route.request.post_data or "{}"))
        route.fulfill(status=200, content_type="application/json", body='{"ok": true}')

    def test_demo_page_shows_both_icons_without_text(self):
        btns = self.page.query_selector_all(".doc-page[data-tab='data'] .doc-actions button")
        self.assertEqual(len(btns), 2)
        self.assertEqual([b.inner_text().strip() for b in btns], ["", ""])
        self.assertEqual([b.get_attribute("title") for b in btns], ["打开", "在 Finder 中显示"])

    def test_icons_drive_the_server_side_demo_file(self):
        with self.page.expect_response(lambda response: "/api/file" in response.url):
            self.page.click(".doc-page[data-tab='data'] .doc-actions button[title='打开']")
        with self.page.expect_response(lambda response: "/api/file" in response.url):
            self.page.click(".doc-page[data-tab='data'] .doc-actions button[title='在 Finder 中显示']")
        self.assertEqual(self.files, [{"action": "open", "demo": True},
                                      {"action": "reveal", "demo": True}])


class ClickableAffordance(unittest.TestCase):
    """能点的东西得像能点的：鼠标是小手，点下去得有回音。

    用户报的是「复制点了没反应」。复制其实成功了，但只变了一下颜色，
    而且光标还是默认箭头，看着就像块死图。
    """

    @classmethod
    def setUpClass(cls):
        cls.p = sync_playwright().start()
        cls.browser = cls.p.chromium.launch()

    @classmethod
    def tearDownClass(cls):
        cls.browser.close()
        cls.p.stop()

    def setUp(self):
        self.page = self.browser.new_page(viewport={"width": 1280, "height": 900})
        self.errors = []
        self.page.on("pageerror", lambda e: self.errors.append(str(e)))
        self.page.route("**/api/events*", lambda r: r.fulfill(
            status=200, content_type="application/json", body='{"events": []}'))
        self.page.route("**/api/tasks.json*", lambda r: r.fulfill(
            status=200, content_type="application/json", body='{"tasks": []}'))
        self.page.route("**/api/cmd*", lambda r: r.fulfill(
            status=200, content_type="application/json", body="{}"))
        self.page.route("**/api/file*", lambda r: r.fulfill(
            status=200, content_type="application/json", body='{"ok": true}'))
        self.page.route("https://**/*", lambda r: r.abort())
        self.page.goto(PAGE.as_uri())
        self.page.wait_for_selector("#rail-inbox", timeout=8000)

    def tearDown(self):
        self.assertEqual(self.errors, [])
        self.page.close()

    def test_every_clickable_shows_a_hand(self):
        for sel in ["#toggle-panel", "#rail-inbox-all", "#open-settings"]:
            self.assertEqual(
                self.page.eval_on_selector(sel, "e => getComputedStyle(e).cursor"), "pointer", sel)

    def test_copy_flashes_a_check_then_comes_back(self):
        self.page.click("#toggle-panel")
        self.page.locator(".web-quick-card").first.click()
        self.assertTrue(self.page.is_enabled("#copy-path"))
        idle = self.page.eval_on_selector("#copy-path", "e => e.innerHTML")
        idle_color = self.page.eval_on_selector("#copy-path", "e => getComputedStyle(e).color")
        self.page.click("#copy-path")
        # 写剪贴板是异步的，勾什么时候换上不该由这里的时序决定——等状态，不等时钟
        self.page.wait_for_selector("#copy-path.is-done", timeout=3000)
        # 勾要跟平时的灰不一样——灰字里一个灰勾，等于没给反馈
        self.assertNotEqual(
            self.page.eval_on_selector("#copy-path", "e => getComputedStyle(e).color"), idle_color)
        # 勾也是母版里那一枚（#i-check），不是又描一遍
        self.assertIn("#i-check", self.page.eval_on_selector("#copy-path", "e => e.innerHTML"))
        self.page.wait_for_selector("#copy-path:not(.is-done)", timeout=4000)
        self.assertEqual(self.page.eval_on_selector("#copy-path", "e => e.innerHTML"), idle)
        self.assertEqual(
            self.page.eval_on_selector("#copy-path", "e => getComputedStyle(e).color"), idle_color)


class IconFamily(unittest.TestCase):
    """页面上不许有手画的图标。

    用户的原话：「这个组件你从哪里弄的，找不到的话，去 openwork 那里看看。
    组件都用他们的就可以了，不要手绘，这个记下来」。所以这里不是比数值，
    而是查来源：每一枚图形要么是 <use> 引用页面顶部那组 <symbol>，
    要么是品牌标（brand-svg / 应用图标），不能是自己描的 path。
    """

    @classmethod
    def setUpClass(cls):
        cls.p = sync_playwright().start()
        cls.browser = cls.p.chromium.launch()

    @classmethod
    def tearDownClass(cls):
        cls.browser.close()
        cls.p.stop()

    def setUp(self):
        self.page = self.browser.new_page(viewport={"width": 1280, "height": 900})
        self.page.route("**/api/events*", lambda r: r.fulfill(
            status=200, content_type="application/json", body='{"events": []}'))
        self.page.route("**/api/tasks.json*", lambda r: r.fulfill(
            status=200, content_type="application/json", body='{"tasks": []}'))
        self.page.route("https://**/*", lambda r: r.abort())
        self.page.goto(PAGE.as_uri())
        self.page.wait_for_selector("#rail-inbox", timeout=8000)

    def tearDown(self):
        self.page.close()

    def test_every_icon_comes_from_the_shared_sprite(self):
        report = self.page.evaluate("""() => {
            const out = {handDrawn: [], missing: [], spriteSymbols: 0};
            document.querySelectorAll('symbol[id^="i-"]').forEach(() => out.spriteSymbols++);
            document.querySelectorAll('svg').forEach(svg => {
                if (svg.closest('symbol')) return;                 // 母版本身
                if (svg.parentElement && svg.parentElement.tagName.toLowerCase() === 'symbol') return;
                if (svg.classList.contains('brand-svg')) return;   // 第三方品牌标
                const use = svg.querySelector('use');
                if (!use) {
                    const w = svg.getBoundingClientRect().width;
                    if (w > 0) out.handDrawn.push(svg.outerHTML.slice(0, 90));
                    return;
                }
                const href = use.getAttribute('href') || use.getAttribute('xlink:href') || '';
                if (href.startsWith('#i-') && !document.querySelector(href)) out.missing.push(href);
            });
            return out;
        }""")
        self.assertGreater(report["spriteSymbols"], 20, "母版应该都内联在页面里")
        self.assertEqual(report["missing"], [], "引用了不存在的母版")
        self.assertEqual(report["handDrawn"], [], "又出现手画的图标了")

    def test_one_stroke_weight_across_the_page(self):
        """同一套母版，描边就该是同一个数值；唯一的例外是那个 64px 的地球。"""
        weights = self.page.evaluate("""() => {
            const w = {};
            document.querySelectorAll('symbol[id^="i-"]').forEach(sym => {
                const k = sym.getAttribute('stroke-width');
                w[k] = (w[k] || 0) + 1;
            });
            return w;
        }""")
        self.assertIn("2", weights)
        self.assertEqual([k for k in weights if k != "2"], ["1.3"], weights)

    def test_icons_share_one_size(self):
        """可点按钮上的图标统一 16px，13px 留给跟小字并排的图标。"""
        sizes = self.page.evaluate("""() => {
            const s = {};
            document.querySelectorAll('use').forEach(u => {
                const r = u.ownerSVGElement.getBoundingClientRect();
                if (!r.width) return;
                const k = Math.round(r.width);
                s[k] = (s[k] || 0) + 1;
            });
            return s;
        }""")
        # JSON 的键都是字符串
        self.assertGreaterEqual(int(sizes.get("16", 0)), 8, sizes)
        self.assertEqual(sorted(int(k) for k in sizes if k != "16"), [13], sizes)


class SidebarCollapse(unittest.TestCase):
    """侧栏收得起、也回得来，而且那个图标收放前后停在同一格。

    用户先报「左边这个收回，点击没反应」——按钮在、样式在，但没接事件，
    连 ⌘B 都在调一个不存在的 setSidebar。后来又说「收起和展开这个图标位置不要变」，
    所以合并成一个按钮，钉在窗口左上角，只翻箭头方向。
    """

    @classmethod
    def setUpClass(cls):
        cls.p = sync_playwright().start()
        cls.browser = cls.p.chromium.launch()

    @classmethod
    def tearDownClass(cls):
        cls.browser.close()
        cls.p.stop()

    def setUp(self):
        self.page = self.browser.new_page(viewport={"width": 1520, "height": 900})
        self.errors = []
        self.page.on("pageerror", lambda e: self.errors.append(str(e)))
        self.page.route("**/api/events*", lambda r: r.fulfill(
            status=200, content_type="application/json", body='{"events": []}'))
        self.page.route("**/api/tasks.json*", lambda r: r.fulfill(
            status=200, content_type="application/json", body='{"tasks": []}'))
        self.page.route("https://**/*", lambda r: r.abort())
        self.page.goto(PAGE.as_uri())
        self.page.wait_for_selector(".main-head", timeout=8000)

    def tearDown(self):
        self.assertEqual(self.errors, [])
        self.page.close()

    def _collapsed(self):
        return self.page.eval_on_selector("#window", "e => e.classList.contains('sidebar-collapsed')")

    def test_rail_is_transparent(self):
        """侧栏要透出窗口背后的东西，而不是自己铺一层白。"""
        color = self.page.eval_on_selector(".rail","e => getComputedStyle(e).backgroundColor")
        self.assertTrue(color.startswith("rgba("),color)
        self.assertAlmostEqual(float(color.rstrip(")").split(",")[-1]),0.78,delta=0.01)

    def test_single_sidebar_toggle_button(self):
        """现版保留可点击入口，也支持 ⌘B。"""
        self.assertEqual(self.page.locator("#toggle-sidebar").count(),1)
        self.page.click("#toggle-sidebar")
        self.assertTrue(self._collapsed())
        self.page.click("#toggle-sidebar")
        self.assertFalse(self._collapsed())
        self.assertIsNone(self.page.query_selector("#main-title"))

    def test_cmd_b_toggles_and_does_not_throw(self):
        self.page.keyboard.press("Meta+b")
        self.page.wait_for_timeout(300)
        self.assertTrue(self._collapsed(), "⌘B 应该能收起侧栏")
        self.assertTrue(self.page.eval_on_selector(".rail", """e=>e.clientWidth===0 &&
            getComputedStyle(e).opacity==='0' && getComputedStyle(e).pointerEvents==='none'"""))
        self.page.keyboard.press("Meta+b")
        self.page.wait_for_timeout(300)
        self.assertFalse(self._collapsed())
        self.assertNotEqual(self.page.eval_on_selector(".rail", "e => getComputedStyle(e).display"), "none")
        self.assertEqual(self.errors, [])

    def test_empty_state_title_is_light_gray(self):
        """空态那行 Final Agent 是占位，得比说明文字还淡，不能黑压压抢戏。"""
        page = self.browser.new_page(viewport={"width": 1440, "height": 900})
        page.route("**/api/events*", lambda r: r.fulfill(
            status=200, content_type="application/json", body='{"events": []}'))
        page.route("**/api/tasks.json*", lambda r: r.fulfill(
            status=200, content_type="application/json", body='{"tasks": []}'))
        page.route("https://**/*", lambda r: r.abort())
        page.goto(PAGE.as_uri())
        page.wait_for_selector(".le-title", timeout=8000)
        title = page.eval_on_selector(".le-title", "e => getComputedStyle(e).color")
        sub = page.eval_on_selector(".le-sub", "e => getComputedStyle(e).color")
        lum = lambda c: [int(v) for v in c[c.index("(") + 1:c.index(")")].split(",")[:3]]
        self.assertGreater(sum(lum(title)), sum(lum(sub)), "标题应该比说明文字更淡")
        page.close()

    def test_header_left_is_empty(self):
        """主区顶栏左侧只保留图标按钮。"""
        self.assertIsNone(self.page.query_selector("#main-title"))
        self.assertIsNone(self.page.query_selector("#main-context"))
        self.assertEqual(self.page.inner_text("#toggle-sidebar").strip(), "")
        head_text = self.page.inner_text(".main-head").strip()
        self.assertNotIn("Final Agent", head_text, "顶栏不该再显示 Final Agent")
        self.assertNotIn("本地", head_text)

    def test_one_icon_family_on_panel_buttons(self):
        """右侧面板开关引用 lucide-static 母版，冗余的 #collapse-panel 已移除。"""
        self.assertIsNone(self.page.query_selector("#collapse-panel"))
        header = self.page.eval_on_selector("#toggle-panel", """e => {
            const svg = e.querySelector('svg');
            const use = svg.querySelector('use');
            const href = use.getAttribute('href') || use.getAttribute('xlink:href');
            const sym = document.querySelector(href);
            return { href: href, viewBox: svg.getAttribute('viewBox'),
                     symViewBox: sym && sym.getAttribute('viewBox'),
                     symStroke: sym && sym.getAttribute('stroke-width'),
                     parts: [...sym.children].map(c => c.getAttribute('d') || 'rect') };
        }""")
        self.assertTrue(header["href"].startswith("#i-panel-"), header["href"])
        self.assertEqual(header["viewBox"], "0 0 24 24")
        self.assertEqual(header["symViewBox"], "0 0 24 24")
        self.assertEqual(header["symStroke"], "2")
        self.assertEqual(header["parts"][0], "rect")
        self.assertEqual(header["parts"][1], "M15 3v18")


class PendingOrderDedupe(unittest.TestCase):
    """Fix 1 回归：请求身份贯穿 typing/ack/stream/final；乐观 user + 去重 echo；
    顺序正确；失败发送收尾；无关旧 worker delivery 不清掉新问题的 pending。"""

    @classmethod
    def setUpClass(cls):
        cls.p = sync_playwright().start()
        cls.browser = cls.p.chromium.launch()

    @classmethod
    def tearDownClass(cls):
        cls.browser.close()
        cls.p.stop()

    def setUp(self):
        self.page = self.browser.new_page(viewport={"width": 1280, "height": 860})
        self.errors = []
        self.page.on("pageerror", lambda e: self.errors.append(str(e)))
        self.events = []          # server-style event log (we push into it)
        self.seq = 0
        self.sent = []            # captured /api/send bodies
        self.fail_send = False
        self.page.route("**/api/events*", self._events)
        self.page.route("**/api/tasks.json*", lambda r: r.fulfill(
            status=200, content_type="application/json", body='{"tasks": []}'))
        self.page.route("**/api/cmd*", lambda r: r.fulfill(
            status=200, content_type="application/json", body="{}"))
        self.page.route("**/api/send*", self._send)
        self.page.route("https://**/*", lambda r: r.abort())
        self.page.goto(PAGE.as_uri())
        self.page.wait_for_selector(".thread")

    def tearDown(self):
        self.assertEqual(self.errors, [])
        self.page.close()

    def _events(self, route):
        # 只回 seq > since 的增量；route 已经包含全部，前端会过滤
        route.fulfill(status=200, content_type="application/json",
                      body=json.dumps({"events": self.events}, ensure_ascii=False))

    def push(self, kind, **kw):
        self.seq += 1
        e = {"seq": self.seq, "kind": kind}
        e.update(kw)
        self.events.append(e)

    def _send(self, route):
        body = json.loads(route.request.post_data or "{}")
        self.sent.append(body)
        if self.fail_send:
            route.fulfill(status=500, content_type="application/json", body='{"ok": false}')
            return
        route.fulfill(status=200, content_type="application/json",
                      body=json.dumps({"ok": True, "request_id": body.get("request_id")}))

    def order(self):
        return self.page.evaluate("""() =>
          [...document.querySelector('.thread').children].map(el => {
            const cls = el.className || '';
            return { cls, text: (el.textContent || '').slice(0, 24) };
          })""")

    def submit(self, text):
        self.page.fill(".composer-box textarea", text)
        self.page.click(".send")

    def test_four_tiers_shared_by_composer_settings_and_send(self):
        page = self.page
        models = dict(fast="DeepSeek-V4-Flash", standard="DeepSeek-V4.1-Flash",
                      pro="DeepSeek-V4-Pro", flagship="Kimi-K2.7-Code")
        self.assertEqual(page.evaluate("window.__faTierState()"),
                         dict(tier_preference="auto", tier_models=models))
        page.click("#tier-btn")
        self.assertEqual(page.locator("#tier-menu [data-tier]").evaluate_all(
            "opts => opts.map(o => o.dataset.tier)"), ["auto", *models])
        for tier, model in models.items():
            option = page.locator(f'#tier-menu [data-tier="{tier}"]')
            self.assertEqual(option.locator(".tier-opt-name").get_attribute("data-model"), model)
            self.assertEqual(option.get_attribute("title").split("/")[-1], model)
            self.assertIn(model, option.get_attribute("aria-label"))
        page.click('[data-tier="flagship"]')
        page.click("#open-settings")
        page.click(".snav[data-page=tiers]")
        self.assertEqual(page.locator(".tc-lv").all_text_contents(), ["L1", "L2", "L3", "L4"])
        self.assertEqual(page.locator(".tier-card.is-active").get_attribute("data-tier-card"), "flagship")
        self.assertEqual(page.locator(".tier-card .fa-dd-val").all_text_contents(), list(models.values()))
        # Changing the L4 model must not switch to another card or change L3.
        dropdown = page.locator('[data-tier-model="flagship"]')
        dropdown.locator(".fa-dd-btn").click()
        dropdown.locator('.fa-dd-opt[title="zai-org/GLM-5.3-Flash"]').click()
        models["flagship"] = "zai-org/GLM-5.3-Flash"
        page.reload()
        self.assertEqual(page.locator("#tier-btn-label").inner_text(), "旗舰")
        self.assertEqual(page.locator('#tier-menu [data-tier="flagship"]').get_attribute("title"),
                         models["flagship"])
        with page.expect_response("**/api/send"):
            self.submit("请检查这次重构的兼容性")
        sent, = self.sent
        self.assertEqual(sent["tier_preference"], "flagship")
        self.assertEqual(sent["tier_models"], models)

    def test_legacy_bindings_preserve_custom_and_fixed_models(self):
        for mode, old_pro, expected in (
            ("auto", "Kimi-K2.7-Code", "DeepSeek-V4-Pro"),
            ("auto", "moonshotai/Kimi-K2.7-Code", "DeepSeek-V4-Pro"),
            ("auto", "other/Kimi-K2.7-Code", "other/Kimi-K2.7-Code"),
            ("pro", "Kimi-K2.7-Code", "Kimi-K2.7-Code"),
        ):
            with self.subTest(mode=mode, old_pro=old_pro):
                self.page.evaluate("""([mode, pro]) => {
                    localStorage.setItem('fa.tierModels.v1', JSON.stringify({
                        fast:'test/small', standard:'test/medium', pro
                    }));
                    localStorage.setItem('fa.selectedTier.v1', mode);
                }""", [mode, old_pro])
                self.page.reload()
                self.assertEqual(self.page.evaluate("window.__faTierState()"),
                                 dict(tier_preference=mode, tier_models=dict(
                                     fast="test/small", standard="test/medium", pro=expected,
                                     flagship="Kimi-K2.7-Code")))

    def test_flagship_receipt_in_chat_sidebar_and_board(self):
        task = dict(id="task-0001", text="深度审查", runtime="pi", state="completed",
                    round=0, tier="flagship", model="demo/four", actual_model="demo/four")
        self.page.route("**/api/tasks.json*", lambda r: r.fulfill(json={"tasks": [task]}))
        self.push("delivery", text=json.dumps(dict(
            task_id=task["id"], ok=True, round=0, text="审查完毕", execution=task)))
        self.assertEqual(self.page.locator(".delivery-model").inner_text(timeout=5000), "L4 four")
        self.assertEqual(self.page.locator(".task-tier").inner_text(timeout=5000), "L4")
        self.page.click(".view-tab[data-view=board]")
        self.assertEqual(self.page.locator(".b-tier-pill").inner_text(timeout=5000), "L4")

    def test_regenerate_targets_current_round_and_keeps_model_history(self):
        # The task list can lag behind the delivery until the next poll.
        task = dict(id="task-0001", text="检索测试日志", runtime="pi", source_type="manual",
                    state="running", round=0, tier="fast", model="demo/one", request_ids=["r1"])
        self.page.route("**/api/tasks.json*", lambda r: r.fulfill(json={"tasks": [task]}))

        def finish(request_id, reason):
            self.push("user", text=task["text"], request_id=request_id)
            self.push("delivery", text=json.dumps(dict(
                task_id=task["id"], ok=True, round=task["round"], text="测试答复",
                request_ids=[request_id], verification=dict(verdict="verified", goal="evidence"),
                execution=dict(runtime="pi", tier=task["tier"], model=task["model"],
                               actual_model=task["model"], routing_reason=reason))))

        finish("r1", "按难度选档")
        self.page.locator(".router-delivery .resume-action").wait_for(timeout=5000)
        task.update(state="completed", actual_model="demo/one")
        redo = self.page.locator('.router-actions [aria-label="重新生成"]')
        with self.page.expect_response("**/api/send"):
            redo.click(timeout=5000)
        sent, = self.sent
        self.assertEqual(sent["text"], task["text"])
        self.assertEqual(sent["task_id"], task["id"])
        self.assertEqual(sent["explicit_control"], "redo")
        self.assertEqual(sent["expected_round"], 0)
        self.assertEqual(sent["tier_preference"], "auto")
        self.assertEqual(set(sent["tier_models"]), {"fast", "standard", "pro", "flagship"})
        task.update(round=1, tier="standard", model="demo/two", actual_model="demo/two",
                    routing_reason="纠错升档", request_ids=[sent["request_id"]])
        finish(sent["request_id"], "纠错升档")
        redo.wait_for(state="detached", timeout=5000)
        models = self.page.locator(".delivery-model")
        models.nth(1).wait_for(timeout=5000)
        self.assertEqual(models.all_text_contents(), ["L1 one", "L2 two"])
        self.assertIn("按难度选档", models.first.get_attribute("title"))
        self.assertIn("纠错升档", models.last.get_attribute("title"))
        self.page.click("#task-list .task")
        detail = self.page.locator(".task-detail-meta [title]").filter(has_text="L2 · demo/two")
        detail.wait_for(timeout=5000)
        self.assertIn("纠错升档", detail.get_attribute("title"))

    def test_native_model_has_no_fabricated_tier(self):
        task = dict(id="task-0001", text="执行器自行选择", runtime="pi", state="completed",
                    round=0, tier="standard", model="", actual_model="native",
                    routing_mode="runtime_default", routing_reason="执行器默认模型")
        self.page.route("**/api/tasks.json*", lambda r: r.fulfill(json={"tasks": [task]}))
        self.push("delivery", text=json.dumps(dict(
            task_id=task["id"], ok=True, round=0, text="本机结果",
            execution=dict(runtime="pi", tier="standard", actual_model="native"))))
        self.assertEqual(self.page.locator(".delivery-model").inner_text(timeout=5000), "native")
        self.page.locator("#task-list .task").wait_for(timeout=5000)
        self.assertEqual(self.page.locator(".task-tier").count(), 0)
        self.page.click(".view-tab[data-view=board]")
        self.page.locator(".b-card").wait_for(timeout=5000)
        self.assertEqual(self.page.locator(".b-tier-pill").count(), 0)

    def test_router_only_retry_does_not_target_a_worker(self):
        self.push("user", text="解释一下", request_id="q1")
        self.push("router", text="解释如下", request_id="q1")
        with self.page.expect_response("**/api/send"):
            self.page.locator('.router-actions [aria-label="重新生成"]').click(timeout=5000)
        sent, = self.sent
        self.assertEqual(sent["text"], "解释一下")
        self.assertNotIn("task_id", sent)
        self.assertNotIn("explicit_control", sent)

    def test_typing_below_user_dedupe_pending_keyed(self):
        self.submit("新的问题A")
        self.page.wait_for_selector(".msg-user", timeout=5000)
        # 乐观 user 已渲染一次；typing 在它之后，不在上面
        self.page.wait_for_selector(".live-typing", timeout=5000)
        order = self.order()
        cls = [o["cls"] for o in order]
        self.assertEqual(sum("msg-user" in c for c in cls), 1, order)
        self.assertIn("live-typing", cls[-1], order)
        self.assertGreater(cls.index("live-typing"), [i for i, c in enumerate(cls) if "msg-user" in c][0], order)
        # 请求身份传给后端
        rid = self.sent[0].get("request_id")
        self.assertTrue(rid, self.sent)
        # 服务端 authoritative user echo（同 request_id）→ 不重复
        self.push("user", text="新的问题A", request_id=rid, id=rid, message_id=rid)
        self.page.wait_for_selector('.msg-user[data-authoritative="1"]', timeout=5000)
        self.assertEqual(self.page.locator(".msg-user").count(), 1, self.order())
        self.assertTrue(self.page.locator(".msg-user").first.get_attribute("data-authoritative"), )
        self.assertEqual(self.page.locator(".live-typing").count(), 1)
        self.assertTrue(self.page.evaluate("""() => [...document.querySelectorAll('.msg-user')].every(
            u=>u.nextElementSibling.matches('.live-typing') &&
               u.nextElementSibling.dataset.requestId===u.dataset.requestId)"""))
        cls = [o["cls"] for o in self.order()]
        self.assertIn("live-typing", cls[-1], self.order())
        # 无关的旧 worker delivery（不同 request_id / task）不清掉 pending
        self.push("delivery", **{"text": json.dumps(
            {"task_id": "task-0000", "ok": True, "round": 0, "source": "model",
             "text": "old worker done", "artifacts": [], "request_id": "old-req"}, ensure_ascii=False)})
        self.page.get_by_text("old worker done", exact=False).first.wait_for(state="attached", timeout=5000)
        self.assertTrue(self.page.locator(".live-typing").count() == 1, "无关旧 worker 交付不该清掉 pending")
        self.assertTrue(any("old worker done" in o["text"] for o in self.order()))
        self.assertEqual(self.page.locator(".msg-user").count(), 1, self.order())
        # 旧交付到达后仍应保留原请求的占位。匹配的交付可能在下一次轮询立即到达。
        self.assertEqual(self.page.locator(".live-typing").count(), 1)
        self.assertEqual(self.page.locator(".msg-user").first.get_attribute("data-request-id"), rid)
        self.assertEqual(self.page.locator(".live-typing").get_attribute("data-request-id"), rid)
        # 匹配请求身份的 final → 收尾 pending
        self.push("delivery", **{"text": json.dumps(
            {"task_id": "task-0001", "ok": True, "round": 0, "source": "model",
             "text": "这是答复", "artifacts": [], "request_id": rid, "parent_id": rid}, ensure_ascii=False)})
        self.page.locator(".router-delivery").filter(has_text="这是答复").first.wait_for(timeout=5000)
        self.page.wait_for_function("() => document.querySelector('.live-typing') === null", timeout=5000)
        self.assertEqual(self.page.locator(".router-delivery").count(), 2)
        self.push("ack",text="收到",request_id=rid)
        self.page.wait_for_function("() => document.querySelector('.live-typing') === null", timeout=5000)
        order = self.order()
        idx_user = [i for i, o in enumerate(order) if "msg-user" in o["cls"]][0]
        idx_del = [i for i, o in enumerate(order) if "router-delivery" in o["cls"]][-1]
        self.assertGreater(idx_del, idx_user, order)
        self.assertEqual(self.page.locator(".msg-user").count(), 1, order)

    def test_concurrent_submissions_keep_order_and_typing_last(self):
        self.submit("第一个问题")
        self.page.wait_for_selector(".msg-user", timeout=5000)
        self.submit("第二个问题")
        self.page.wait_for_function("() => document.querySelectorAll('.msg-user').length === 2", timeout=5000)
        texts = self.page.locator(".msg-user").all_inner_texts()
        self.assertEqual(texts, ["第一个问题", "第二个问题"], texts)
        cls = [o["cls"] for o in self.order()]
        self.assertIn("live-typing", cls[-1], self.order())   # typing 永远最末
        # 旧 worker 的无关交付不把 typing 从末尾/ pending 抢走
        self.push("delivery", **{"text": json.dumps(
            {"task_id": "task-9999", "ok": True, "round": 0, "source": "model",
             "text": "无关旧交付", "artifacts": [], "request_id": "unrelated"}, ensure_ascii=False)})
        self.page.wait_for_timeout(900)
        self.assertEqual(self.page.locator(".live-typing").count(),2)
        self.assertTrue(self.page.evaluate("""() => [...document.querySelectorAll('.msg-user')].every(
            u=>u.nextElementSibling.matches('.live-typing') &&
               u.nextElementSibling.dataset.requestId===u.dataset.requestId)"""))
        self.assertEqual(self.page.locator(".msg-user").all_inner_texts(), ["第一个问题", "第二个问题"])

    def test_replay_does_not_duplicate(self):
        self.submit("重放这个问题")
        self.page.wait_for_selector(".msg-user", timeout=5000)
        rid = self.sent[0].get("request_id")
        self.push("user", text="重放这个问题", request_id=rid, id=rid, message_id=rid)
        self.push("ack", text="收到", request_id=rid)
        self.push("delivery", **{"text": json.dumps(
            {"task_id": "task-0001", "ok": True, "round": 0, "source": "model",
             "text": "答复", "artifacts": [], "request_id": rid}, ensure_ascii=False)})
        self.page.wait_for_selector(".router-delivery", timeout=5000)
        self.page.wait_for_timeout(900)
        before = self.order()
        # 同一批事件再收一次（replay）：不重复 user / delivery
        for e in list(self.events):
            self.seq += 1
            dup = dict(e); dup["seq"] = self.seq; self.events.append(dup)
        self.page.wait_for_timeout(1000)
        after = self.order()
        self.assertEqual(self.page.locator(".msg-user").count(), 1, after)
        self.assertEqual(self.page.locator(".router-delivery").count(), 1, after)

    def test_failed_send_cleans_up_and_keeps_order(self):
        self.submit("正常一条")
        self.page.wait_for_selector(".msg-user", timeout=5000)
        n_before = self.page.locator(".msg-user").count()
        self.fail_send = True
        self.submit("这条会失败")
        self.page.wait_for_selector(".event-line", timeout=5000)
        # 只撤销失败请求的占位，前一条仍在等待回复。
        self.assertEqual(self.page.locator(".live-typing").count(),1)
        rid = self.page.locator(".msg-user").first.get_attribute("data-request-id")
        self.assertEqual(self.page.locator(".live-typing").get_attribute("data-request-id"),rid)
        self.push("ack",text="收到",request_id=rid)
        self.page.wait_for_function("() => document.querySelector('.live-typing') === null", timeout=5000)
        # 失败的乐观消息被移除，其余顺序不动；话还给输入框
        self.assertEqual(self.page.locator(".msg-user").count(), n_before, self.order())
        self.assertEqual(self.page.locator(".msg-user").all_inner_texts(), ["正常一条"])
        self.assertEqual(self.page.input_value(".composer-box textarea"), "这条会失败")
        self.assertIn("发送失败", self.page.inner_text(".thread"))


# Mocked local Pi（不联网、不调模型）：在任务工作区里造一个 root 文件 + 一个嵌套输出目录里的 CSV；
# 不碰预先放好的 stale.csv。产物来自真实文件系统对比，不是从模型正文猜。


# Mocked local Pi（不联网、不调模型）：在任务工作区里造一个 root 文件 + 一个嵌套输出目录里的 CSV；
# 不碰预先放好的 stale.csv。产物来自真实文件系统对比，不是从模型正文猜。
MOCK_PI_ARTIFACTS = """#!{python}
import os, sys
args = sys.argv[1:]
text = " ".join(args[args.index("--") + 1:]) if "--" in args else ""
os.makedirs(os.path.join("nested", "out"), exist_ok=True)
with open(os.path.join("nested", "out", "data.csv"), "w", encoding="utf-8") as fh:
    fh.write("col1,col2\\n1,2\\n")
with open("root-result.txt", "w", encoding="utf-8") as fh:
    fh.write("root output\\n")
# 故意不碰 stale.csv
print("created nested/out/data.csv and root-result.txt; prose claims generated csv", flush=True)
"""


class PerRunArtifacts(unittest.TestCase):
    """Fix 2 回归：本轮权威产物清单（per-run manifest）。

    mocked local Pi 造 root 文件 + 嵌套 CSV，预先放的 stale 文件排除；
    delivery 带精确 task_id/round + 结构化 artifacts；REST preview 可读嵌套相对路径；
    路径被限制在 task workspace 内、不穿 symlink；repeat round 不串轮、不重复交付。
    """

    @classmethod
    def setUpClass(cls):
        cls.tmp = tempfile.TemporaryDirectory()
        cls.fake = Path(cls.tmp.name) / "mock_pi.py"
        cls.fake.write_text(MOCK_PI_ARTIFACTS.format(python=sys.executable), encoding="utf-8")
        os.chmod(cls.fake, 0o700)
        cls.port = free_port()
        env = dict(os.environ)
        env.pop("FA_ROUTER_API_KEY", None)
        env["FA_OUT_DIR"] = str(Path(cls.tmp.name) / "out")
        ws = Path(env["FA_OUT_DIR"]) / "task-0001"
        ws.mkdir(parents=True, exist_ok=True)
        stale = ws / "stale.csv"
        stale.write_text("old,data\n", encoding="utf-8")
        old = time.time() - 3600
        os.utime(stale, (old, old))
        cls.stale_path = stale
        cls.env_out = env["FA_OUT_DIR"]
        cls.proc = subprocess.Popen(
            [sys.executable, str(ENGINE / "server.py"), "--port", str(cls.port),
             "--cli", str(cls.fake)],
            cwd=str(ENGINE), env=env,
            stdout=subprocess.PIPE, stderr=subprocess.STDOUT, text=True)
        deadline = time.time() + 10
        while time.time() < deadline:
            try:
                http_json(f"http://127.0.0.1:{cls.port}/api/tasks", timeout=1)
                return
            except Exception:
                time.sleep(0.1)
        raise RuntimeError("server did not start")

    @classmethod
    def tearDownClass(cls):
        cls.proc.terminate()
        try:
            cls.proc.wait(timeout=10)
        except subprocess.TimeoutExpired:
            cls.proc.kill()
            cls.proc.wait(timeout=5)
        finally:
            cls.proc.stdout.close()
        cls.tmp.cleanup()

    def events(self):
        return http_json(f"http://127.0.0.1:{self.port}/api/events?since=0")["events"]

    def tasks(self):
        return sorted(http_json(f"http://127.0.0.1:{self.port}/api/tasks.json")["tasks"],
                      key=lambda t: t["id"])

    def deliveries(self, task_id):
        return [json.loads(e["text"]) for e in self.events()
                if e["kind"] == "delivery" and json.loads(e["text"])["task_id"] == task_id]

    def send_and_wait(self, text, task_id=None):
        before = {t["id"] for t in self.tasks()}
        previous = len(self.deliveries(task_id)) if task_id else 0
        body = {"text": text}
        if task_id:
            body["task_id"] = task_id
        http_json(f"http://127.0.0.1:{self.port}/api/send", body)
        deadline = time.time() + 25
        while time.time() < deadline:
            for t in self.tasks():
                if (task_id and t["id"] == task_id and t["state"] in ("completed", "failed")) or \
                   (not task_id and t["id"] not in before and t["state"] in ("completed", "failed")):
                    if len(self.deliveries(t["id"])) > previous:
                        return t
            time.sleep(0.15)
        raise AssertionError(f"task never finished: {text}")

    def artifacts_status(self, tid, name):
        url = f"http://127.0.0.1:{self.port}/api/artifacts?task={tid}&name={urllib.parse.quote(name)}"
        try:
            http_json(url); return 200
        except urllib.error.HTTPError as exc:
            return exc.code

    def test_per_run_manifest_and_rest_preview(self):
        task = self.send_and_wait("做一个表")
        tid = task["id"]
        ws = Path(self.env_out) / tid
        self.assertTrue((ws / "nested" / "out" / "data.csv").is_file())
        self.assertTrue((ws / "root-result.txt").is_file())

        dels = self.deliveries(tid)
        self.assertEqual(len(dels), 1, dels)
        d = dels[0]
        self.assertEqual(d["task_id"], tid)
        self.assertEqual(d["round"], 0)
        self.assertTrue(d["ok"])
        names = sorted(a["name"] for a in d["artifacts"])
        self.assertEqual(names, ["nested/out/data.csv", "root-result.txt"], names)
        self.assertNotIn("stale.csv", names)
        for a in d["artifacts"]:
            self.assertEqual(a["task_id"], tid)
            self.assertEqual(a["round"], 0)
            self.assertTrue(a["revision"])
            self.assertNotIn("..", a["name"])
            self.assertFalse(os.path.isabs(a["name"]))
            self.assertNotIn("sessions", a["name"].split("/"))
        nested = next(a for a in d["artifacts"] if a["name"] == "nested/out/data.csv")
        self.assertEqual(nested["kind"], "text")

        prev = http_json(f"http://127.0.0.1:{self.port}/api/artifacts?task={tid}&name=nested/out/data.csv")
        self.assertIn("col1,col2", prev["text"])
        self.assertEqual(prev["name"], "nested/out/data.csv")
        prev_root = http_json(f"http://127.0.0.1:{self.port}/api/artifacts?task={tid}&name=root-result.txt")
        self.assertIn("root output", prev_root["text"])

        for bad in ["../secret", "../../etc/passwd", "/etc/passwd", "nested/../../etc/passwd",
                    "..", ".", "", "sessions/fa-" + tid, ".hidden", "nested/.hidden",
                    "root-result.txt/../root-result.txt"]:
            self.assertEqual(self.artifacts_status(tid, bad), 404, bad)

    def test_symlink_paths_rejected(self):
        task = self.send_and_wait("做一个表")
        tid = task["id"]
        ws = Path(self.env_out) / tid
        outside = Path(self.tmp.name) / "outside-secret.txt"
        outside.write_text("secret\n", encoding="utf-8")
        link_out = ws / "link-out.txt"
        link_in = ws / "nested" / "link-in.csv"
        try:
            os.symlink(str(outside), link_out)
            os.symlink(str(ws / "root-result.txt"), link_in)
        except OSError:
            self.skipTest("symlink not supported")
        self.assertEqual(self.artifacts_status(tid, "link-out.txt"), 404)
        self.assertEqual(self.artifacts_status(tid, "nested/link-in.csv"), 404)
        self.send_and_wait("再做一次", task_id=tid)
        names = [a["name"] for a in self.deliveries(tid)[-1]["artifacts"]]
        self.assertNotIn("link-out.txt", names)
        self.assertNotIn("nested/link-in.csv", names)

    def test_repeat_round_separate_per_round_manifests_no_misattribution(self):
        task = self.send_and_wait("第一轮")
        tid = task["id"]
        rounds = self.deliveries(tid)
        self.assertEqual(rounds[0]["round"], 0)
        r0_names = sorted(a["name"] for a in rounds[0]["artifacts"])
        self.send_and_wait("第二轮补充", task_id=tid)
        dels = self.deliveries(tid)
        self.assertEqual([d["round"] for d in dels], [0, 1], [d["round"] for d in dels])
        self.assertEqual(len(dels), 2)
        for d in dels:
            self.assertEqual(d["task_id"], tid)
            for a in d["artifacts"]:
                self.assertEqual(a["round"], d["round"])
        self.assertEqual(sorted(a["name"] for a in dels[0]["artifacts"]), r0_names)
        keys = [(d["task_id"], d["round"], d.get("request_id") or "") for d in dels]
        self.assertEqual(len(keys), len(set(keys)))
        t = next(x for x in self.tasks() if x["id"] == tid)
        self.assertTrue(all(a["name"] in ("nested/out/data.csv", "root-result.txt") for a in t["artifacts"]), t["artifacts"])


if __name__ == "__main__":
    unittest.main()
