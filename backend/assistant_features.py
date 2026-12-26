"""Assistant-layer features for Final Agent:
1. Inbox smart triage & priority classification (high / normal / noise)
2. Concise ready-to-paste reply draft synthesis for delivered tasks
3. Proactive daily/on-demand workbench digest (晨报 / 工作面简报)
4. Safe read-only Git Diff inspection for task workspaces
"""
from __future__ import annotations

from assistant_desk import attention
from local_inbox_source import message_time_seconds
import datetime as _dt
import json
import os
import re
import subprocess
import time
from pathlib import Path
from typing import Any, Optional

PRIORITY_LABELS = {
    "high": "优先看",
    "normal": "其他消息",
    "noise": "寒暄和回执",
}

# Only a complete, unambiguous courtesy message is eligible for batch dismissal.
_COURTESY = re.compile(
    r"(?:收到|好的|好滴|好哒|嗯嗯|谢谢(?:大家)?|多谢|感谢|辛苦(?:了)?|明白|了解|👍|👌|早上好|[oO][kK])"
    r"(?:[，,、\s]*(?:收到|好的|谢谢(?:大家)?|多谢|辛苦(?:了)?|👍|👌))*[！!。.~～\s]*"
)
_INCIDENT = re.compile(
    r"(?:线上|生产(?:环境)?|服务|发布|流水线|构建|部署|支付|登录).{0,12}(?:故障|报错|异常|失败|不可用|中断|告警|超时|挂了)"
    r"|阻塞|卡住|被阻断|无法上线|无法发布|数据丢失|\b(?:P[01]|SEV[- ]?[01]|outage|blocker|CI failed)\b", re.I
)
_DEADLINE = re.compile(
    r"(?:截止|到期|最晚|今天内|下班前|今晚前|尽快|紧急|马上|立刻|急需|"
    r"(?:\d{1,2}[:：]\d{2}|[一二三四五六七八九十\d]{1,3}点|今天|明天|本周)[之以]?前|\burgent\b)", re.I
)
_REQUEST = re.compile(
    r"[?？]|能否|可否|是不是|要不要|吗[。！\s]*$|怎么办|怎么处理|麻烦|帮(?:我|忙|看)|请(?:你|帮|在|于|查|看|发|给|回|处理|跟进|提供|排查)|"
    r"请(?:确认|评审|审批|决定|核对|审核|批准|放行)|(?:确认|评审|审批|处理|反馈|看|排查)(?:一下|下)|需要你|等你|\bplease\b", re.I
)
_DECISION = re.compile(
    r"确认|批准|拍板|审批|决定|签字|同意|评审|审核|放行|合入|能(?:否)?上线|是否上线|\b(?:approve|review)\b", re.I
)
_RESOLVED = re.compile(
    r"(?:已(?:经)?(?:恢复|解决|修复|处理完|解除|回滚|关闭)|不用(?:处理|管|回复)|无需(?:处理|回复|跟进)|"
    r"没有(?:故障|异常|阻塞)|未发生|误报|演练|复盘|示例|\b(?:resolved|postmortem|false alarm)\b)", re.I
)


def priority_text(cand: dict[str, Any]) -> str:
    """Score and preview the same update. The joined thread stays intact for review."""
    if cand.get("source") not in ("github", "enterprise_git"):
        messages = cand.get("messages")
        if isinstance(messages, list) and messages and isinstance(messages[-1], dict):
            return str(messages[-1].get("text") or "").strip()
        if cand.get("snippet"):
            return str(cand["snippet"]).strip()
    return str(cand.get("text") or cand.get("snippet") or cand.get("title") or "").strip()


