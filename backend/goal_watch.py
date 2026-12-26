"""Opt-in file delivery supervision. No shell or autonomous replay of interrupted work."""
from __future__ import annotations

import hashlib
import json
import os
import re
import time
import uuid

import artifacts
from engine import COMPLETED, FAILED, INTERRUPTED

NAME = re.compile(r"[\w-]+(?:/[\w-]+)*\.[A-Za-z0-9]{1,12}")
RISK = re.compile(r"发布|推送|上线|部署|外发|发送|转账|付款|删库|删除|合并|\b(push|deploy|delete|publish|send|merge)\b", re.I)


def evidence(t, name, anchor=""):
    path = artifacts.safe_relpath(t.workspace, name)
    if not path:
        return ""
    for r in sorted(t.round_artifacts, reverse=True):
        if artifacts.version_matches(path, name, t.round_artifacts, r):
            try:
                with open(path, "rb", opener=lambda p, flags: os.open(p, flags | os.O_NOFOLLOW)) as f:
                    st = os.fstat(f.fileno())
                    if not 0 < st.st_size <= 32*1024*1024 or not artifacts.version_matches(
                            path, name, t.round_artifacts, r, fd=f.fileno()):
                        return ""
                    content = f.read(32*1024*1024+1)
                    if anchor and anchor.encode() not in content:
                        return ""
                    if name.lower().endswith(".json"):
                        try:
                            json.loads(content)
                        except (ValueError, RecursionError):
                            return ""
                    if not artifacts.version_matches(path, name, t.round_artifacts, r, fd=f.fileno()):
                        return ""
                    return hashlib.sha256(content).hexdigest()
            except OSError:
                return ""
    return ""


def configure(desk, t, body):
    with desk.lock:
        plans = desk.data["plans"]
        if body.get("op") == "pause":
            if t.id in plans:
                plans[t.id].update(active=False, status="已暂停后续轮次")
                desk._save()
            return
        names = list(dict.fromkeys(str(body.get("files") or "").split()))
        anchor = str(body.get("anchor") or "").strip()
        if len(anchor)>100 or "\n" in anchor:
            raise ValueError("验收文字最多 100 字")
        budget = body.get("rounds", 2)
        minutes = body.get("minutes", 30)
        if not (1 <= len(names) <= 8 and all(len(n) <= 120 and NAME.fullmatch(n) for n in names)):
            raise ValueError("请填写 1–8 个相对文件名，以空格分开，不含隐藏目录")
        if type(budget) != int or not 1 <= budget <= 5 or type(minutes) != int or not 1 <= minutes <= 720:
            raise ValueError("限 1–5 轮、1–720 分钟")
        if (t.state not in (COMPLETED, FAILED, INTERRUPTED) or t.archived or t.runtime == "fa"
                or t.appends or not t.workspace or not os.path.isdir(t.workspace) or t.external):
            raise ValueError("请在有本地工作目录且已结束的普通任务上启用")
        if RISK.search(re.sub(r"(?:禁止|不要|不得)(?:推送|部署|外发|发布|上线)", "", t.text)):
            raise ValueError("涉及外部操作或删除，请手动处理")
        plans[t.id] = dict(files=names, anchor=anchor, remaining=budget, deadline=time.time()+60*minutes,
                           runtime=t.runtime, session=t.session_id, workspace=t.workspace,
                           status="检查文件", active=True, expected=t.round, history=[])
        desk._save()


def check_plan(desk, task, ver):
    """Tie the displayed verdict to the requested artifacts even if another file changed."""
    with desk.lock:
        p = desk.data["plans"].get(task.id)
        if (not p or p["expected"] != task.round or task.session_id != p["session"] or
                task.state != COMPLETED or p.get("request") not in task.round_request_ids.get(task.round, [])):
            return
        missing = [n for i,n in enumerate(p["files"]) if not evidence(task,n,p["anchor"] if i==0 else "")]
        if missing:
            detail = "文件或指定内容尚未通过核对：" + "、".join(missing)
            ver.update(verdict="unproven", goal="blocked", label="目标未达成", summary=detail)
            ver.setdefault("checks", []).append(dict(kind="fileGoal",severity="unproven",ok=False,detail=detail))
            if ver.get("supervision"):
                ver["supervision"].update(status="needs_review", summary=detail, reasons=[detail])
        elif ver.get("goal") != "blocked":
            ver.update(verdict="verified", goal="evidence",label="文件已核对",summary="文件版本和指定条件通过，请验收内容")


def advance(desk, engine, tid, launch, *, user=False):
    """Reserve each round before sending. Interruptions and handoffs need explicit approval."""
    with desk.lock:
        p = desk.data["plans"].get(tid)
        if not p or not p["active"]:
            return
        t = engine.worker_snapshot(tid)

        def finish(status):
            p.update(active=False, status=status)
            desk._save()
            return status

        if (t.round != p["expected"] or t.session_id != p["session"] or t.runtime != p["runtime"]
                or t.workspace != p["workspace"] or t.archived or t.appends or
                (not user and (t.state != COMPLETED or t.verdict == "accepted"))):
            return finish("任务状态变化，等待确认")
        if not user and p.get("request") not in t.round_request_ids.get(t.round, []):
            return finish("本轮是用户追加，已暂停自动补做")
        hashes = {n: evidence(t, n, p.get("anchor","") if i == 0 else "")
                  for i,n in enumerate(p["files"])}
        missing = [n for n, value in hashes.items() if not value]
        p["history"].append(dict(round=t.round+1, at=time.time(), hashes=hashes, missing=missing))
        if not missing:
            return finish("文件已核对，请验收内容")
        if p["deadline"] <= time.time() or p["remaining"] <= 0:
            return finish("预算已用完，缺少 " + "、".join(missing))
        if len(p["history"]) >= 3 and all(x["hashes"] == hashes for x in p["history"][-3:]):
            return finish("连续两轮文件无进展，等待确认")
        if not user and any(x.get("severity") == "contradicted" for x in (t.verification or {}).get("checks", [])):
            return finish("核验冲突，请先检查")
        anchor = p.get("anchor", "")
        condition = ("。首个文件 " + p["files"][0] + " 应包含字面文本 " + json.dumps(anchor,ensure_ascii=False)) if anchor else ""
        message = ("请先核对当前工作区，只补齐原任务缺失或未通过检查的本地文件：" + "、".join(missing) + condition
                   + "。沿用原要求，不得重放已完成操作，不得外发、删除、提交、推送或部署。遇到权限或范围问题请停下询问。")
        p["request"] = "watch-" + uuid.uuid4().hex
        p.update(expected=t.round+1, remaining=p["remaining"]-1, status="正在补齐 " + "、".join(missing))
        desk._save()
        if not engine.append(tid, message, request_id=p["request"], expected_idle=(t.round, t.session_id)):
            return finish("任务已变化或 Agent 不可用，等待确认")
        launch(tid)
        return p["status"]


def recover(desk):
    with desk.lock:
        changed = False
        for p in desk.data["plans"].values():
            if p["active"]:
                p.update(active=False, status="重启后已暂停，核对工作区后可继续")
                changed = True
        if changed:
            desk._save()
