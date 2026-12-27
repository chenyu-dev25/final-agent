"""Review FA round reports against local evidence without running any tools."""
from __future__ import annotations

import re
from pathlib import PurePosixPath
from typing import Any, Sequence

from engine import COMPLETED, FAILED, Task

_OUTPUT_NAMES = re.compile(
    r"(?:\b(?:save|write|export|generate|create|produce|deliver|output)\b"
    r"\s+(?:(?:the|an?|this)\s+)?(?:(?:output|report|document)\s+)?"
    r"(?:(?:as|to|into|at|named|called)\s+)?(?:file\s+)?"
    r"|(?:另存|保存|写入|写到|写成|导出|生成|输出|创建|交付|文件名)"
    r"(?:\s*(?:(?:结果|报告|文档|输出|内容)\s*)?(?:到|至|为|成|是))?"
    r"\s*(?:文件(?=\s|[\x60\"“「])\s*)?)"
    r"(?:(?:`(?P<code>[^\n`]{1,160})`)|(?:[\"“「](?P<quoted>[^\n\"”」]{1,160})[\"”」])"
    r"|(?P<bare>(?:[\w-][\w./-]{0,140})\.[A-Za-z0-9]{1,12})(?![\w/-]|\.[\w.]))",
    re.IGNORECASE,
)
_NEGATED_OUTPUT = re.compile(
    r"(?:\b(?:don't|do not|never|avoid|without|no need to)\b|不要|不必|不用|不需要|无需|禁止|避免|别)"
    r"\s*(?:(?:try to|再|去)\s*)?$",
    re.IGNORECASE,
)
_FILENAME = re.compile(r"[^\s./][^/]*\.[A-Za-z0-9]{1,12}")
_HARD_CHECKS = frozenset(("artifact", "claimed_file", "git_diff", "test_receipt"))


def git_stat_guidance(text: str) -> str:
    if re.search(r"(?<![\w-])--(?:num)?stat\b", text):
        return ("Git 行数统计只说明文件改动量。只看到加号或减号不能断定新增或删除了文件，"
                "也不能据此判断具体代码行为或缺陷。根据提交标题简述意图，按现有证据回答，不擅自扩大读取范围。")
    return ""


def inline_transform(instruction: str, original: str = "") -> bool:
    """A short text edit with all source material already in the conversation."""
    if not instruction or len(instruction) > 600 or len(original) > 600:
        return False
    if re.search(r"文件|目录|仓库|项目|附件|链接|网站|搜索|联网|命令|脚本|代码|写入|保存|导出|发送|调用|工具|读取|打开"
                 r"|[/.]\w|@mcp:|\b(?:file|repo|read|tool|run|write|save|search|browse|open|send)\b",
                 instruction + "\n" + original, re.I):
        return False
    if not re.search(r"翻译|译文|原词|原文|大小写|大写|小写|润色|改写|转写|translate|rewrite", instruction, re.I):
        return False
    return bool(re.search(r'[“「"‘][^”」"’\n]{1,400}[”」"’]', instruction or "")
                or (original and inline_transform(original)))


_ONLY_REPLY = re.compile(
    r"(?:^|[\s，。！？,;；：:])(?:请)?(?:最后|最终|完成后)?(?:只|仅)(?:需|要)?(?:回复|回答|返回|输出|给出?|写)"
    r"[ \t]*[：:]?[ \t]*([^，。！？,;；\n]+)"
)


def requests_file_contents(instruction: str) -> bool:
    targets = _ONLY_REPLY.findall(instruction)
    return len(targets) == 1 and targets[0].strip() in {"文件内容", "文件的内容", "文件原文"}


def numeric_reply(answer: str) -> bool:
    """Check the whole answer. Never pull a number out of logs or prose."""
    return bool(re.fullmatch(r"[0-9]+(?: +[0-9]+)*", answer))


def exact_reply(instruction: str, answer: str) -> bool:
    """Keep a requested literal or bare value without reordering or reformatting it."""
    if not answer or not answer.isprintable():
        return False
    requests = _ONLY_REPLY.findall(instruction)
    if len(requests) != 1:
        return False
    target = requests[0].strip()
    if target in (f'“{answer}”', f'「{answer}」', f'"{answer}"'):
        return True
    if re.fullmatch(r"(?:合计|总计|总[\u4e00-\u9fff]{0,6}数)", target):
        return numeric_reply(answer)
    if re.search(r"(?:数字串?|编号|工单号|ID)$", target, re.I):
        return numeric_reply(answer)
    return target == answer and bool(re.fullmatch(r"[a-zA-Z0-9_-]+", answer))