def classify_candidate_priority(cand: dict[str, Any]) -> dict[str, Any]:
    """Local display hints only. Priority never grants permission to act."""
    def result(level, rank, reason, recommendation=""):
        return {"priority": level, "priorityLabel": PRIORITY_LABELS[level], "priorityRank": rank,
                "priorityReason": reason, "recommendation": recommendation}

    git = cand.get("source") in ("github", "enterprise_git")
    text = priority_text(cand)
    if (not git and not cand.get("mentioned") and not cand.get("attachments") and not cand.get("note")
            and cand.get("messageCount", 1) == 1 and len(cand.get("messages") or []) <= 1
            and len(text) <= 32 and _COURTESY.fullmatch(text)):
        return result("noise", 0, "简短寒暄或回执")

    # Git sources set mentioned=True for every open item. Ignore that flag, URLs
    # and boilerplate fields when deciding whether a review is actually urgent.
    personal = not git and (cand.get("direct") or cand.get("mentioned"))
    text = re.sub(r"https?://\S+", "", text)
    request = _REQUEST.search(text)
    decision = _DECISION.search(text)
    if _RESOLVED.search(text) and not request:
        return result("normal", 1, "状态更新")
    if _INCIDENT.search(text) or (personal and request and re.search(r"故障|报错|异常|失败|告警", text)):
        return result("high", 5, "可能影响运行或交付", "先核实影响范围和当前状态")
    if _DEADLINE.search(text) and (request or decision):
        return result("high", 4, "有时限的请求", "先确认能否按时完成")
    if decision and request and (personal or git):
        return result("high", 4, "有人请求确认", "先核对依据，再给出答复")
    if git:
        title = cand.get("title") or text.partition("\n")[0]
        if re.search(r"\b(?:hotfix|rollback|fix(?:es)? (?:a )?(?:bug|crash))\b|紧急修复|紧急回滚", title, re.I):
            return result("high", 3, "涉及故障修复或回滚", "先检查改动范围和回归结果")
        return result("normal", 2, "协作更新")
    if request or cand.get("note") or cand.get("existingTaskId"):
        return result("normal", 2, "有请求或相关任务")
    return result("normal", 1, "一般动态")


def build_reply_draft(
    *,
    task_text: str,
    result_text: str,
    ok: bool = True,
    verification: Optional[dict[str, Any]] = None,
) -> str:
    """Distill a clean, concise, copy-ready reply draft for IM / PR comments."""
    raw = (result_text or "").strip()
    if not raw:
        return ""
    # Strip markdown code fences & headings for compact IM-friendly paste
    cleaned = re.sub(r"```[\s\S]*?```", "（详见附带改动/报告）", raw)
    cleaned = re.sub(r"^#{1,6}\s*", "", cleaned, flags=re.M)
    lines = [ln.strip(" -•*\t") for ln in cleaned.splitlines() if ln.strip()]
    # Filter out meta lines
    keep = [
        ln for ln in lines
        if not ln.startswith(("【", "Task ", "task-", "✓ ", "✗ "))
    ]
    body = "；".join(keep[:3]) if keep else (lines[0] if lines else raw[:180])
    if len(body) > 220:
        body = body[:217].rstrip("，。；; ") + "…"
    if not ok:
        return f"这边先排查了一轮，目前卡在：{body}，我继续跟进有进展同步你。"
    ver_note = ""
    if verification and verification.get("verdict") == "verified":
        ver_note = "（已本地核验）"
    return f"看过了{ver_note}：{body}"


def _clean_digest_snippet(text: str, limit: int = 58) -> str:
    s = re.sub(r"\s+", " ", (text or "")).strip()
    # Strip leading @me mention boilerplate so the real question stands out
    s = re.sub(r"^(?:@[^\s，,：:]+(?:\([^)]*\))?\s*)+", "", s).strip(" ，,：:")
    if len(s) > limit:
        s = s[: limit - 1].rstrip(" ，,；;。") + "…"
    return s or "（非文本消息）"


def inbox_time_key(candidate: dict[str, Any]) -> tuple[float, str]:
    """Match sidebar and inbox ordering across refreshes, including mixed numeric and Git IDs."""
    when = message_time_seconds(candidate.get("timestamp"), candidate.get("createdAt") or "")
    return when, str(candidate.get("id"))


