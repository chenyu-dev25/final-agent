"""FA notices — dsh app/notices.ts 的 Python 简化版。

dsh 的分流规则（replies/reportRelay）：
    - 普通进度汇报 → 不打扰主会话（progress 无 question 返回 undefined）
    - 有问题要人回答 → 立刻吵醒（worker_attention）
    - 终态（result / blocker / end / answer）→ 吵醒一次（worker_report）

pi 的一次性执行没有中间 progress，所以 MVP 只有终态；规则保留"什么吵醒主会话"
的阀门形状，将来 runtime 有进度事件时补 progress-不吵醒 的分支。
"""
from __future__ import annotations

import re

from adapters import RUNTIME_META
from engine import FAILED, Task

MAX_RESULT_CHARS = 600


def task_accepted(task: Task, runtime: str) -> str:
    """ack：收到即回执（dsh 的 acknowledgement 规则——具体说派给了谁）。"""
    return f"· {task.id} 已接收，派给 {runtime}"


def conversation_ack(runtime: str) -> str:
    """对话里的回执：只说"收到、交给了谁"，不复述用户原话（正文里已经有）。"""
    return f"收到，交给 {runtime} 跑着了，好了我回你。"


def task_running(task: Task) -> str:
    return f"· {task.id} 运行中（第 {task.round} 轮）"


def task_queued(task_id: str, text: str) -> str:
    """追加排队回执（dsh 的 queued）——人是在原任务上接着改，不是新开一条。"""
    preview = text if len(text) <= 40 else text[:37] + "…"
    return f"接着改「{task_id}」：{preview}"


def terminal_report(task: Task) -> str:
    """终态 → 主会话消息（dsh reportRelay → resultRelay）。

    超过 600 字符截断留引用（dsh 的 read: ticket/<id>/result → MVP 里附完整结果的
    查看提示），对齐"上下文当 Cache 管"的思路。
    """
    if task.state == "completed":
        result = task.result.strip() or "(空结果)"
        if len(result) > MAX_RESULT_CHARS:
            shown = result[:MAX_RESULT_CHARS] + "…"
        else:
            shown = result
        shown = shown.replace("\n", " ")
        return f"✓ {task.id} 完成：{shown}"
    reason = task.error.strip() or "未知原因"
    return f"✗ {task.id} 失败：{reason[:200]}"


def visible_reply(value) -> str:
    """Keep only the public answer. Never rewrite the original worker record."""
    text = value.strip() if isinstance(value, str) else ""
    # Some compatible endpoints inline reasoning as a leading tagged block.
    while match := re.match(r"<(think|analysis|reasoning)>", text, re.I):
        end = re.search(r"</" + match[1] + r">", text, re.I)
        if not end:
            return ""
        text = text[end.end():].lstrip()
    return text


def strip_delivery_prefix(text: str) -> str:
    """模型转述常以"任务已完成："开头——交付正文里这层壳是废话，去掉。"""
    cleaned = text.strip()
    for prefix in ("任务已完成", "任务失败", "任务结果", "已完成", "完成", "结果"):
        for sep in ("：", ":"):
            head = prefix + sep
            if cleaned.startswith(head):
                rest = cleaned[len(head):].strip()
                if rest:
                    return rest
    return cleaned


def reject_prompt(reason: str) -> str:
    """驳回不是新任务：同一个 task 起下一轮，带上人给的理由。"""
    why = " ".join(reason.split()) or "结果不符合预期"
    return f"上一轮结果没有通过验收：{why}\n请在原有基础上修正后重做，产物仍放在同一工作区。"