def delivery_guidance(instruction: str) -> str:
    """Add only acceptance criteria relevant to this turn, never change the reply."""
    text = instruction[:16000]
    if re.fullmatch(r"(?:你好呀?|您好|嗨|在吗|hello|hi)[！!？?。\s]*", text, re.I):
        return ""
    rules = ["遵守原要求的格式、步骤和限制。只陈述有来源的事实，区分样例和实况。未经授权不要操作。"]
    if re.search(r"(?:仅|只)(?:依|根)?据(?:所给|已给|给出的|提供的|以下|下面的|上述|这段|下列)(?:记录|材料|信息|数据|文本|内容)", text):
        rules.append("先读完整条用户消息，问题前后的记录就是已提供的材料。除非用户明确要求读写文件或调用工具，否则直接依据消息作答，不搜索工作区或联网。说明具体对象、结论和关键依据，信息不足时给出有条件的判断，勿编造缺失事实。")
    if stat_rule := git_stat_guidance(text):
        rules.append(stat_rule)
    if re.search(r"分支|会话|仓库|session", text, re.I) and re.search(r"昨天|昨日|今天|今日|上周|下午|上午|昨晚", text):
        rules.append("定位历史记录必须核对时间戳。只有名称或编号时列为候选，回复和交付文件都要注明缺少时间证据，不能确认归属。")
    if re.search(r"映射|补齐|分类路径", text):
        rules.append("先列已知值和缺项。没有权威字典、映射规则或状态记录时只给核对步骤，不能用路径片段推定编码或状态。")
    if re.search(r"排查|为什么|诊断|未生效", text):
        rules.append("区分观察到的现象和可能原因。缺少直接证据时说明仍需验证什么，给下一条具体检查步骤。")
    if re.search(r"个人介绍|简历|自我介绍", text):
        rules.append("个人经历、年限和技能只能用已提供的材料，未知项用方括号占位。")
    if re.search(r"设计|方案|计划", text):
        rules.append("逐项覆盖所要求的步骤。区分拟议动作与实际操作，未定参数标为待定。")
    return "".join(rules)


def _relative_filename(raw: Any) -> str:
    if not isinstance(raw, str) or any(c in raw for c in '\\:\x00\r\n'):
        return ""
    raw = raw.strip()
    path = PurePosixPath(raw)
    if (
        path.is_absolute()
        or any(part.startswith(".") for part in path.parts)
        or not _FILENAME.fullmatch(path.name)
    ):
        return ""
    return path.as_posix()


def _requested_files(instruction: str) -> list[str]:
    files: dict[str, None] = {}
    for match in _OUTPUT_NAMES.finditer(instruction[:16_000]):
        if _NEGATED_OUTPUT.search(instruction[max(0, match.start() - 32):match.start()]):
            continue
        name = _relative_filename(match.group("code") or match.group("quoted") or match.group("bare"))
        if name:
            files.setdefault(name, None)
            if len(files) == 8:
                break
    return list(files)


def _id_lists(text: str) -> list[tuple[str, list[str]]]:
    """Count explicitly labelled plain ID lists. Never guess ranges or infer missing IDs."""
    if len(text) > 16000:
        return []
    lists = []
    for line in text.splitlines():
        match = re.fullmatch(r"\s*([\w ]{1,20})[：:][ \t]*([A-Za-z0-9_,， \t]+)[。.]?\s*", line)
        if not match:
            continue
        values = re.split(r"\s*[,，]\s*", match[2].strip())
        if not 2 <= len(values) <= 200 or not all(re.fullmatch(r"[A-Za-z0-9_]{1,48}", v) for v in values):
            continue
        lists.append((match[1].strip(), values))
    if len(lists) != 2:
        return []
    return lists


def list_evidence(text: str) -> str:
    lists = _id_lists(text)
    if not lists:
        return ""
    (left, a), (right, b) = lists
    if left == right:
        return ""
    old, new = set(a), set(b)
    return (f"第一份 {len(a)} 项（去重 {len(old)}），第二份 {len(b)} 项（去重 {len(new)}），"
            f"仅第二份有 {len(new-old)} 项，仅第一份有 {len(old-new)} 项。")