def inbox_preview(candidates: list[dict[str, Any]]) -> list[dict[str, Any]]:
    """Recent actionable messages only. Keep full text, attachments and notes in the inbox."""
    pending = (c for c in candidates if c.get("status") == "pending" and c["priority"] != "noise")
    rows, seen = [], set()
    for c in sorted(pending, key=inbox_time_key, reverse=True):
        messages = c.get("messages")
        last = messages[-1] if isinstance(messages, list) and messages and isinstance(messages[-1], dict) else {}
        sender = last.get("sender") or c.get("sender") or ""
        raw = priority_text(c) if c["source"] == "local_inbox" else str(c.get("snippet") or c.get("title") or "")
        key = (c["source"], c.get("sessionId") or c.get("groupId") or c["id"], sender, raw)
        if key in seen:
            continue
        seen.add(key)
        # A leading image marker or long link can otherwise consume the whole row.
        text = re.sub(r"https?://[^\s，。！？]+", " ", raw)
        text = re.sub(r"^\s*(?:\[图片\]\s*)+", "", text).strip()
        if not text:
            if "[图片]" in raw:
                text = "[图片]"
            elif raw:
                text = "[链接]"
            else:
                attachments = last.get("attachments") or c.get("attachments") or []
                image = any(isinstance(a, dict) and a.get("type") == "image" for a in attachments)
                text = "[图片]" if image else "[附件]"
        rows.append({
            "id": c["id"], "source": c["source"], "groupName": c.get("groupName") or "",
            "direct": bool(c.get("direct")), "sender": sender,
            **({"senderName": c["senderName"]} if c["source"] in ("feishu", "dingtalk") and c.get("senderName") else {}),
            "relativeTime": c.get("relativeTime") or "", "timeLabel": c.get("timeLabel") or "",
            "snippet": _clean_digest_snippet(text, limit=96),
        })
        if len(rows) == 30:
            break
    return rows


