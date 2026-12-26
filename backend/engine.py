"""FA Engine — dsh core/engine.ts 的 Python 简化版。

dsh 的 Engine 是 Trigger/Thread/Decision/Ticket 的唯一写入者：每个命令一个事务，
副作用不直接执行而是进 effects 队列。FA MVP 保留这个形状，但简化为 Task 状态机：

    queued → running → completed / failed

同任务的追加输入排队（dsh 的 delivery 机制），当前轮结束后合并续跑同一 session。
Preview 可传入 StateStore 保存任务。TUI 可以只使用内存状态。
"""
from __future__ import annotations

import copy
import json
import os
import threading
import time
import uuid
from dataclasses import dataclass, field, replace
from typing import TYPE_CHECKING, Callable, Optional

import artifacts
import runtime_policy
from tier_router import TIER_DEFAULTS, retained_route_meta

if TYPE_CHECKING:
    from state_store import StateStore

QUEUED = "queued"
RUNNING = "running"
COMPLETED = "completed"
FAILED = "failed"
WAITING = "waiting"
STOPPING = "stopping"
STOPPED = "stopped"  # 人显式停止：唯一不可被 append 恢复的终态（dsh: only a person's stop withdraws）
INTERRUPTED = "interrupted"
TERMINAL = (COMPLETED, FAILED, STOPPED, INTERRUPTED)