def added_ids(request: str, previous: str = "") -> str:
    """Exact set difference only for two fully enumerated old/new ID lists and plain CSV output."""
    if previous and len(request) > 80:
        return ""
    source = previous or request
    if (not re.search(r"新增|差集|集合差", request)
            or not re.search(r"逗号分隔|逗号隔开", source)
            or re.search(r"排序|倒序|前\d|不要新增|不要输出|不列出新增|不要给|只要数量|不用给|示例|假设", request)):
        return ""
    lists = _id_lists(source)
    if not lists:
        return ""
    (old_label, before), (new_label, after) = lists
    if not (re.fullmatch(r"(?:原有|已有|旧|原始|旧版|旧版本)(?:全部)?(?:编码|ID|编号|代码|清单)", old_label, re.I)
            and re.fullmatch(r"(?:新版|新版本|新|最新)(?:全部)?(?:编码|ID|编号|代码|清单)", new_label, re.I)):
        return ""
    if previous:
        if not re.fullmatch(r"(?:(?:已有|原有)的?不动吧?[，, ]*)?(?:请)?(?:给我|列出)?新增(?:的|项|编码|部分)?(?:给我)?[。！! ]*", request.strip()):
            return ""
        if "新增" not in source:
            return ""
    elif not re.search(r"(?:只|仅)(?:写|列出|返回|输出|给出)新增", request):
        return ""
    old = set(before)
    return ",".join(dict.fromkeys(code for code in after if code not in old))


def grouped_paths(request: str) -> str:
    """Render a complete literal hierarchy without regenerating path components."""
    if len(request) > 16000 or not re.search(r"按一级分类分组.{0,12}列出全部", request):
        return ""
    if re.search(r"不要|禁止|不许|不列|无需|不需要|过滤|排除|排序|示例", request):
        return ""
    rows = [line for line in re.split(r"[。\n]", request) if "；" in line and "/" in line]
    if len(rows) != 1:
        return ""
    entries = re.split(r"[：:]", rows[0])[-1].rstrip("。").split("；")
    grouped: dict[str, list[str]] = {}
    for entry in entries:
        if not re.fullmatch(r"[\w -]{1,40}(?:/[\w -]{1,80}){1,8}", entry):
            return ""
        grouped.setdefault(entry.split("/")[0], []).append(entry)
    if len(grouped) < 2 or len(entries) > 200:
        return ""
    summary = "、".join(f"{k} {len(v)}" for k, v in grouped.items())
    details = "\n\n".join(f"**{k}**\n\n" + "\n".join(f"- {item}" for item in v)
                          for k, v in grouped.items())
    return f"按所给路径逐条核对，共 {len(entries)} 条。{summary}。\n\n{details}"


def markdown_delivery(instruction: str) -> str:
    """Only a single explicitly requested new Markdown file, never a model-chosen path."""
    if re.search(
        r"(?:禁止|不要|不许)(?!列出(?:旧|原有|已有)(?:编码|条目|项目|数据|内容)[。！？\s]|编造)|别写|不写|无需|不必|不允许|不得|覆盖|追加|修改|替换|删除|只读(?!取)|不落盘|不保存|不创建|不操作"
        r"|\.\.|[/\\]|\b(?:not|never|avoid|without|no|overwrite|append|edit|delete)\b",
        instruction, re.I,
    ):
        return ""
    names = _requested_files(instruction)
    if not names and re.search(r"(?:保存|导出|生成)(?:为|成)?\s*Markdown\s*文件(?:[。！,，\s]|$)", instruction, re.I) and ".md" not in instruction.lower():
        return "result.md"
    if len(names) != 1 or not re.fullmatch(r"[\w-]{1,100}\.md", names[0], re.I):
        return ""
    return names[0]


def _relative_paths(artifacts: list[dict]) -> set[str]:
    paths = set()
    for artifact in artifacts:
        for field in ("relative_path", "path", "name"):
            path = _relative_filename(artifact.get(field))
            if path:
                paths.add(path)
                break
    return paths


def _one_line(text: Any, default: str = "") -> str:
    return " ".join(text.split())[:200] if isinstance(text, str) and text.strip() else default


