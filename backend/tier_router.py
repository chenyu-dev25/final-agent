"""Local SquillaRouter (ONNX BERT-60M INT8 + LightGBM) tier classifier & stop-intent resolver.

Reuses Apache-2.0 OpenSquilla SquillaRouter model assets (~96MB in ~/.fa/models/squilla-router):
- Semantic & intent layer: BERT-60M INT8 ONNX + BGE ONNX embeddings
- Feature & decision layer: LightGBM ranker outputting C0 ~ C3 + intent (new_task / continue / redo)
- Maps C0 -> L1 fast, C1 -> L2 standard, C2 -> L3 pro, C3 -> L4 flagship.
- Feeds its C0~C3 & intent result into the Main Router (for runtime/session/dialogue orchestration)
  while directly determining the worker execution model (unless the user pinned a fixed tier).
- Gracefully falls back to deterministic heuristics if local model assets are not installed.
"""
from __future__ import annotations

import os
import re
import threading
import time
import warnings
from dataclasses import dataclass, field
from pathlib import Path
from typing import Iterable, Optional

from adapters import AGENT_RUNTIMES, RUNTIME_META
from squilla_policy import TIERS as SQUILLA_TIERS, decide_model_tier

TIER_DEFAULTS: dict[str, dict[str, str]] = {
    "fast": {
        "code": "L1",
        "label": "L1 轻量",
        "name": "轻量",
        "model": "deepseek-ai/DeepSeek-V4-Flash",
        "short": "DeepSeek-V4-Flash",
    },
    "standard": {
        "code": "L2",
        "label": "L2 标准",
        "name": "标准",
        "model": "deepseek-ai/DeepSeek-V4.1-Flash",
        "short": "DeepSeek-V4.1-Flash",
    },
    "pro": {
        "code": "L3",
        "label": "L3 强力",
        "name": "强力",
        "model": "deepseek-ai/DeepSeek-V4-Pro",
        "short": "DeepSeek-V4-Pro",
    },
    "flagship": {
        "code": "L4",
        "label": "L4 旗舰",
        "name": "旗舰",
        "model": "moonshotai/Kimi-K2.7-Code",
        "short": "Kimi-K2.7-Code",
    },
}

# Match the upstream ladder one-to-one, in ascending order.
TIER_ORDER = tuple(TIER_DEFAULTS)
if len(SQUILLA_TIERS) != len(TIER_ORDER):
    raise ValueError("FA and OpenSquilla tier counts must agree")
SQUILLA_TO_FA_TIER = dict(zip((code.upper() for code in SQUILLA_TIERS), TIER_ORDER))
FA_TO_SQUILLA_TIER = {tier: code for code, tier in SQUILLA_TO_FA_TIER.items()}

MODEL_ALIAS_TO_FULL: dict[str, str] = {
    "GLM-5.3-Flash": "zai-org/GLM-5.3-Flash",
    "DeepSeek-V4.1-Flash": "deepseek-ai/DeepSeek-V4.1-Flash",
    "DeepSeek-V4-Flash": "deepseek-ai/DeepSeek-V4-Flash",
    "DeepSeek-V4-Pro": "deepseek-ai/DeepSeek-V4-Pro",
    "Kimi-K2.7-Code": "moonshotai/Kimi-K2.7-Code",
}

_PRO_KEYWORDS = re.compile(
    r"(重构|架构|排查|调试|根因|单测|单元测试|代码|实现|修复|优化|性能|并发|死锁|内存泄漏|"
    r"数据库|schema|sql|fts5|迁移|算法|编译|报错|异常|堆栈|traceback|diff|pr\s*#?\d+|"
    r"github|ci\s*失败|深度分析|系统设计|多文件|refactor|debug|architecture|benchmark)",
    re.IGNORECASE,
)

_FAST_KEYWORDS = re.compile(
    r"(翻译|改写|润色|精简|缩写|扩写|格式|提取|摘要|总结一下|列几个|起个名字|"
    r"帮我查一下|什么是|解释一下|translate|rewrite|polish|summarize)",
    re.IGNORECASE,
)

