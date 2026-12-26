"""Deterministic Evidence Verifier for Worker Agent outputs.

Inspired by blasrodri/truth & LeoStehlik/proof-loop:
- Never lets the same LLM context grade its own homework.
- Cross-checks a Worker's prose claims ("created file X", "fixed bug", "all tests pass")
  against deterministic ground truth: disk file existence & mtime, per-run artifact
  manifest, git working-tree diff, and command/test receipts.
- Produces a 3-state verdict:
    - `verified`     ("已核验") : hard receipts back up the claims, no contradictions
    - `unproven`     ("未验证") : claims made without verifiable receipts
    - `contradicted` ("存疑")   : claimed file missing on disk, failed exit, or failure trace contradicts success claim
"""
from __future__ import annotations

import os
import re
import subprocess
import time
from pathlib import Path
from typing import Any, Optional

VERDICT_LABELS = {
    "verified": "已核验",
    "unproven": "未验证",
    "contradicted": "存疑",
}

_FILE_CLAIM_RE = re.compile(
    r"(?:已(?:创建|生成|写入|保存|修改|更新|修复)|created|wrote|saved|updated|modified|edited)[^\n`]{0,28}`([^`\n]{2,140}\.(?:py|js|ts|tsx|jsx|html|css|md|json|yaml|yml|csv|txt|sh|go|rs|java|m|h|sql))`",
    re.IGNORECASE,
)

_EDIT_CLAIM_RE = re.compile(
    r"(?:已修改|已更新|已修复|已创建|已写入|已保存|已生成|implemented|modified|updated|created|wrote|fixed)",
    re.IGNORECASE,
)

_TEST_PASS_CLAIM_RE = re.compile(
    r"(?:测试(?:全部)?通过|单测通过|用例通过|all tests? pass(?:ed|ing)?|tests? pass(?:ed)?|验证通过|跑通)",
    re.IGNORECASE,
)

# Do not turn an explicit uncertainty about a run into a claim of success.
# Check each occurrence so a later affirmative claim still needs a receipt.
_UNCONFIRMED_RUN = re.compile(
    # A condition or qualified claim applies only inside the same short clause.
    r"(?:(?:不能|无法|尚未|未能|还没|不足以|没有证据)(?:确认|确定|证明|判断|判定|说明)"
    r"|(?:不能|无法|尚不能)(?:据此|就此|直接)?说"
    r"|是否|能否|(?:若|如果|假如)(?:要求|需要|要|以|目标是|验收标准是|[你您]?指(?:的是)?))"
    r"[^，,。；;！？!?\n但却而]{0,16}$"
    r"|(?:尚未|没有|还没|未能|没能|并未|未|没|无法|不能)(?:已经?|成功|全部|真正|[ *“‘])*$"
)

# A quoted event state can describe just one verified step in a supplied record.
# Keep explicit test names and claims about the whole workflow subject to checks.
_EVENT_STEP = re.compile(
    r"""["'“‘「『](?!(?:[^"'”’」』\n]{0,36})(?:测试|单测|用例|回归|联调))"""
    r"""[^"'”’」』\n]{0,36}(?:入队|排队|创建|出队|送达|接收|落库)(?:成功|完成)?["'”’」』][* ]*"""
    r"这(?:一|个)?(?:步|环节)(?:已经?)?$"
)


def _claims_test_success(text: str) -> bool:
    for match in _TEST_PASS_CLAIM_RE.finditer(text):
        prefix = text[max(0, match.start() - 48):match.start()]
        if _UNCONFIRMED_RUN.search(prefix):
            continue
        if match.group() == "验证通过" and _EVENT_STEP.search(prefix):
            continue
        return True
    return False


_TEST_RECEIPT_RE = re.compile(
    r"(?:Ran \d+ tests?|\d+ passed|OK\b|PASS\b|exit code 0|0 failed|✓|通过\s*\d+/\d+)",
    re.IGNORECASE,
)

_ERROR_TRACE_RE = re.compile(
    r"(?:FAILED \(|AssertionError|Traceback \(most recent call last\)|SyntaxError|exit code [1-9]|FAIL:\s)",
)

_LOCAL_TARGET = re.compile(r"本机|电脑|(?:这台|你的)\s*(?:Mac|机器)|系统版本|磁盘|系统设置|熄屏|电源设置", re.I)