def _verification_findings(verification: dict | None) -> list[dict[str, str]]:
    if not verification:
        return [{"kind": "verifier", "status": "unverified", "detail": "本轮没有可用的独立校验回执。"}]
    verdict = verification.get("verdict")
    checks = [c for c in (verification.get("checks") or ()) if isinstance(c, dict)]
    contradictions = [
        {"kind": str(check.get("kind") or "verifier"), "status": "needs_review",
         "detail": _one_line(check.get("detail"), "校验发现交付声明与证据矛盾。")}
        for check in checks if check.get("severity") == "contradicted"
    ]
    if contradictions:
        return contradictions
    if verdict == "contradicted":
        return [{"kind": "verifier", "status": "needs_review",
                 "detail": _one_line(verification.get("summary"), "校验发现交付声明与证据矛盾。")}]

    if verdict != "verified":
        return [{"kind": "verifier", "status": "unverified",
                 "detail": _one_line(verification.get("summary"), "本轮缺少足以核对交付的客观回执。")}]
    receipts = [
        {"kind": check["kind"], "status": "checked",
         "detail": _one_line(check.get("detail"), "独立校验提供了客观回执。")}
        for check in checks
        if check.get("kind") in _HARD_CHECKS
        and check.get("severity") == "verified"
        and check.get("ok") is True
    ]
    return receipts or [{"kind": "verifier", "status": "unverified", "detail": "执行器正常结束，本轮缺少交付物或测试回执。"}]


def review(task: Task, instruction: str, verification: dict | None) -> dict[str, Any]:
    """Assess the recorded evidence for a single Engine.finished_round snapshot."""
    report = task.round_reports.get(task.round, {})
    manifest = [
        artifact for artifact in (task.round_artifacts.get(task.round) or ()) if isinstance(artifact, dict)
    ]
    requested_files = _requested_files(instruction)
    checks: list[dict[str, str]] = []

    def record(kind: str, status: str, detail: str) -> None:
        checks.append({"kind": kind, "status": status, "detail": detail})

    if task.state == FAILED:
        record("execution", "needs_review", "执行器报告本轮失败，已有操作可能需要核对。")
    elif task.state != COMPLETED:
        record("execution", "unverified", "本轮还没有可核对的完成回报。")
    elif not _one_line(task.result) and not any(type(a.get("size")) is int and a["size"] > 0 for a in manifest):
        record("output", "needs_review", "执行器未返回结果文本，本轮也没有记录非空产物。")

    actual = report.get("actual_model")
    if task.model and actual and task.model != actual:
        record("model", "needs_review", f"路由模型为 {_one_line(task.model)}，执行器回报 {_one_line(actual)}。")
    elif task.model and not actual:
        record("model", "unverified", "执行器未回报实际模型。")
    elif task.model and actual:
        record("model", "checked", f"执行器回报的模型与路由一致，均为 {_one_line(task.model)}。")

    paths = _relative_paths(manifest)
    basenames = {PurePosixPath(path).name for path in paths}
    for filename in requested_files:
        if filename in paths or ("/" not in filename and filename in basenames):
            record("requested_file", "checked", f"本轮产物清单记录了 {filename}。")
        elif task.round in task.round_artifacts:
            record("requested_file", "needs_review", f"本轮产物清单未记录所要求的文件 {filename}。")
        else:
            record("requested_file", "unverified", f"本轮缺少可用于核对 {filename} 的产物清单。")

    if verification and verification.get("taskId") not in (None, task.id):
        verification = None
    checks.extend(_verification_findings(verification))
    status = next(level for level in ("needs_review", "unverified", "checked")
                  if any(check["status"] == level for check in checks))
    reasons = [check["detail"] for check in checks if check["status"] == status]
    summary = {
        "needs_review": f"发现 {len(reasons)} 项需要人工复核的问题。",
        "unverified": "本轮仍有缺少证据的项目。",
        "checked": "已核对本轮可用的客观回执。",
    }[status]
    return {
        "status": status, "summary": summary, "reasons": reasons, "checks": checks,
        "requested_files": requested_files,
    }


def stagnation(rounds: Sequence[Task]) -> dict[str, Any] | None:
    """Flag three consecutive rounds with the same request and no distinct result."""
    recent = rounds[-3:]
    if len(recent) != 3:
        return None
    first = recent[0]
    signature = None
    for index, task in enumerate(recent):
        report = task.round_reports.get(task.round, {})
        request = report.get("request")
        if (
            task.id != first.id
            or task.round != first.round + index
            or task.state not in (COMPLETED, FAILED)
            or not isinstance(request, str)
            or not request.strip()
            or task.round not in task.round_artifacts
            or task.round_artifacts[task.round]
        ):
            return None
        output = task.result if task.state == COMPLETED else task.error
        current = (" ".join(request.split()), task.state, " ".join(output.split()))
        if signature is not None and current != signature:
            return None
        signature = current
    return {
        "status": "needs_review",
        "summary": "同一要求连续三轮返回相同结果，且每轮产物清单均为空。",
        "rounds": [task.round for task in recent],
    }