# Machine-added paths and the choice to delegate are not part of the work.
# Match only complete FA metadata lines and an explicit leading command.
_PATH_LINE_RE = re.compile(r"^\[(?:工作区|附件|附件图片): [^\n]+\]\r?(?:\n|$)", re.M)
DELEGATE_PREFIX_RE = re.compile(
    r"^\s*(?:请[ \t]*)?(?:交给|让)[ \t]*(?:(?:当前|默认)[ \t]*)?(?:执行器|Agent)[ \t]*(?:执行|处理|完成)[ \t]*[:：]\s*(?=\S)",
    re.I,
)

STOP_INTENT_RE = re.compile(
    r"(?:停掉|停止|别跑了|不要跑了|取消|中断|切断|终止|杀掉|干掉|暂停|stop|cancel|abort|kill)"
    r".{0,16}(?:任务|执行|后台|worker|刚才|这个|那个|正在跑|task-\d+|#\d+)?|"
    r"^(?:停掉|停止|取消任务|别跑了|切断任务|stop|cancel)\s*[!！。.]*$",
    re.IGNORECASE,
)

_TASK_ID_RE = re.compile(r"\b(task-\d{4,})\b", re.IGNORECASE)
_TASK_NUM_RE = re.compile(r"(?:任务|第)\s*(\d{1,4})\s*(?:个|号)?")

_squilla_lock = threading.Lock()
_squilla_model = None
_squilla_root = None
_squilla_retry_after = 0.0
_squilla_init_error = ""


@dataclass
class SquillaPrediction:
    tier_code: str          # C0 | C1 | C2 | C3
    fa_tier: str            # fast | standard | pro | flagship
    intent: str             # new_task | continue | redo
    confidence: float
    latency_ms: float
    tier_probs: dict[str, float] = field(default_factory=dict)
    # The tier head is for a fresh task. The stateful decision is for this thread only.
    next_code: str = ""
    continue_probability: float = 0.0


@dataclass
class RoutingDecision:
    tier: str               # fast | standard | pro | flagship
    tier_label: str         # L1 轻量 | L2 标准 | L3 强力 | L4 旗舰
    model: str              # full SiliconFlow model ID
    model_short: str        # short display name
    mode: str               # squilla | fixed | auto | heuristic | runtime_default
    reason: str             # concise Chinese explanation
    squilla_code: str = ""  # C0 | C1 | C2 | C3 when produced by SquillaRouter
    squilla_intent: str = ""
    confidence: float = 0.0
    latency_ms: float = 0.0

    dispatch: dict = field(default_factory=dict)
    route_meta: dict = field(default_factory=dict)
    tier_models: dict = field(default_factory=dict)

    def unavailable(self) -> str:
        if self.dispatch.get("blocked"):
            return self.dispatch["blocked"]
        return f"没有符合要求且支持 {self.model} 的就绪执行器。请检查「运行时」和「模型档位」，未派发任务。"

    def badge_text(self) -> str:
        if self.mode == "runtime_default":
            return "【使用指定执行器的默认模型】"
        if self.mode == "fixed":
            return f"【固定档位 → {self.tier_label} · {self.model_short}】"
        if self.mode == "squilla" and self.squilla_code:
            pct = f"{int(round(self.confidence * 100))}%" if self.confidence > 0 else ""
            ms = f"{int(round(self.latency_ms))}ms" if self.latency_ms > 0 else ""
            meta = " · ".join(x for x in (pct, ms) if x)
            suffix = f" · {meta}" if meta else ""
            return f"【SquillaRouter {self.squilla_code} → {self.tier_label} · {self.model_short}{suffix}】"
        why = f" · {self.reason}" if self.reason else ""
        return f"【智能分流 → {self.tier_label} · {self.model_short}{why}】"