def _local_operation_blocked(prompt: str, text: str) -> bool:
    """A CLI can exit normally after explaining that it could not act on the device."""
    request = re.split(r"\n(?:【补充上下文】|（补充上下文：)", prompt, maxsplit=1)[0].strip()
    if re.search(r"如何|怎么|为什么|解释|教程|教我|只(?:问|说|需说明)|是不是|是吧|能否|是否", request):
        return False
    # Ignore command examples and conditional troubleshooting advice.
    result = "\n".join(text[:2400].split("```")[::2])[:1000].replace("*", "")
    followup = re.fullmatch(r"(?:请|帮我)?(?:配置|设置|改)(?:一下|下|好)[。！!]*", request)
    if not (_LOCAL_TARGET.search(request) or (followup and _LOCAL_TARGET.search(result))):
        return False
    change = followup or re.search(r"打开|关闭|修改|调整|配置|设置为|设为|开启|启用|禁用|改成", request)
    if re.search(r"只读|不要|无需|禁止|不改", request):
        change = False
    inspect = re.search(r"查看|查询|查一下|看看|看一下|读取|获取|检测|检查", request)
    if inspect or change:
        if re.fullmatch(r"\s*shell access (?:is unavailable|isn't available|is not available)"
                        r"(?: (?:directly )?in this session)?[.。]?\s*", result, re.I):
            return True
        if re.search(r"\bpartially (?:done|completed)\b.{0,60}\b(?:one|another) (?:command )?was blocked\b", result, re.I):
            return True
    for clause in re.split(r"[。；;！!\n]", result):
        if re.search(r"如果|假如|若|一旦|万一", clause):
            continue
        if (inspect or change) and re.search(
            r"无法运行任何命令|所有命令(?:（[^）\n]{1,48}）)?都被\s*(?:(?:macOS|系统)\s*的?\s*)?(?:沙箱|环境)(?:拦截|拒绝)"
            r"|我在每次尝试时都被(?:拦截|拒绝)"
            r"|\b(?:all|every) commands?\b.{0,24}\b(?:was|were) (?:blocked|denied)\b", clause, re.I
        ):
            return True
        if change and re.search(
            r"(?:无法|未能|没能|没法)(?:由我)?(?:直接)?(?:帮你|替你)?(?:(?:在|对)[^，,：:]{1,16})?"
            r"(?:直接)?(?:检测或|执行(?:任何)?)?(?:修改|更改|配置|完成(?:这个|这项)?设置|关闭|打开)"
            r"|我没有改动(?:你|您)?(?:的)?电脑上的任何设置"
            r"|没有操作(?:你|您)?(?:的)?电脑的权限", clause
        ):
            return True
        if inspect:
            missing = re.search(r"(系统版本|磁盘剩余空间|处理器架构)号?\s*[|：:]\s*(?:无法确定|未提供|未测得|未知)", clause)
            if missing and missing[1] in request:
                return True
        if inspect and re.search(
            r"(?:无法|未能|没能)(?:直接)?(?:读取|获取|查看|查询|执行命令)|都没取到"
            r"|\bI (?:could not|couldn't|cannot) read the (?:system version|disk space)\b", clause, re.I
        ):
            return True
    return False


def _git_changed_files(workspace: str) -> Optional[list[str]]:
    if not workspace or not os.path.isdir(workspace):
        return None
    try:
        inside = subprocess.run(
            ["git", "-C", workspace, "rev-parse", "--is-inside-work-tree"],
            capture_output=True, text=True, timeout=2.5,
        )
        if inside.returncode != 0 or inside.stdout.strip() != "true":
            return None
        st = subprocess.run(
            ["git", "-C", workspace, "status", "--porcelain"],
            capture_output=True, text=True, timeout=2.5,
        )
        if st.returncode != 0:
            return None
        files = []
        for line in st.stdout.splitlines():
            if len(line) >= 4:
                files.append(line[3:].strip())
        return files
    except Exception:
        return None