def failure_guidance(task: Task) -> str:
    """Translate known worker failures locally, without re-running or inferring side effects."""
    if task.state != FAILED:
        return ""
    name = RUNTIME_META.get(task.runtime, {}).get("name", "执行器")
    error = re.sub(r"^exit -?\d+:\s*", "", (task.error or "").strip())
    # A manifest is a workspace diff. It proves neither authorship nor completion.
    changed = len(task.round_artifacts.get(task.round, ()))
    if match := re.fullmatch(r"timeout after (\d+)s", error):
        reason = f"{name} 在 {match[1]} 秒后超时，还没有完整结论。"
        next_step = "在原任务里说「继续」，我会让它先核对进度，再补未完成的部分。"
    elif error.startswith(("could not start:", f"{task.runtime} 不可用，")):
        reason = f"{name} 没能启动，本轮没有执行。"
        next_step = "可在「设置 → 运行时」重新检测它。"
    elif error.startswith(f"{name} 认证失败"):
        reason = f"{name} 没有通过身份验证。"
        report = task.round_reports.get(task.round, {})
        next_step = ("先在「设置 → 运行时」重新验证模型接口。" if report.get("provider_host")
                     else f"先确认 {name} 的登录或密钥是否仍然有效。")
    elif error.startswith(f"{name} 需要登录"):
        reason = f"{name} 需要登录。"
        next_step = f"在 {name} 中登录后，可以回来继续原任务。"
    elif error.startswith(f"{name} 访问被拒绝"):
        reason = f"{name} 的请求被拒绝。"
        next_step = "建议先核对当前账号能否使用所选模型。"
    elif error.startswith(f"{name} 请求受限"):
        reason = f"{name} 的模型请求受限。"
        next_step = "建议稍后在原任务里继续，若仍受限再核对服务额度。"
    elif error.startswith((f"{name} 无法连接模型服务", f"{name} 模型服务暂时不可用",
                           "无法连接已验证的模型接口。", "ECONNREFUSED", "upstream_error")):
        reason = f"{name} 暂时连不上模型服务。"
        next_step = "建议等连接恢复后，在原任务里继续。"
    elif error.startswith((f"{name} 本轮没有返回正文", f"{task.runtime} 未返回完成事件")):
        reason = f"{name} 没有返回完整结果。"
        next_step = "建议先核对执行记录，再继续未完成的部分。"
    elif error.startswith((f"{name} 当前模型不可用", f"{name} 没有匹配的模型配置")):
        reason = f"{name} 无法使用这次选择的模型。"
        next_step = "可在「设置 → 运行时」核对该模型的兼容性。"
    elif error.startswith(("API Error:", f"{name} 执行失败，请检查执行器配置")):
        reason = f"{name} 执行失败，暂时无法确认具体原因。"
        next_step = "建议先核对本轮执行记录，再决定是否继续。"
    else:
        return ""
    if changed:
        return reason + f"这期间工作区有 {changed} 个文件发生变化。建议先核对这些文件，避免重复修改。"
    return reason + next_step


def delivery_text(task: Task) -> str:
    """无模型时的交付正文：Router 的口吻，不带任务号、不带 ✓/✗。

    与 terminal_report 的区别：那条是 TUI 里的一行日志，带 id 和标记；
    这条是对话正文——用户看到的应该是"事情做完了/没做成"，而不是一张票。
    """
    if task.state == "completed":
        result = " ".join(visible_reply(task.result).split())
        if not result:
            return "这一轮跑完了，但没有任何输出。"
        if len(result) > MAX_RESULT_CHARS:
            result = result[:MAX_RESULT_CHARS] + "…（完整结果在下面的执行详情里）"
        return result
    if guidance := failure_guidance(task):
        return guidance
    reason = " ".join((task.error or "").split()) or "没有拿到失败原因"
    return f"这次没做成：{reason[:200]}"


def status_view(tasks: list[Task]) -> str:
    """状态快照：全部任务的紧凑票卡（dsh 的 candidate 卡内嵌 tickets 列表的对应物）。"""
    if not tasks:
        return "（还没有任务）"
    return "\n".join(t.card() for t in tasks)


def inspect_view(task: Task) -> str:
    """任务详情（dsh 链式召回 read: ticket/<id>/result 的展开页）。"""
    return task.detail()


def stopped_notice(task_id: str) -> str:
    """停止回执（dsh：a person's stop withdraws——说明不可再追加）。"""
    return f"■ {task_id} 已按你的要求停止。它不能再被追加；需要重做请新派一个任务。"


def append_refused_notice(task_id: str) -> str:
    """追加被拒的响应（停止的任务；与停止回执分开：不同事件不同文案，避免重复感）。"""
    return f"✗ {task_id} 已被你停止，追加被拒绝；需要重做请派一个新任务。"