def default_squilla_asset_root() -> Path:
    env_root = os.environ.get("FA_SQUILLA_MODEL_ROOT", "").strip()
    if env_root:
        return Path(env_root).expanduser()
    return Path.home() / ".fa" / "models" / "squilla-router" / "assets"


def _get_squilla_model():
    global _squilla_model, _squilla_root, _squilla_retry_after, _squilla_init_error
    if os.environ.get("FA_DISABLE_SQUILLA") == "1":
        return None
    root = default_squilla_asset_root()
    with _squilla_lock:
        # The router and local inbox can start before the assets arrive.
        # A missing directory must not disable either for the process lifetime.
        if root != _squilla_root:
            _squilla_root, _squilla_model, _squilla_retry_after = root, None, 0.0
        if _squilla_model is not None or time.monotonic() < _squilla_retry_after:
            return _squilla_model
        if not root.is_dir():
            _squilla_init_error = f"assets not found: {root}"
            return None
        try:
            with warnings.catch_warnings():
                warnings.simplefilter("ignore")
                from squilla_local import LightGBMRouterModel
                _squilla_model = LightGBMRouterModel(model_root=root)
            _squilla_init_error = ""
        except Exception as exc:
            # A partial download or broken installation can be expensive to load.
            _squilla_retry_after = time.monotonic() + 30
            _squilla_init_error = str(exc)
            _squilla_model = None
        return _squilla_model


def _tier_request(text: str) -> str:
    """Use the same request for Squilla, fallback and role rules. Never edit worker input."""
    raw = (text or "").strip()
    request = _PATH_LINE_RE.sub("", raw).strip()
    return DELEGATE_PREFIX_RE.sub("", request, count=1) or raw


def classify_with_squilla(text: str, *, context: dict | None = None) -> Optional[SquillaPrediction]:
    """Run the local tier head, adding the intent head for an active task."""
    s = _tier_request(text)
    if not s:
        return None
    model = _get_squilla_model()
    if model is None:
        return None
    try:
        from squilla_local.input_contract import RouterInput
        t0 = time.perf_counter()
        request = RouterInput(current_request=s, **(context or {}))
        if request.active_route_tier:
            pred = model.predict(request)
            probs = dict(pred.tier_probabilities or {})
            continue_probability = float((getattr(pred, "intent_probabilities", {}) or {}).get("continue", 0.0))
        else:
            # The policy fixes intent to new_task without a previous tier.
            # predict_tier uses the same BGE features and calibrated LightGBM head.
            pred = model.predict_tier(request)
            probs = dict(pred["tier_probabilities"])
            continue_probability = 0.0
        transition = decide_model_tier(pred, request.active_route_tier)
        dt_ms = (time.perf_counter() - t0) * 1000.0
        code = decide_model_tier(pred).tier if request.active_route_tier else transition.tier
        conf = float(probs.get(code, 0.0))
        fa_tier = SQUILLA_TO_FA_TIER.get(code, "standard")
        return SquillaPrediction(
            tier_code=code,
            fa_tier=fa_tier,
            intent=transition.intent,
            next_code=transition.tier,
            continue_probability=continue_probability,
            confidence=conf,
            latency_ms=dt_ms,
            tier_probs=probs,
        )
    except Exception:
        return None


def normalize_model_id(name: str) -> str:
    s = (name or "").strip()
    if not s:
        return ""
    return MODEL_ALIAS_TO_FULL.get(s, s)


def short_model_name(model_id: str) -> str:
    s = (model_id or "").strip()
    if "/" in s:
        return s.rsplit("/", 1)[-1]
    return s


def model_map(values) -> dict[str, str]:
    """Persist only model ids, never a whole request or provider configuration."""
    if not isinstance(values, dict):
        return {}
    return {k: normalize_model_id(values[k]) for k in TIER_ORDER
            if isinstance(values.get(k), str) and values[k].strip()}