def build_digest(
    *,
    inbox_data: dict[str, Any],
    tasks: list[dict[str, Any]],
    memory_snap: Optional[dict[str, Any]] = None,
) -> dict[str, Any]:
    """Compile a concise Chief-of-Staff workbench briefing (今日工作面简报)."""
    now_str = _dt.datetime.now().strftime("%m-%d %H:%M")
    cands = inbox_data.get("candidates") or []
    pending_cands = [c for c in cands if c.get("status") == "pending"]
    high_cands = [c for c in pending_cands if c.get("priority") == "high"]
    noise_cands = [c for c in pending_cands if c.get("priority") == "noise"]

    active_tasks = [t for t in tasks if not t.get("archived")]
    running_tasks = [t for t in active_tasks if t.get("state") in ("running", "queued")]
    done_tasks = [t for t in active_tasks if t.get("state") == "completed"]
    fail_tasks = [t for t in active_tasks if t.get("state") == "failed"]

    lines = [
        f"### 今日工作面简报 · {now_str}",
        "",
        (
            f"**概览**：待处理消息 **{len(pending_cands)}** 条"
            f"（高优 **{len(high_cands)}**"
            + (f" · 可忽略噪音 **{len(noise_cands)}**" if noise_cands else "")
            + f"）｜活跃任务：进行中 **{len(running_tasks)}** · 已完成 **{len(done_tasks)}**"
            + (f" · 失败 **{len(fail_tasks)}**" if fail_tasks else "")
        ),
    ]

    direct_high = [c for c in high_cands if c.get("direct") or (c.get("groupName") == "私聊")]
    group_high = [c for c in high_cands if c not in direct_high]

    direct_items: list[dict[str, Any]] = []
    group_items: list[dict[str, Any]] = []
    focus_tasks: list[dict[str, Any]] = []

    if direct_high:
        lines.append("")
        lines.append("**私聊直达**")
        for c in direct_high[:3]:
            sender = c.get("sender") or "未知"
            snip = _clean_digest_snippet(c.get("snippet") or c.get("text") or "")
            lines.append(f"- **{sender}**：{snip}")
            direct_items.append({
                "id": str(c.get("id") or ""),
                "sender": sender,
                "source": str(c.get("source") or "local_inbox"),
                "sourceLabel": c.get("sourceLabel") or "本地收件箱",
                "snippet": snip,
                "relativeTime": c.get("relativeTime") or c.get("timeLabel") or "",
            })

    if group_high:
        lines.append("")
        lines.append("**群聊 / 协作提及**")
        for c in group_high[:4]:
            sender = c.get("sender") or "未知"
            grp = c.get("groupName") or c.get("sourceLabel") or ""
            snip = _clean_digest_snippet(c.get("snippet") or c.get("text") or "")
            grp_part = f"（{grp}）" if grp else ""
            lines.append(f"- **{sender}**{grp_part}：{snip}")
            group_items.append({
                "id": str(c.get("id") or ""),
                "sender": sender,
                "groupName": grp,
                "source": str(c.get("source") or "local_inbox"),
                "sourceLabel": c.get("sourceLabel") or "本地收件箱",
                "snippet": snip,
                "relativeTime": c.get("relativeTime") or c.get("timeLabel") or "",
            })

    attention_tasks = [t for t in active_tasks if attention(t)]
    if running_tasks or attention_tasks:
        lines.append("")
        lines.append("**需关注任务**")
        for t in (attention_tasks + running_tasks)[:4]:
            st = str(t.get("state") or "")
            st_label = attention(t) or "运行中"
            title = (t.get("text") or "").strip()
            lines.append(f"- `{t.get('id')}` {st_label} · {title[:48]}")
            focus_tasks.append({
                "id": str(t.get("id") or ""),
                "state": st,
                "stateLabel": st_label,
                "text": title[:80],
                "runtime": str(t.get("runtime") or ""),
            })

    return {
        "generatedAt": time.time(),
        "timeLabel": now_str,
        "highCount": len(high_cands),
        "noiseCount": len(noise_cands),
        "pendingCount": len(pending_cands),
        "runningTasks": len(running_tasks),
        "doneTasks": len(done_tasks),
        "failedTasks": len(fail_tasks),
        "attentionCount": len(attention_tasks),
        "directItems": direct_items,
        "groupItems": group_items,
        "focusTasks": focus_tasks,
        "markdown": "\n".join(lines),
    }


def read_task_git_diff(workspace: str, *, max_chars: int = 32000) -> dict[str, Any]:
    """Read-only git status & diff for the right-panel diff viewer."""
    if not workspace or not os.path.isdir(workspace):
        return {"ok": False, "isGit": False, "stat": "", "diff": "", "files": []}
    try:
        chk = subprocess.run(
            ["git", "-C", workspace, "rev-parse", "--is-inside-work-tree"],
            capture_output=True, text=True, timeout=3,
        )
        if chk.returncode != 0 or chk.stdout.strip() != "true":
            return {"ok": True, "isGit": False, "stat": "", "diff": "", "files": []}
        st = subprocess.run(["git", "-C", workspace, "status", "--porcelain"], capture_output=True, text=True, timeout=3)
        stat = subprocess.run(["git", "-C", workspace, "diff", "--stat"], capture_output=True, text=True, timeout=3)
        diff = subprocess.run(["git", "-C", workspace, "diff"], capture_output=True, text=True, timeout=4)
        files = [ln[3:].strip() for ln in st.stdout.splitlines() if len(ln) >= 4]
        diff_txt = diff.stdout or ""
        truncated = len(diff_txt) > max_chars
        return {
            "ok": True,
            "isGit": True,
            "workspace": workspace,
            "files": files,
            "stat": stat.stdout.strip(),
            "diff": diff_txt[:max_chars],
            "truncated": truncated,
        }
    except Exception as exc:
        return {"ok": False, "isGit": False, "error": str(exc), "stat": "", "diff": "", "files": []}