def verify_task_result(
    *,
    task_id: str,
    prompt: str = "",
    result_text: str = "",
    ok: bool = True,
    error_text: str = "",
    artifacts: Optional[list[dict[str, Any]]] = None,
    workspace: str = "",
    started_at: float = 0.0,
) -> dict[str, Any]:
    """Deterministically verify a Worker's claimed output against real evidence."""
    checks: list[dict[str, Any]] = []
    contradicted = False
    unproven = False
    has_hard_receipt = False

    text = (result_text or "").strip()
    art_list = list(artifacts or [])

    # 1. Execution status check
    if not ok:
        contradicted = True
        checks.append({
            "kind": "execution",
            "ok": False,
            "severity": "contradicted",
            "detail": f"执行器异常结束：{(error_text or '未返回成功状态')[:120]}",
        })
    else:
        checks.append({
            "kind": "execution",
            "ok": True,
            "severity": "verified",
            "detail": "执行器正常返回终态（exit=0）",
        })

    # 2. Per-run artifact manifest check (real disk files produced during this run)
    verified_files: list[str] = []
    for a in art_list:
        p = str(a.get("path") or "").strip()
        if not p:
            continue
        fp = Path(p)
        if fp.is_file():
            try:
                st = fp.stat()
                fresh = (started_at <= 0) or (st.st_mtime >= started_at - 3.0)
                if st.st_size > 0 and fresh:
                    verified_files.append(fp.name)
                    has_hard_receipt = True
                    checks.append({
                        "kind": "artifact",
                        "ok": True,
                        "severity": "verified",
                        "detail": f"产物已落盘：{fp.name}（{st.st_size} B）",
                    })
                elif st.st_size == 0:
                    unproven = True
                    checks.append({
                        "kind": "artifact",
                        "ok": False,
                        "severity": "unproven",
                        "detail": f"产物文件为空：{fp.name}",
                    })
            except OSError:
                pass
        else:
            contradicted = True
            checks.append({
                "kind": "artifact",
                "ok": False,
                "severity": "contradicted",
                "detail": f"产物清单中的文件不存在：{fp.name}",
            })

    # 3. Cross-check explicitly claimed file paths in Worker's prose
    claimed_paths: list[str] = []
    for m in _FILE_CLAIM_RE.finditer(text):
        rel = m.group(1).strip()
        if rel and rel not in claimed_paths:
            claimed_paths.append(rel)

    for rel in claimed_paths[:8]:
        cand = Path(rel)
        if not cand.is_absolute() and workspace:
            cand = Path(workspace) / rel
        if cand.is_file():
            st = cand.stat()
            if started_at > 0 and st.st_mtime < started_at - 5.0:
                unproven = True
                checks.append({
                    "kind": "claimed_file",
                    "ok": False,
                    "severity": "unproven",
                    "detail": f"声称修改了 `{rel}`，但磁盘修改时间早于本次任务启动",
                })
            else:
                has_hard_receipt = True
                if cand.name not in verified_files:
                    checks.append({
                        "kind": "claimed_file",
                        "ok": True,
                        "severity": "verified",
                        "detail": f"已核对磁盘文件：`{rel}`（{st.st_size} B）",
                    })
        else:
            contradicted = True
            checks.append({
                "kind": "claimed_file",
                "ok": False,
                "severity": "contradicted",
                "detail": f"Worker 声称写入了 `{rel}`，但磁盘上找不到该文件",
            })

    # 4. If Worker claimed edits in prose, check artifacts or git working tree
    claimed_edit = bool(_EDIT_CLAIM_RE.search(text))
    if claimed_edit and not has_hard_receipt:
        git_files = _git_changed_files(workspace)
        if git_files:
            has_hard_receipt = True
            checks.append({
                "kind": "git_diff",
                "ok": True,
                "severity": "verified",
                "detail": f"Git 工作区确认有 {len(git_files)} 个改动文件：{', '.join(git_files[:4])}",
            })
        elif git_files is not None:
            # Inside a git repo, claimed edit, zero artifacts AND zero git changes
            unproven = True
            checks.append({
                "kind": "git_diff",
                "ok": False,
                "severity": "unproven",
                "detail": "Worker 声称已修改代码，但未检测到产物清单或 Git 工作区变更",
            })

    # 5. Test claim vs receipt / contradiction check
    claimed_tests = _claims_test_success(text)
    if claimed_tests:
        if _ERROR_TRACE_RE.search(text):
            contradicted = True
            checks.append({
                "kind": "test_receipt",
                "ok": False,
                "severity": "contradicted",
                "detail": "Worker 声称测试通过，但输出中包含失败/报错痕迹",
            })
        elif _TEST_RECEIPT_RE.search(text):
            has_hard_receipt = True
            checks.append({
                "kind": "test_receipt",
                "ok": True,
                "severity": "verified",
                "detail": "输出中包含测试运行回执",
            })
        else:
            unproven = True
            checks.append({
                "kind": "test_receipt",
                "ok": False,
                "severity": "unproven",
                "detail": "Worker 口头声称测试通过，但未附具体测试运行输出回执",
            })

    # A textual receipt is a Worker claim. It cannot validate a requested test run.
    missing = ""
    if prompt and ok:
        if re.search(r"仓库|仓址|repo(?:sitory)?", prompt, re.I) and re.search(r"链接|地址|发一下|给我|在哪|URL", prompt, re.I):
            if not re.search(r"(?:https?://|git@)[^\s/]+[/:][^\s/]+/[^\s]+", text):
                missing = "没有提供要求的仓库链接"
            else:
                missing = "已返回链接，尚未独立核实仓库归属"
        if _local_operation_blocked(prompt, text):
            missing = "执行器报告本机操作受阻，未能完成全部要求"
        else:
            # A supplementary diskutil diagnostic may fail after df returned the requested space.
            report = text
            if ("磁盘" in prompt and not re.search(r"diskutil|DiskManagement", prompt, re.I)
                    and re.search(r"剩余(?:可用|空间)?[：:\s约*]*\d+(?:\.\d+)?\s*[KMGT]i?B", text, re.I)):
                report = re.sub(r"无法访问\s*DiskManagement\b", "", report, flags=re.I)
            # A denied read can be the entire answer even when the CLI exited normally.
            denied_read = re.match(r"我(?:无法|未能)读取[^。\n]{1,60}[。\n]", report.strip()) and re.search(
                r"(?:沙箱|权限)[^。\n]{0,200}(?:拒绝|拦截)", report[:320]
            )
            if denied_read or re.search(r"无法访问|拿不到|没有权限|未能完成|找不到|无法完成|未找到|无法获取", report):
                missing = "执行器报告阻塞，请核对目标"
        if (re.search(r"昨天|昨日|今天|今日|上周|下午|上午|昨晚", prompt)
                and re.search(r"分支|会话|仓库|session", prompt, re.I)
                and re.search(r"查|找|定位|哪个|哪里|在哪|给我|确认", prompt)):
            # A written file proves delivery, not the date of the referenced record.
            missing = "尚无独立时间回执可核对历史记录归属"
        if claimed_tests or re.search(r"(?:执行|跑|运行|通过).{0,12}(?:回归|测试|单测)", prompt):
            missing = "没有本轮独立测试回执，不能仅凭回复判定通过"
            for check in checks:
                if check["kind"] == "test_receipt" and check["ok"]:
                    check.update(ok=False, severity="unproven", detail=missing)
        if not missing and not has_hard_receipt:
            missing = "本轮只收到执行结果，缺少独立交付证据"
        if missing:
            unproven = True
            checks.append(dict(kind="goal", ok=False, severity="unproven", detail=missing))

    # Decide final 3-state verdict
    if contradicted:
        verdict = "contradicted"
    elif unproven:
        verdict = "unproven"
    elif has_hard_receipt or (ok and not claimed_edit and not claimed_tests):
        verdict = "verified"
    else:
        verdict = "unproven"

    passed_n = sum(1 for c in checks if c["ok"])
    failed_checks = [c for c in checks if not c["ok"]]
    if verdict == "verified":
        summary = f"通过 {passed_n}/{len(checks)} 项客观核验" + (f" · 已确认 {len(verified_files)} 个产物" if verified_files else "")
    elif verdict == "contradicted":
        summary = failed_checks[0]["detail"] if failed_checks else "核验发现与磁盘/执行结果矛盾"
    else:
        summary = failed_checks[0]["detail"] if failed_checks else "缺少客观证据回执，建议复核"

    return {
        "taskId": task_id,
        "goal": ("blocked" if contradicted or (missing and not missing.startswith(("本轮只", "已返回")))
                 else "evidence" if has_hard_receipt and verdict == "verified" else "unknown"),
        "verdict": verdict,
        "label": VERDICT_LABELS[verdict],
        "summary": summary,
        "checks": checks,
        "checkedAt": time.time(),
    }


def build_rework_prompt(task_text: str, verification: dict[str, Any]) -> str:
    """Build a crisp, adversarial follow-up prompt when bouncing an unproven/contradicted result back."""
    issues = [
        f"- {c['detail']}"
        for c in (verification.get("checks") or [])
        if not c.get("ok")
    ]
    issue_block = "\n".join(issues) or f"- {verification.get('summary') or '缺少客观验收证据'}"
    return (
        "【主 Router 核验打回 · 请补齐真实执行与客观证据】\n"
        f"上一轮交付核验状态：{verification.get('label', '未验证')}。\n"
        "发现以下问题：\n"
        f"{issue_block}\n\n"
        "请不要仅用口头总结回答：请实际落盘所需文件/改动，运行验证命令，并在回复中附上真实文件路径与命令退出输出。"
    )
