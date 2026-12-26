"""Read-only history jobs. A provider may identify a subject, never invent a ref."""
from __future__ import annotations

import http.client
import json
import re
from datetime import datetime
from urllib.parse import urlsplit

import agent_sessions
import branch_recall
import provider_config

KIND = "branch_recall"


def localproxy_topic(text, provider):
    """Send only the current question to the configured local endpoint, no session content."""
    url = urlsplit(provider["baseUrl"])
    if url.scheme != "http" or url.hostname not in ("127.0.0.1", "localhost", "::1"):
        raise ValueError("需要本机代理")
    payload = dict(model=provider["routerModel"], max_tokens=64, temperature=0, stream=False,
                   messages=[dict(role="system", content=(
                       "找出用户要查的项目名或问题关键词。只返回问题中的一个连续原文短语，不含时间、指代词和分支二字。"
                       "无具体主题则返回空字符串。禁止推测分支名。")),
                       dict(role="user", content=text)])
    conn = http.client.HTTPConnection(url.hostname, url.port, timeout=5)
    try:
        conn.request("POST", url.path.rstrip("/") + "/chat/completions", json.dumps(payload).encode(),
                     {"Content-Type": "application/json", "Authorization": "Bearer " + provider["apiKey"]})
        response = conn.getresponse()
        if response.status != 200:
            raise ValueError("代理未返回结果")
        data = json.loads(response.read(65536))
        topic = data["choices"][0]["message"]["content"].strip(' \n"“”')
        model = data.get("model")
        if topic in {"没有", "问题", "那个", "分支", "今天", "昨天", "下午", "上午", "之前"}:
            topic = ""
        return (topic if 2 <= len(topic) <= 50 and topic in text else "",
                model if isinstance(model, str) else "")
    finally:
        conn.close()


def source_url(row):
    return "/session/" + row["agent"] + "/" + row["session_id"]


def verified_sources(rows):
    result = []
    for row in rows:
        if not re.fullmatch(r"[A-Za-z0-9_-]+", row["agent"]) or not re.fullmatch(
                r"[A-Za-z0-9][A-Za-z0-9_.-]*", row["session_id"]):
            continue
        if not row.get("evidence") or not re.fullmatch(r"[\w./@+-]{1,250}", row["branch"]):
            continue
        result.append({**row, "url": source_url(row)})
    return result


def _saved_sources(engine, text):
    """Cover FA workers without a native log reader. Never use relayed Router text."""
    start, end = branch_recall._window(text, None)
    terms = branch_recall._keywords(text)
    for binding in engine.session_index()[:100]:
        task = engine.worker_snapshot(binding["ticket_id"])
        if task.source_type == KIND:
            continue
        first = task.runtime_history[-1]["from_round"] + 1 if task.runtime_history else 0
        for n, report in sorted(task.round_reports.items(), reverse=True):
            stamp = report.get("finished_at")
            if not stamp or not start <= stamp < end or n < first or not report.get("ok"):
                continue
            for branch in branch_recall.reported_branches(report.get("output") or ""):
                subject = report.get("request") or task.text
                if any(term not in f"{subject} {task.workspace} {branch}".casefold() for term in terms):
                    continue
                yield dict(agent=agent_sessions.normalize_agent_id(task.runtime) or task.runtime,
                           agent_name=task.runtime, branch=branch, workspace=task.workspace,
                           session_id=binding["native_id"] or task.session_id, title=subject[:120],
                           timestamp=stamp, evidence=f"FA 第 {n + 1} 轮 · 执行器原文",
                           url="/task-session/" + task.id)


def lookup(text, phase, *, local_only=False, engine=None):
    topic = actual = warning = ""
    provider = None if local_only else provider_config.load_provider_config()
    if provider and provider.get("preset") == "localproxy":
        phase("正在通过 LocalProxy 识别问题关键词")
        try:
            topic, actual = localproxy_topic(text, provider)
        except (OSError, http.client.HTTPException, ValueError, LookupError, AttributeError, TypeError):
            warning = "LocalProxy 未能解析这次提问，已用本机记录检索。"
    phase("正在检索本机会话")
    rows = branch_recall.search(text, limit=50 if topic else 5)
    phase("正在核对分支与会话来源")
    rows = verified_sources(rows)
    if engine is not None:
        seen = {(r["agent"], r["session_id"], r["branch"]) for r in rows}
        for row in _saved_sources(engine, text):
            key = row["agent"], row["session_id"], row["branch"]
            if key not in seen:
                rows.append(row)
                seen.add(key)
    if topic:
        matches = [r for r in rows if topic.casefold() in (r["title"] + " " + r["workspace"] + " " + r["branch"]).casefold()]
        rows = (matches or rows)[:5]
    rows = rows[:5]
    if not rows:
        answer = "在可读取的本机会话里没找到对应的分支记录。请补充项目名、问题关键词或更具体的时间。"
    else:
        lines = []
        for row in rows:
            when = datetime.fromtimestamp(row["timestamp"]).strftime("%m/%d %H:%M")
            label = row.get("agent_name") or row["agent"]
            lines.append(f"`{row['branch']}` · {label} · {when}")
        answer = ("找到一条分支记录。\n\n" + lines[0] if len(lines) == 1 else
                  "找到多条可能相关的记录，请点开来源确认。\n\n" + "\n".join("- " + line for line in lines))
    if warning:
        answer += "\n\n" + warning
    return answer, rows, actual


def task_views(engine):
    bindings = {t["ticket_id"]: t["native_id"] for t in engine.session_index()}
    return [dict(t.view(), native_id=bindings.get(t.id, ""),
                 session_url="/task-session/" + t.id) for t in engine.snapshot()]


def session_html(engine, task_id):
    """Resolve against the persisted binding only. Fall back to labelled FA turns."""
    task = engine.worker_snapshot(task_id)
    binding = next((r for r in engine.session_index(ticket_id=task_id)
                    if r["session_id"] == task.session_id), {})
    native = binding.get("native_id")
    if native and agent_sessions.normalize_agent_id(task.runtime) in ("codex", "claude_code", "pi", "dsh"):
        log = agent_sessions.read_session_log(native, agent=task.runtime, full_view=True)
        if log and log["turns"]:
            return agent_sessions.render_session_html(log)
    turns = []
    start = task.runtime_history[-1]["from_round"] + 1 if task.runtime_history else 0
    for number, report in sorted(task.round_reports.items()):
        if number >= start:
            turns.extend([dict(role="user", text=report.get("request") or task.text),
                          dict(role="assistant", text=report.get("output") or "没有输出")])
    if not turns:
        turns.append(dict(role="user", text=task.text))
    return agent_sessions.render_session_html(dict(
        session_id=task.session_id, agent_name="FA 任务记录 · " + task.runtime,
        cwd=task.workspace, turns=turns, total_turns=len(turns)))