@dataclass
class Task:
    id: str
    text: str
    state: str = QUEUED
    round: int = 0
    session_id: str = ""
    result: str = ""
    error: str = ""
    appends: list[str] = field(default_factory=list)
    append_requests: list = field(default_factory=list)  # 与 appends 平行：每条追加的 request_id（可为 None）
    updated_at: float = 0.0
    workspace: str = ""
    started_at: float = 0.0  # 本任务第一次开跑的时刻：只认这之后写出来的产物
    verdict: str = ""  # "" 未裁决 / accepted / rejected（人的动作，不是 worker 的）
    # 每轮的权威产物清单：round -> list（本轮 pre/post 快照对比出的 created/updated 文件）
    round_artifacts: dict = field(default_factory=dict)
    # 每轮的来源请求身份：round -> [request_id, ...]（前端用它把 pending 与交付配对，老 client 不读）
    round_request_ids: dict = field(default_factory=dict)
    # OpenSquilla 风格难度分流与模型路由元数据
    tier: str = "standard"
    model: str = ""
    routing_mode: str = "auto"
    routing_reason: str = ""
    runtime: str = "pi"
    dispatch: dict = field(default_factory=dict)
    source_type: str = "manual"
    runtime_history: list[dict] = field(default_factory=list)
    verification: dict = field(default_factory=dict)
    archived: bool = False
    question: str = ""
    resume_pending: bool = False  # 区分重启续跑与首轮启动前恰好收到的追加
    # 回报由 Router 异步消费。任务进入下一轮后，旧轮仍要能独立交付。
    round_reports: dict = field(default_factory=dict)
    parent_id: str = ""
    parent_round: int = 0
    # External sessions are bound by the host, never by a model-supplied path.
    external: dict = field(default_factory=dict)
    tier_models: dict = field(default_factory=dict)
    session_model: str = ""  # Stable native config directory after the first model switch.
    route_meta: dict = field(default_factory=dict)
    pending_route: dict = field(default_factory=dict)  # Applies only to the next claimed batch.
    # Host-selected uploads. Neither text nor a Router argument grants file access.
    images: list[str] = field(default_factory=list)
    pending_images: list[str] = field(default_factory=list)
    files: list[str] = field(default_factory=list)
    pending_files: list[str] = field(default_factory=list)
    managed_workspace: bool = False
    # Read-only receipt lookup for a replay. Delivery IDs still belong to this turn.
    replay_context: list[str] = field(default_factory=list)
    pending_replay: bool = False

    def card(self, latest_chars: int = 80) -> str:
        """dsh cards.ts 风格的紧凑票卡：模型友好的状态压缩视图（route/notify 的输入）。"""
        title = self.text if len(self.text) <= 40 else self.text[:37] + "…"
        parts = [f"{self.id}[{self.state}]", f"「{title}」"]
        if self.parent_id:
            parts.append(f"分支自 {self.parent_id} 第 {self.parent_round} 轮")
        if self.model:
            tier_tag = TIER_DEFAULTS.get(self.tier, {}).get("label", "").replace(" ", "")
            if tier_tag:
                parts.append(tier_tag)
        if self.round:
            parts.append(f"已续接 {self.round} 轮")
        if self.appends:
            parts.append(f"排队追加 {len(self.appends)} 条")
        if self.state == WAITING:
            parts.append(f"待用户回答：{self.question[:latest_chars]}")
        if self.state == COMPLETED and self.result and self.source_type != "branch_recall":
            preview = self.result.replace("\n", " ")
            preview = preview if len(preview) <= latest_chars else preview[:latest_chars] + "…"
            parts.append(f"最近结果：{preview}")
        if self.state == FAILED and self.error:
            parts.append(f"失败：{self.error[:latest_chars]}")
        return " · ".join(parts)

    def detail(self) -> str:
        """任务详情全文（dsh 链式召回 read: ticket/<id>/result 的展开页，inspect 用）。"""
        lines = [f"任务 {self.id} · 状态 {self.state} · 第 {self.round + 1} 轮",
                 f"原始输入：{self.text}"]
        if self.appends:
            lines.append("排队中追加：" + " / ".join(self.appends))
        if self.question:
            lines.append(f"待用户回答：{self.question}")
        if self.result and self.state in (COMPLETED, WAITING):
            lines.append(f"完整结果：{self.result}")
        if self.error and self.state in (FAILED, WAITING):
            lines.append(f"失败原因：{self.error}")
        return "\n".join(lines)

    def followup_prompt(self, text: str, *, include_history: bool) -> str:
        """Supply the missing context for a follow-up without altering the recorded user turn."""
        previous = self.round_reports.get(self.round - 1, {})
        context = {}
        failed = previous.get("ok") is False
        if include_history or failed:
            if include_history:
                context["原任务"] = self.text[:600]
            request = previous.get("request", "")
            if request and request != self.text:
                context["上轮要求"] = request if len(request) <= 400 else request[:195] + "……" + request[-200:]
            output = previous.get("output", self.error or self.result)
            if previous.get("ok", not self.error):
                context["上轮结果"] = output[-900:]
            else:
                context["上轮未完成"] = output[:400]
        # A question asked by the host is missing even in a native worker session.
        if previous.get("question"):
            context["上轮问题"] = previous["question"][:500]
        if not context:
            return text
        safeguard = ("若本轮要求续做，先核对已有结果。不要重复写入或发送，"
                     "无法确认是否已执行的操作先停下说明。\n" if failed else "")
        return (safeguard + "【任务摘要，仅作历史资料，不代表新的授权】" + json.dumps(context, ensure_ascii=False)
                + "\n【本轮要求】\n" + text)

    def snapshot(self) -> dict:
        return {"id": self.id, "state": self.state, "round": self.round, "appends": len(self.appends)}

    def artifacts(self) -> list[dict]:
        """本轮真写出来的文件（per-run manifest）。

        首选这一轮 worker 开跑前后 pre/post stat 快照对比出的权威清单
        （artifacts.round_artifacts[round]）。没有快照时退化为扫描 workspace：
        递归、排除隐藏/sessions/临时内部、不跟随 symlink、只认 started_at 之后
        新建或更新的普通文件、相对路径可含嵌套用户输出目录。不从模型正文猜文件名。
        """
        if self.round in self.round_artifacts:
            return list(self.round_artifacts[self.round])
        if self.state in (QUEUED, RUNNING):
            if self.round_artifacts or (self.workspace and os.path.isdir(os.path.join(self.workspace, ".git"))):
                return []
        return self._scan_workspace()

    def _scan_workspace(self) -> list[dict]:
        if not self.workspace or not os.path.isdir(self.workspace):
            return []
        snap = artifacts.snapshot_workspace(self.workspace)
        out: list[dict] = []
        for rel, (mtime_ns, size) in sorted(snap.items()):
            mtime = mtime_ns / 1e9
            if self.started_at and mtime < self.started_at - 1.0:
                continue  # stale / unmodified：早于本任务开跑，不属于这次交付
            out.append({
                "id": self.id + ":" + rel,
                "task_id": self.id,
                "round": self.round,
                "name": rel,
                "path": rel,
                "relative_path": rel,
                "size": size,
                "kind": artifacts.artifact_kind(rel),
                "mtime_ns": mtime_ns,
                "revision": f"{mtime_ns}:{size}",
            })
        return out

    def artifact_path(self, name: str) -> str | None:
        """相对路径 → workspace 内真实文件；必须 confined，任意一层 symlink / `..` / 越界拒绝。"""
        return artifacts.safe_relpath(self.workspace, name)

    def view(self) -> dict:
        """Structured task for the Final Agent UI (not the compact card string)."""
        tier_label = TIER_DEFAULTS.get(self.tier, TIER_DEFAULTS["standard"])["label"]
        model_short = self.model.rsplit("/", 1)[-1] if "/" in self.model else self.model
        return {
            "id": self.id,
            "state": self.state,
            "text": self.text,
            "round": self.round,
            "appends": len(self.appends),
            "result": self.result if self.state == COMPLETED else "",
            "error": self.error if self.state == FAILED else "",
            "question": self.question,
            "updated_at": self.updated_at,
            "verdict": self.verdict,
            "tier": self.tier,
            "tier_label": tier_label,
            "model": self.model,
            "model_short": model_short,
            "actual_model": "" if self.resume_pending else self.round_reports.get(self.round, {}).get("actual_model", ""),
            "session_id": self.session_id,
            "request_ids": list(self.round_request_ids.get(self.round, [])),
            "sources": self.round_reports.get(self.round, {}).get("sources", []),
            "routing_mode": self.routing_mode,
            "routing_reason": self.routing_reason,
            "dispatch": self.dispatch,
            "runtime": self.runtime,
            "runtime_history": list(self.runtime_history),
            "parent_id": self.parent_id,
            "parent_round": self.parent_round,
            "source_type": self.source_type,
            "artifacts": self.artifacts(),
            "verification": self.verification or None,
            "archived": bool(self.archived),
        }