def retained_route_meta(task):
    """Keep the legacy C3 ceiling even on turns without a fresh prediction."""
    return {"code": "C3"} if task.tier == "pro" and task.route_meta.get("code") == "C3" else {}


def _tier_code(tier, meta):
    code = meta.get("code")
    # Older FA releases recorded C3 as L3. Keep their actual upper bound,
    # without relabelling a historical round or silently rebinding its model.
    if tier == "pro" and code == "C3":
        return code
    return FA_TO_SQUILLA_TIER.get(tier, "C1")


def _route_meta(code, intent, prediction=None):
    meta = dict(code=code, intent=intent)
    if prediction and intent == "new_task" and set(prediction.tier_probs) == set(SQUILLA_TO_FA_TIER):
        vector = [prediction.tier_probs[key] for key in SQUILLA_TO_FA_TIER]
        ordered = sorted(vector, reverse=True)
        meta.update(difficulty=sum(i * p for i, p in enumerate(vector)), margin=ordered[0] - ordered[1])
    return meta


def _history_excerpt(text):
    # Bound extra routing metadata without truncating worker input or its report.
    return text if len(text) <= 4096 else text[:2048] + "\n…\n" + text[-2048:]


def _user_part(text):
    return _tier_request(re.split(r"\n(?:【补充上下文】|（补充上下文：|【仅作历史参考)", text or "", maxsplit=1)[0])


def intent_context(task) -> dict:
    """Project OpenSquilla's model_router_state for this task only. No transcript from other tasks."""
    reports = task.round_reports
    last = reports.get(task.round, {})
    requests, routes = [], []
    cutoff = time.time() - 1800
    for n in range(max(0, task.round - 4), task.round + 1):
        report = reports.get(n)
        if not report:
            continue
        meta = report.get("route_meta") or {}
        request = meta.get("user_text") or _user_part(report.get("request"))
        if request:
            requests.append(request)
        if report.get("finished_at", 0) >= cutoff:
            entry = {"tier_id": _tier_code(report.get("tier"), meta)}
            entry.update({k: meta[k] for k in ("difficulty", "margin") if k in meta})
            routes.append(entry)
    first = reports.get(0, {})
    anchor = (first.get("route_meta") or {}).get("user_text") or _user_part(task.text)
    outcome = ("clarification" if last.get("question") else "success" if last.get("ok")
               else "failure" if last else "unknown")
    return dict(task_anchor=anchor, history_user=requests[-4:],
                previous_answer=last.get("question") or last.get("output") or "",
                previous_outcome=outcome, route_history=routes,
                active_route_tier=_tier_code(task.tier, task.route_meta))


def followup_decision(task):
    """The existing ticket owns the session. Its attached turns can continue or correct it.

    A new-task prediction alone cannot detach an explicitly selected ticket. New
    tasks are routed separately, with a fresh tier head, when FA accepts them.
    """
    pending = task.pending_route
    code = _tier_code(task.tier, task.route_meta)
    tier, model = task.tier, task.model
    fixed = task.routing_mode in ("fixed", "runtime_default") or not model or task.external
    explicit = pending.get("redo")
    request = pending.get("user_text")
    pred = None
    if not explicit and request and not fixed and task.round_reports.get(task.round, {}).get("ok"):
        pred = classify_with_squilla(request, context=intent_context(task))
    intent = "redo" if explicit or (pred and pred.intent == "redo") else "continue"
    reason = "保留指定模型" if fixed else "续接原模型"
    mapping = {**task.tier_models, **pending.get("models", {})}
    if intent == "redo" and fixed:
        reason = "重做 · 保留指定模型"
    elif intent == "redo":
        next_code = pred.next_code if pred and pred.next_code else decide_model_tier(None, code, "redo").tier
        if next_code != code:
            code = next_code
            tier = SQUILLA_TO_FA_TIER[code]
            model = mapping.get(tier) or TIER_DEFAULTS[tier]["model"]
            reason = f"纠错重做 · {TIER_DEFAULTS[task.tier]['code']} → {TIER_DEFAULTS[tier]['code']}"
        else:
            reason = "纠错重做 · 已在最高档"
    meta = _route_meta(code, intent)
    if request:
        meta["user_text"] = _history_excerpt(_tier_request(request))
    return RoutingDecision(tier, TIER_DEFAULTS[tier]["label"], model, short_model_name(model),
                           task.routing_mode, reason, route_meta=meta, tier_models=mapping)