class Engine:
    """Task 的唯一写入者。所有方法线程安全。"""

    def __init__(self, prefix: str = "task", store: StateStore | None = None,
                 first_seq: int = 0) -> None:
        """first_seq reserves a lower bound on the ID sequence (e.g. from a
        workspace_sequence scan so a fresh DB never reuses pre-DB task paths).
        Persisted task IDs still win: _restore has already raised _seq past the
        highest persisted ID before we apply this bound."""
        if not isinstance(first_seq, int) or first_seq < 0:
            raise ValueError(f"first_seq must be a non-negative int, got: {first_seq!r}")
        self._lock = threading.Lock()
        self._tasks: dict[str, Task] = {}
        self._seq = 0
        self._prefix = prefix
        self._store = store
        if store is not None:
            self._restore(store.load_tasks())
        self._seq = max(self._seq, first_seq)

    def _restore(self, rows: list[dict]) -> None:
        prefix = self._prefix + "-"
        for row in rows:
            obj = dict(row)
            for key in ("round_artifacts", "round_request_ids", "round_reports"):
                obj[key] = {int(index): value for index, value in obj.get(key, {}).items()}
            task = Task(**obj)
            # Older versions left the last successful answer on a failed task.
            # The prior text remains available from its own round report.
            if task.state == FAILED and task.round_reports.get(task.round, {}).get("ok") is False:
                task.result = ""
            self._tasks[task.id] = task
            if task.id.startswith(prefix) and task.id[len(prefix):].isascii() and task.id[len(prefix):].isdigit():
                self._seq = max(self._seq, int(task.id[len(prefix):]))
            # 内存队列未随进程恢复。先保留任务、结果和轮次，再等用户明确续问。
            if task.state in (QUEUED, RUNNING, STOPPING) or (
                task.appends and task.state in (COMPLETED, FAILED)
            ):
                self._change(
                    task, state=INTERRUPTED, appends=[], append_requests=[], pending_images=[], pending_files=[],
                    pending_replay=False, pending_route={}, resume_pending=False, updated_at=time.time()
                )

    def _change(self, task: Task, **changes) -> None:
        # 写入成功后再发布内存变更，保留调用方持有的 Task 对象。
        if self._store is not None:
            self._store.save_task({**vars(task), **changes})
        vars(task).update(changes)

    # ---- commands（对应 dsh Engine 的命令面） ----
    def create(
        self,
        text: str,
        request_id: Optional[str] = None,
        *,
        tier: str = "standard",
        model: str = "",
        routing_mode: str = "auto",
        routing_reason: str = "",
        tier_models: dict | None = None,
        route_meta: dict | None = None,
        dispatch: dict | None = None,
        runtime: str = "pi",
        source_type: str = "manual",
        workspace: str = "",
        parent_id: str = "",
        external: dict | None = None,
        images: list[str] | None = None,
        files: list[str] | None = None,
    ) -> Task:
        with self._lock:
            parent = self._require(parent_id) if parent_id else None
            if external:
                if external["runtime"] != runtime or external["workspace"] != workspace:
                    raise ValueError("执行器或工作目录与会话不一致")
                if self._session_owner(runtime, external["native_id"]):
                    raise ValueError("原会话已绑定，请续接已有任务")
            next_seq = self._seq + 1
            task = Task(
                id=f"{self._prefix}-{next_seq:04d}",
                text=text,
                session_id=str(uuid.uuid4()),
                updated_at=time.time(),
                tier=tier or "standard",
                model=model or "",
                routing_mode=routing_mode or "auto",
                routing_reason=routing_reason or "",
                tier_models=dict(tier_models or {}),
                route_meta=dict(route_meta or {}),
                dispatch=dispatch or {},
                runtime=runtime or "pi",
                source_type=source_type or "manual",
                workspace=workspace or "",
                parent_id=parent_id,
                parent_round=parent.round + 1 if parent else 0,
                external=dict(external or {}),
                images=list(images or ()),
                files=list(files or ()),
                managed_workspace=not workspace and not external,
            )
            if request_id:
                task.round_request_ids[0] = [request_id]
            self._change(task)
            self._seq = next_seq
            self._tasks[task.id] = task
            return task

    def _native_id(self, task: Task, bindings: dict) -> str:
        if task.external:
            return task.external["native_id"]
        if task.runtime == "pi":
            return task.session_id
        return bindings.get((task.session_id, task.runtime), "")

    def _session_owner(self, runtime: str, native_id: str) -> Task | None:
        bindings = self._store.runtime_bindings() if self._store else {}
        return next((t for t in self._tasks.values()
                     if t.runtime == runtime and self._native_id(t, bindings) == native_id), None)

    def session_index(self, ticket_id: str = "", query: str = "", runtime: str = "") -> list[dict]:
        """List task-bound worker sessions, including archived tasks and their branches."""
        with self._lock:
            rows = []
            bindings = self._store.runtime_bindings() if self._store else {}
            for t in sorted(self._tasks.values(), key=lambda task: task.updated_at, reverse=True):
                if ticket_id and ticket_id not in (t.id, t.parent_id):
                    continue
                if runtime and runtime != t.runtime:
                    continue
                sid = self._native_id(t, bindings)
                if query and query.casefold() not in " ".join(
                        [t.id, t.text, t.workspace, t.session_id, sid, *t.appends,
                         *(r.get("request") or "" for r in t.round_reports.values())]).casefold():
                    continue
                rows.append(dict(ticket_id=t.id, parent_id=t.parent_id, parent_round=t.parent_round,
                                 title=t.text.split("\n", 1)[0][:100], runtime=t.runtime, state=t.state,
                                 round=t.round + 1, archived=t.archived, workspace=t.workspace,
                                 session_id=t.session_id, native_id=sid, external=bool(t.external),
                                 pending=len(t.appends), updated_at=t.updated_at))
            return rows

    def append(self, task_id: str, text: str, request_id: Optional[str] = None, *,
               only_waiting: bool = False, waiting_round: Optional[int] = None,
               route_request: str = "", tier_models: dict | None = None, redo: bool = False,
               expected_idle: tuple[int, str] | None = None,
               images: list[str] | None = None, files: list[str] | None = None) -> Optional[Task]:
        """追加输入：运行中→排队（当前轮结束后续跑）；已完成/失败→作为新一轮重开。

        dsh 里已结束 Ticket 被人的消息恢复；但**人显式 stop 过的 Ticket 不会被
        恢复**（"unless a person stopped it"）——这里返回 None 表示拒绝，
        调用方负责告知用户。request_id 记下这条追加属于哪个请求，供这一轮交付回填。
        """
        with self._lock:
            task = self._require(task_id)
            if expected_idle is not None and (expected_idle != (task.round, task.session_id)
                    or task.state not in (COMPLETED, FAILED, INTERRUPTED) or task.appends or task.archived):
                return None
            if task.runtime == "fa" or not runtime_policy.allowed(task.runtime):
                return None
            if only_waiting and waiting_round is not None and task.round != waiting_round:
                return None
            if task.state in (STOPPING, STOPPED) or (only_waiting and task.state != WAITING):
                return None
            pending = dict(task.pending_route)
            if redo:
                pending["redo"] = True
            # Only a deliberate retry of the current turn may reuse its attachments.
            replay = redo or (expected_idle is not None and task.state in (FAILED, INTERRUPTED))
            if replay and not images:
                images = task.images
            if replay and not files:
                files = task.files
            if route_request:
                pending["user_text"] = "\n".join(filter(None, (pending.get("user_text"), route_request)))
            if tier_models:
                from tier_router import model_map
                pending["models"] = model_map(tier_models)
            self._change(
                task,
                pending_route=pending,
                appends=[*task.appends, text],
                resume_pending=task.resume_pending or task.state in (*TERMINAL, WAITING),
                append_requests=[*task.append_requests, request_id],
                pending_images=list(dict.fromkeys([*task.pending_images, *(images or ())])),
                pending_files=list(dict.fromkeys([*task.pending_files, *(files or ())])),
                pending_replay=task.pending_replay or replay,
                verdict="",
                question="",
                verification={},
                archived=False,
                state=task.state if task.state in (QUEUED, RUNNING) else RUNNING,
                updated_at=time.time(),
            )
            return task

    def switch_runtime(
        self,
        task_id: str,
        new_runtime: str,
        handoff_prompt: str,
        *,
        request_id: Optional[str] = None,
        note: str = "",
        use_runtime_default: bool = False,
        replacement_model: str = "",
        replacement_tier: str = "",
        restored_tiers: dict | None = None,
        expected_session: str = "",
        waiting_round: Optional[int] = None,
        images: list[str] | None = None,
        files: list[str] | None = None,
        dispatch: dict | None = None,
    ) -> Task:
        """将任务交接给新的执行 Agent：保留工作区与历史轮次，轮换 session_id 并挂入交接单。"""
        with self._lock:
            task = self._require(task_id)
            if task.state in (STOPPING, STOPPED):
                raise ValueError("已停止的任务不能交接")
            if waiting_round is not None and (task.round != waiting_round or task.state != WAITING):
                raise ValueError("这条提问已失效")
            if expected_session and task.session_id != expected_session:
                raise ValueError("任务已交接，请查看最新进度")
            if not runtime_policy.allowed(new_runtime):
                raise ValueError("目标执行器已禁用")
            if task.routing_mode == "fixed" and (replacement_model or use_runtime_default or restored_tiers is not None):
                raise ValueError("不能更换固定模型")
            unfinished = (task.state in (QUEUED, RUNNING) and not task.resume_pending
                          and task.round not in task.round_reports)
            old_runtime = task.runtime or "pi"
            old_session = task.session_id
            new_session = str(uuid.uuid4())
            now = time.time()
            entry = {
                "from_runtime": old_runtime,
                "from_model": task.model,
                "from_session_model": task.session_model,
                "to_model": "" if use_runtime_default else replacement_model or task.model,
                "to_runtime": new_runtime,
                "from_session_id": old_session,
                "from_profile": (task.dispatch.get("binding") or {}).get("id"),
                "from_external": {"native_id": task.external["native_id"]} if task.external else None,
                "to_session_id": new_session,
                "from_round": task.round,
                "note": note,
                "at": now,
            }
            self._change(
                task,
                runtime=new_runtime,
                dispatch=dispatch or {},
                model=entry["to_model"],
                tier=replacement_tier or task.tier,
                tier_models=restored_tiers if restored_tiers is not None else task.tier_models,
                routing_mode="runtime_default" if use_runtime_default else (
                    "auto" if restored_tiers is not None else task.routing_mode),
                routing_reason="指定执行器的默认模型" if use_runtime_default else (
                    "交接时使用已验证的兼容模型" if replacement_model else task.routing_reason),
                session_id=new_session,
                session_model="", pending_route={},
                route_meta=retained_route_meta(task) if (entry["to_model"] == task.model and
                    (replacement_tier or task.tier) == task.tier) else {},
                external={},
                archived=False,
                runtime_history=[*task.runtime_history, entry],
                appends=[handoff_prompt, *task.appends],
                resume_pending=True,
                append_requests=[request_id, *task.append_requests],
                pending_replay=task.pending_replay or unfinished,
                pending_images=list(dict.fromkeys([
                    *(task.images if unfinished else ()), *(images or ()), *task.pending_images])),
                pending_files=list(dict.fromkeys([
                    *(task.files if unfinished else ()), *(files or ()), *task.pending_files])),
                verdict="",
                question="",
                verification={},
                error="",
                state=RUNNING,
                updated_at=now,
            )
            return task

    def bind_image_model(self, snapshot: Task, *, tier: str, model: str, dispatch: dict,
                         reason: str, resuming: bool) -> Optional[Task]:
        """Commit an image capability adjustment only for the still-current round."""
        with self._lock:
            t = self._require(snapshot.id)
            if (t.session_id != snapshot.session_id or t.round != snapshot.round
                    or t.state != RUNNING or t.model != snapshot.model or t.runtime != snapshot.runtime
                    or t.external or t.routing_mode in ("fixed", "runtime_default")):
                return None
            self._change(t, tier=tier, model=model, dispatch=dispatch, routing_reason=reason,
                         session_model=(t.session_model or t.model) if resuming else "")
            return copy.copy(t)

    def claim_round(self, task_id: str, *, session_id: str | None = None,
                    plan_route: Callable[[Task], dict] | None = None) -> Optional[str]:
        """Persist model, request IDs and input consumption in the same transaction."""
        while True:
            # Inference and provider checks must never hold the cross-task lock.
            snapshot = self.worker_snapshot(task_id)
            if session_id is not None and snapshot.session_id != session_id:
                return None
            if snapshot.state in (STOPPING, STOPPED, INTERRUPTED) or not snapshot.appends:
                return None
            route = plan_route(snapshot) if plan_route else {}
            with self._lock:
                task = self._require(task_id)
                if task.session_id != snapshot.session_id or task.round != snapshot.round:
                    return None
                if task.state in (STOPPING, STOPPED, INTERRUPTED):
                    return None
                # Appends replace the list. A new message during inference changes the batch.
                if task.appends is not snapshot.appends:
                    continue
                merged = "\n".join(task.appends)
                ids = [r for r in task.append_requests if r]
                round_no = task.round + 1
                # Redo and in-flight handoff repeat the same work. Recheck the
                # original receipt in the worker, never persist related messages.
                context = []
                if task.source_type == "local_inbox" and task.pending_replay:
                    context = [*task.replay_context, *task.round_request_ids.get(task.round, [])]
                    context = [rid for rid in context if rid.startswith("req-local_inbox-")][-1:]
                self._change(
                    task,
                    **route,
                    appends=[], pending_route={},
                    append_requests=[],
                    images=task.pending_images, pending_images=[], files=task.pending_files, pending_files=[],
                    pending_replay=False, replay_context=context,
                    round=round_no,
                    result="" if task.round in task.round_reports else task.result,
                    error="" if task.round in task.round_reports else task.error,
                    verification={},
                    resume_pending=False,
                    round_request_ids={**task.round_request_ids, round_no: ids},
                    state=RUNNING,
                    updated_at=time.time(),
                )
                return merged

    def mark_running(self, task_id: str) -> Task:
        with self._lock:
            task = self._require(task_id)
            if task.state in (QUEUED, RUNNING):
                now = time.time()
                self._change(task, state=RUNNING, started_at=task.started_at or now, updated_at=now)
            return task

    def begin_stop(self, task_id: str) -> Task:
        """接受停止请求并清除未执行的追加输入。"""
        with self._lock:
            task = self._require(task_id)
            if task.state in (QUEUED, RUNNING):
                self._change(task, state=STOPPING, appends=[], append_requests=[], pending_images=[], pending_files=[],
                             pending_replay=False, pending_route={}, updated_at=time.time())
            return task

    def finish_stop(self, task_id: str) -> Task:
        """Worker 退出后确认停止。重复请求保持原来的状态。"""
        with self._lock:
            task = self._require(task_id)
            if task.state == STOPPING:
                self._change(task, state=STOPPED, updated_at=time.time())
            return task

    def stop(self, task_id: str) -> Task:
        """人显式停止（dsh: stopTicket —— withdraws the Mandate）。

        区别于 failed：stopped 是人的决定，不是事故。stopped 任务不能被 append
        恢复（main 层拒绝），除非人重新派发新任务。
        """
        with self._lock:
            task = self._require(task_id)
            if task.state in (QUEUED, RUNNING, STOPPING):
                self._change(task, state=STOPPED, appends=[], append_requests=[], pending_images=[], pending_files=[],
                             pending_replay=False, pending_route={}, updated_at=time.time())
            return task

    def judge(self, task_id: str, verdict: str) -> Task:
        """人对已结束任务的裁决（accept / reject）。

        这是人的动作，不是 worker 的：worker 只负责汇报终态，谁的结果算数由人决定。
        reject 不在这里重开任务——那是 main 层用 append 做的，职责分开。
        """
        if verdict not in ("accepted", "rejected"):
            raise ValueError(f"bad verdict: {verdict}")
        with self._lock:
            task = self._require(task_id)
            if task.state not in TERMINAL:
                raise ValueError(f"task {task_id} is still running")
            self._change(task, verdict=verdict, updated_at=time.time())
            return task

    def set_archived(self, task_id: str, archived: bool = True, *, require_terminal: bool = False) -> Task:
        """归档或取消归档任务（不影响产物与记忆，只调整工作台活跃列表）。"""
        with self._lock:
            task = self._require(task_id)
            if archived and require_terminal and (task.state not in TERMINAL or task.appends):
                raise ValueError("仅可归档已结束的任务")
            if archived and task.state == WAITING:
                raise ValueError("请先回答任务中的问题，再归档")
            self._change(task, archived=bool(archived), updated_at=time.time())
            return task

    def archive_completed(self, *, eligible=None) -> list[str]:
        """Legacy callers archive terminal tasks. The desktop supplies a stricter
        predicate checked under the same lock as the write, including the round.
        """
        archived_ids: list[str] = []
        with self._lock:
            now = time.time()
            for task in self._tasks.values():
                if task.archived or task.state not in TERMINAL:
                    continue
                if eligible is not None and not eligible(task):
                    continue
                self._change(task, archived=True, updated_at=now)
                archived_ids.append(task.id)
        return archived_ids

    def report(self, task_id: str, ok: bool, output: str, workspace: str = "",
               artifacts: list | None = None, *, round_request: str = "", actual_model: str = "",
               round_no: int | None = None, session_id: str | None = None,
               sources: list[dict] | None = None) -> Task | None:
        """worker 终态汇报（dsh Engine.report 的简化：只有 succeeded / failed）。"""
        with self._lock:
            task = self._require(task_id)
            if session_id is not None and session_id != task.session_id:
                return None
            if round_no is not None and task.round != round_no:
                raise ValueError("worker reported a different round")
            if task.state in (QUEUED, RUNNING):
                report = {"ok": ok, "output": output, "request": round_request, "finished_at": time.time(),
                          "model": task.model, "actual_model": actual_model,
                          "route_meta": task.route_meta,
                          "tier": task.tier, "routing_mode": task.routing_mode, "routing_reason": task.routing_reason,
                          "runtime": task.runtime, "workspace": task.workspace or workspace}
                if question := task.round_reports.get(task.round - 1, {}).get("question"):
                    report["reply_to"] = question[:500]
                host = (task.dispatch.get("binding") or {}).get("host")
                alias = (task.dispatch.get("binding") or {}).get("verified_alias")
                if alias:
                    report["verified_alias"] = alias
                if host:
                    report["provider_host"] = host
                if sources is not None:
                    report["sources"] = copy.deepcopy(sources)
                self._change(
                    task,
                    round_reports={**task.round_reports, task.round: report},
                    workspace=task.workspace or workspace,
                    state=COMPLETED if ok else FAILED,
                    result=output if ok else "",
                    error="" if ok else output,
                    round_artifacts=(task.round_artifacts if artifacts is None else
                                     {**task.round_artifacts, task.round: copy.deepcopy(artifacts)}),
                    updated_at=time.time(),
                )
            return task

    def finished_round(self, task_id: str, round_no: int) -> Optional[Task]:
        """读取指定轮的回报。旧数据库只允许回退到同一轮的终态。"""
        with self._lock:
            task = self._require(task_id)
            report = task.round_reports.get(round_no)
            if report is None:
                if task.round == round_no and task.state in (COMPLETED, FAILED):
                    return copy.deepcopy(task)
                return None
            if report.get("question"):
                return None
            ok = report["ok"]
            return replace(
                task, round=round_no, state=COMPLETED if ok else FAILED,
                result=report["output"] if ok else "", error="" if ok else report["output"],
                workspace=report["workspace"], runtime=report["runtime"], model=report.get("model", task.model),
                tier=report.get("tier", task.tier), routing_mode=report.get("routing_mode", task.routing_mode),
                route_meta=report.get("route_meta", {}),
                routing_reason=report.get("routing_reason", task.routing_reason),
                question="", appends=[], append_requests=[], verification={},
                images=list(task.images) if task.round == round_no else [], pending_images=[], pending_replay=False,
                files=list(task.files) if task.round == round_no else [], pending_files=[],
                replay_context=list(task.replay_context) if task.round == round_no else [],
                round_reports={round_no: dict(report)},
                round_request_ids={round_no: list(task.round_request_ids.get(round_no, []))},
                round_artifacts={round_no: copy.deepcopy(task.round_artifacts.get(round_no, []))},
            )

    def await_answer(self, task_id: str, round_no: int, question: str, text: str) -> bool:
        """旧轮的迟到提问不得暂停新轮。记下已提问标记，重启时也不能补发成功。"""
        with self._lock:
            task = self._require(task_id)
            if (task.round != round_no or task.state not in (COMPLETED, FAILED)
                    or task.appends or not question.strip()):
                return False
            report = {**task.round_reports.get(round_no, {}), "question": question, "text": text}
            self._change(task, state=WAITING, question=question, archived=False, verdict="",
                         round_reports={**task.round_reports, round_no: report},
                         updated_at=time.time())
            return True

    def record_verification(self, task_id: str, round_no: int, verification: dict) -> None:
        with self._lock:
            task = self._require(task_id)
            if task.round == round_no and task.state in (COMPLETED, FAILED):
                self._change(task, verification=verification)

    def set_round_artifacts(self, task_id: str, round_no: int, artifacts: list) -> None:
        """记下某一轮权威产物清单（keyed by task+round，绝不污染其它轮）。"""
        with self._lock:
            task = self._require(task_id)
            if task.state not in (STOPPING, STOPPED, INTERRUPTED):
                self._change(
                    task,
                    round_artifacts={**task.round_artifacts, round_no: list(artifacts or [])},
                )

    def has_appends(self, task_id: str) -> bool:
        with self._lock:
            return bool(self._require(task_id).appends)

    # ---- queries（对应 dsh Store 的 read 面） ----
    def worker_snapshot(self, task_id: str) -> Task:
        """Capture runtime and session together even during concurrent handoff."""
        with self._lock:
            return copy.copy(self._require(task_id))

    def get(self, task_id: str) -> Task:
        with self._lock:
            return self._require(task_id)

    def snapshot(self) -> list[Task]:
        with self._lock:
            return list(self._tasks.values())

    def _require(self, task_id: str) -> Task:
        task = self._tasks.get(task_id)
        if task is None:
            raise KeyError(f"unknown task: {task_id}")
        return task


# 每任务串行、跨任务并行（dsh 的 WorkerSlots 简化）：一个调度回调类型
LaunchFn = Callable[[Task], None]