def classify_tier_heuristic(text: str) -> tuple[str, str]:
    """Deterministic fallback when local SquillaRouter assets are not installed."""
    s = _tier_request(text)
    if not s:
        return "standard", "常规任务"
    if _PRO_KEYWORDS.search(s) or len(s) >= 180 or s.count("\n") >= 4:
        return "pro", "复杂代码/深度推理"
    if _FAST_KEYWORDS.search(s) or (len(s) <= 28 and not re.search(r"(报告|周报|分析|方案|调研|文档)", s)):
        return "fast", "轻量快捷任务"
    return "standard", "常规多步任务"


def resolve_tier_and_model(
    text: str,
    *,
    llm_tier: str = "",
    llm_reason: str = "",
    tier_preference: str = "auto",
    tier_models: Optional[dict[str, str]] = None,
    squilla_pred: Optional[SquillaPrediction] = None,
    use_squilla: bool = True,
) -> RoutingDecision:
    """Resolve final execution tier and SiliconFlow model ID.

    Priority:
    1. User-pinned fixed tier (`tier_preference in TIER_ORDER`)
    2. Local SquillaRouter ONNX+LightGBM C0~C3 classification (default in auto mode)
    3. Main Router LLM tier hint / heuristic fallback
    """
    pref = (tier_preference or "auto").strip().lower()
    squilla_code = ""
    squilla_intent = ""
    confidence = 0.0
    latency_ms = 0.0

    sq = None
    if pref in TIER_DEFAULTS:
        tier = pref
        mode = "fixed"
        reason = "用户锁定"
    else:
        sq = squilla_pred if squilla_pred is not None else (classify_with_squilla(text) if use_squilla else None)
        if sq is not None:
            tier = sq.fa_tier
            mode = "squilla"
            squilla_code = sq.tier_code
            squilla_intent = sq.intent
            confidence = sq.confidence
            latency_ms = sq.latency_ms
            reason = f"SquillaRouter {sq.tier_code}"
        else:
            lt = (llm_tier or "").strip().lower()
            if lt in TIER_DEFAULTS:
                tier = lt
                mode = "auto"
                reason = (llm_reason or "").strip()[:24] or TIER_DEFAULTS[tier]["name"] + "任务"
            else:
                tier, reason = classify_tier_heuristic(text)
                mode = "heuristic"

    # Only the degraded path still needs the conservative keyword floors.
    if mode not in ("fixed", "squilla"):
        from assistant_desk import task_role
        role = task_role(_tier_request(text))
        floor = {"工程": "standard", "审查": "pro"}.get(role, "fast")
        tier = max((tier, floor), key=TIER_ORDER.index)
        reason = f"{role} · {reason} · {TIER_DEFAULTS[tier]['label']}"
    mapping = model_map(tier_models)
    model = mapping.get(tier) or TIER_DEFAULTS[tier]["model"]
    meta = _route_meta(squilla_code or _tier_code(tier, {}), "new_task",
                       sq if mode == "squilla" else None)
    meta["user_text"] = _history_excerpt(_tier_request(text))
    return RoutingDecision(
        tier=tier,
        tier_label=TIER_DEFAULTS[tier]["label"],
        model=model,
        model_short=short_model_name(model),
        mode=mode,
        reason=reason,
        route_meta=meta, tier_models=mapping,
        squilla_code=squilla_code,
        squilla_intent=squilla_intent,
        confidence=confidence,
        latency_ms=latency_ms,
    )


def match_stop_intent(text: str, tasks: Iterable) -> Optional[str]:
    """Detect conversational task-stop requests and resolve target task_id."""
    s = (text or "").strip()
    if not s or not STOP_INTENT_RE.search(s):
        return None
    task_list = list(tasks)
    if not task_list:
        return None

    m = _TASK_ID_RE.search(s)
    if m:
        want = m.group(1).lower()
        for t in task_list:
            if t.id.lower() == want:
                return t.id

    m_num = _TASK_NUM_RE.search(s)
    if m_num:
        idx = int(m_num.group(1))
        if 1 <= idx <= len(task_list):
            return task_list[idx - 1].id

    for t in reversed(task_list):
        if t.state in ("running", "queued"):
            return t.id
    return None


RUNTIME_LABELS = {rt: RUNTIME_META[rt]["name"] for rt in AGENT_RUNTIMES}
_RUNTIME_ALIASES = {
    **{rt: rt for rt in AGENT_RUNTIMES},
    **{label.lower(): rt for rt, label in RUNTIME_LABELS.items()},
    "claudecode": "claude",
    "geminicli": "gemini",
    "agy": "antigravity",
    "antigravity cli": "antigravity",
    "antigravitycli": "antigravity",
    "open code": "opencode",
    "codex cli": "codex",
    "codexcli": "codex",
}


def normalize_runtime(name: str) -> str:
    key = re.sub(r"[\s_-]+", " ", (name or "").strip().lower())
    return _RUNTIME_ALIASES.get(key, "")


def build_handoff_brief(
    task,
    old_runtime: str,
    new_runtime: str,
    *,
    note: str = "",
) -> str:
    """Compile a structured Task Handoff Brief so the new Agent can seamlessly take over."""
    old_lbl = RUNTIME_LABELS.get(old_runtime, old_runtime or "Pi")
    new_lbl = RUNTIME_LABELS.get(new_runtime, new_runtime or "Pi")
    # A shared directory may contain outputs of unrelated tasks. Only include
    # recorded changes from this task, newest round first, even on old imports.
    recorded = getattr(task, "round_artifacts", {})
    by_path = {}
    for index in sorted(recorded, reverse=True):
        for artifact in recorded[index]:
            by_path.setdefault(artifact.get("name"), artifact)
    arts = list(by_path.values())
    if arts:
        art_lines = ", ".join(f"{a.get('name')} ({a.get('size', 0)}B)" for a in arts[:12])
    else:
        art_lines = "（暂无本任务的文件记录）"

    prev_summary = ""
    if getattr(task, "result", ""):
        prev_summary = task.result.strip()[:1200]
    elif getattr(task, "error", ""):
        prev_summary = f"上一轮执行失败：{task.error.strip()[:600]}"
    else:
        prev_summary = "上一任执行者尚未产出最终结论（可能在执行中被切换交接）。"

    previous_request = getattr(task, "round_reports", {}).get(task.round, {}).get("request", "")
    if task.round and previous_request and "任务交接单" not in previous_request:
        prev_summary += f"\n上一轮补充要求：{previous_request[:1200]}"
    if getattr(task, "question", ""):
        prev_summary += f"\n待答问题：{task.question}"
    next_req = (note or "").strip() or "请基于当前工作区已有文件与上下文继续推进，补齐未完成部分并验证结果。"

    lines = [
        f"[任务交接单 · 由 Final Agent Router 自动整理]",
        f"- 任务编号：{task.id}（即将进入第 {task.round + 2} 轮）",
        f"- 执行者交接：{old_lbl} → {new_lbl}",
        f"- 原始任务目标：{task.text}",
        f"- 当前工作区：{task.workspace or '当前目录'}",
        f"- 已有产物：{art_lines}",
        f"- 前序进展与结论：\n{prev_summary}",
        f"- 本轮交接要求：{next_req}",
        "请以本轮要求和上述结论为准。仅在任务需要时查看相关文件，工作区可能包含其他任务的文件。",
    ]
    return "\n".join(lines)
