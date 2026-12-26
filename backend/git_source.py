"""GitHub & Enterprise Git (GitLab / GHE) trigger sources for Final Agent.

Stores user configuration and candidate dispositions in `~/.fa/git_triggers.json` (0600).
Read-only by default: pulls PRs / MRs / Issues for confirmation in the unified Trigger Inbox,
never posts comments, merges, or mutates remote repositories automatically.
"""
from __future__ import annotations

import datetime as _dt
import json
import os
import re
import shutil
import subprocess
import threading
import time
import urllib.error
import urllib.parse
import urllib.request
from pathlib import Path
from typing import Any, Optional

from settings_storage import write_settings

DEFAULT_GIT_TRIGGERS_PATH = Path.home() / ".fa" / "git_triggers.json"

PROVIDER_LABELS = {
    "gitlab": "GitLab",
    "ghe": "GitHub Enterprise",
}


def _iso_to_ts_ms(iso: str) -> int:
    if not iso:
        return 0
    try:
        s = iso.strip().replace("Z", "+00:00")
        return int(_dt.datetime.fromisoformat(s).timestamp() * 1000)
    except Exception:
        return 0


def _format_time_label(ts_ms: int) -> str:
    if ts_ms <= 0:
        return ""
    dt = _dt.datetime.fromtimestamp(ts_ms / 1000.0)
    now = _dt.datetime.now()
    if dt.date() == now.date():
        return dt.strftime("%H:%M")
    if dt.date() == (now.date() - _dt.timedelta(days=1)):
        return dt.strftime("昨天 %H:%M")
    if dt.year == now.year:
        return dt.strftime("%m-%d %H:%M")
    return dt.strftime("%Y-%m-%d %H:%M")


def _relative_time_zh(ts_ms: int) -> str:
    if ts_ms <= 0:
        return ""
    diff = max(0, int(time.time() - ts_ms / 1000.0))
    if diff < 60:
        return "刚刚"
    if diff < 3600:
        return f"{diff // 60} 分钟前"
    if diff < 86400:
        return f"{diff // 3600} 小时前"
    days = diff // 86400
    if days < 30:
        return f"{days} 天前"
    return f"{days // 30} 个月前"


def _default_github_cfg() -> dict[str, Any]:
    return {
        "enabled": False,
        "repos": ["chenyu-dev25/final-agent"],
        "events": {
            "reviewRequests": True,
            "assigned": True,
            "mentions": True,
            "ciFailures": False,
        },
        "useGhCli": True,
        "token": "",
        "pollSeconds": 60,
        "defaultRuntime": "default",
    }


def _default_enterprise_cfg() -> dict[str, Any]:
    return {
        "enabled": False,
        "provider": "gitlab",  # gitlab | ghe
        "baseUrl": "https://gitlab.com",
        "repos": [],
        "events": {
            "reviewRequests": True,
            "assigned": True,
            "mentions": True,
        },
        "useCli": True,
        "token": "",
        "pollSeconds": 60,
        "defaultRuntime": "default",
    }


_CI_TITLE = re.compile(r"(?:\bCI\b|流水线|持续集成).{0,20}(?:fail(?:ed|ure)?|失败)|"
                       r"(?:fail(?:ed|ure)?|失败).{0,20}(?:\bCI\b|流水线|持续集成)", re.I)


def _github_event_enabled(candidate, events):
    """Only classify the PR/Issue records already received. No extra API access."""
    title = candidate.get("title") or candidate.get("snippet") or ""
    if _CI_TITLE.search(title):
        return events.get("ciFailures", False)
    if candidate.get("kind") == "PR":
        return events.get("reviewRequests", True)
    return events.get("mentions", True)


def _find_cli(name: str) -> str:
    found = shutil.which(name)
    if found:
        return found
    for prefix in ("/opt/homebrew/bin", "/usr/local/bin", "/usr/bin"):
        p = os.path.join(prefix, name)
        if os.path.isfile(p) and os.access(p, os.X_OK):
            return p
    return ""


def _parse_repo_list(val: Any) -> list[str]:
    if isinstance(val, str):
        items = [x.strip() for x in val.replace("，", ",").replace("\n", ",").split(",")]
    elif isinstance(val, list):
        items = [str(x).strip() for x in val]
    else:
        return []
    out: list[str] = []
    seen: set[str] = set()
    for it in items:
        if it and it not in seen:
            seen.add(it)
            out.append(it)
    return out


class GitTriggerSource:
    """Thread-safe manager for GitHub and Enterprise Git trigger sources."""

    def __init__(self, *, state_path: Optional[Path | str] = None) -> None:
        self._lock = threading.RLock()
        self._sync_lock = threading.Lock()
        env_path = os.environ.get("FA_GIT_TRIGGERS_PATH")
        self._path = Path(state_path or env_path or DEFAULT_GIT_TRIGGERS_PATH).expanduser()
        self._state: dict[str, Any] = {
            "github": _default_github_cfg(),
            "enterprise_git": _default_enterprise_cfg(),
            "actions": {},  # candidate_id -> {status, note, task_id, runtime, acted_at}
            "cached_candidates": [],
        }
        self._last_sync: dict[str, float] = {"github": 0.0, "enterprise_git": 0.0}
        self._last_error: dict[str, str] = {"github": "", "enterprise_git": ""}
        self._load()

    def _load(self) -> None:
        try:
            if self._path.is_file():
                raw = json.loads(self._path.read_text(encoding="utf-8"))
                if isinstance(raw, dict):
                    if isinstance(raw.get("github"), dict):
                        gh = _default_github_cfg()
                        gh.update(raw["github"])
                        if isinstance(raw["github"].get("events"), dict):
                            ev = dict(_default_github_cfg()["events"])
                            ev.update(raw["github"]["events"])
                            gh["events"] = ev
                        self._state["github"] = gh
                    if isinstance(raw.get("enterprise_git"), dict):
                        eg = _default_enterprise_cfg()
                        eg.update(raw["enterprise_git"])
                        if isinstance(raw["enterprise_git"].get("events"), dict):
                            ev = dict(_default_enterprise_cfg()["events"])
                            ev.update(raw["enterprise_git"]["events"])
                            eg["events"] = ev
                        self._state["enterprise_git"] = eg
                    if isinstance(raw.get("actions"), dict):
                        self._state["actions"] = dict(raw["actions"])
                    if isinstance(raw.get("cached_candidates"), list):
                        self._state["cached_candidates"] = list(raw["cached_candidates"])
        except Exception:
            pass

    def _save(self, **updates) -> None:
        state = {**self._state, **updates}
        write_settings(self._path, state)
        self._state = state

    # ---- public config -----------------------------------------------------
    def get_config(self, source: str) -> dict[str, Any]:
        with self._lock:
            key = "enterprise_git" if source in ("enterprise_git", "enterprise-git") else "github"
            cfg = dict(self._state[key])
            tok = str(cfg.pop("token", "") or "")
            cfg["hasToken"] = bool(tok)
            cfg["lastSyncAt"] = self._last_sync.get(key, 0.0)
            cfg["lastError"] = self._last_error.get(key, "")
            if key == "github":
                cfg["cliPath"] = _find_cli("gh")
                cfg["cliAvailable"] = bool(cfg["cliPath"])
            else:
                cfg["cliPath"] = ""
                cfg["cliAvailable"] = bool(cfg["cliPath"])
                cfg["providerLabel"] = PROVIDER_LABELS.get(cfg.get("provider", "gitlab"), "企业 Git")
            return cfg

    def update_config(self, source: str, patch: dict[str, Any]) -> dict[str, Any]:
        with self._lock:
            key = "enterprise_git" if source in ("enterprise_git", "enterprise-git") else "github"
            cfg = dict(self._state[key])
            p = patch or {}
            if "enabled" in p:
                cfg["enabled"] = bool(p["enabled"])
            if "repos" in p:
                cfg["repos"] = _parse_repo_list(p["repos"])
            if "events" in p and isinstance(p["events"], dict):
                ev = dict(cfg.get("events") or {})
                for ek, ev_val in p["events"].items():
                    if ek in ev:
                        ev[ek] = bool(ev_val)
                cfg["events"] = ev
            if "pollSeconds" in p:
                try:
                    cfg["pollSeconds"] = max(15, min(600, int(p["pollSeconds"])))
                except Exception:
                    pass
            if "defaultRuntime" in p:
                rt = str(p["defaultRuntime"] or "default").strip().lower()
                if rt in ("default", "pi", "claude", "codex"):
                    cfg["defaultRuntime"] = rt
            if "token" in p:
                # Empty string means "keep existing" unless clearToken=True
                tok_val = str(p["token"] or "").strip()
                if tok_val:
                    cfg["token"] = tok_val
            if p.get("clearToken"):
                cfg["token"] = ""
            if key == "github":
                if "useGhCli" in p:
                    cfg["useGhCli"] = bool(p["useGhCli"])
            else:
                if "useCli" in p:
                    cfg["useCli"] = bool(p["useCli"])
                if "provider" in p:
                    prov = str(p["provider"] or "gitlab").strip().lower()
                    if prov in PROVIDER_LABELS:
                        cfg["provider"] = prov
                if "baseUrl" in p:
                    bu = str(p["baseUrl"] or "").strip().rstrip("/")
                    if bu:
                        cfg["baseUrl"] = bu
            self._save(**{key: cfg})
            return self.get_config(key)

    # ---- connection test ---------------------------------------------------
    def test_connection(self, source: str) -> dict[str, Any]:
        key = "enterprise_git" if source in ("enterprise_git", "enterprise-git") else "github"
        with self._lock:
            cfg = dict(self._state[key])

        if key == "github":
            tok = str(cfg.get("token") or "").strip()
            if cfg.get("useGhCli", True):
                gh = _find_cli("gh")
                if gh:
                    try:
                        proc = subprocess.run(
                            [gh, "api", "user", "--jq", ".login"],
                            capture_output=True, text=True, timeout=8,
                        )
                        if proc.returncode == 0 and proc.stdout.strip():
                            return {"ok": True, "via": "gh", "account": proc.stdout.strip(), "message": f"gh CLI 已登录：{proc.stdout.strip()}"}
                    except Exception as exc:
                        if not tok:
                            return {"ok": False, "via": "gh", "message": f"gh CLI 检测失败：{exc}"}
            if tok:
                try:
                    req = urllib.request.Request(
                        "https://api.github.com/user",
                        headers={"Authorization": f"Bearer {tok}", "Accept": "application/vnd.github+json", "User-Agent": "FinalAgent"},
                    )
                    with urllib.request.urlopen(req, timeout=8) as resp:
                        data = json.loads(resp.read().decode("utf-8"))
                    login = data.get("login") or "已认证"
                    return {"ok": True, "via": "token", "account": login, "message": f"GitHub Token 有效：{login}"}
                except Exception as exc:
                    return {"ok": False, "via": "token", "message": f"GitHub Token 验证失败：{exc}"}
            return {"ok": False, "via": "none", "message": "未检测到已登录的 gh CLI，且未填写 Personal Access Token"}

        # Enterprise Git
        prov = cfg.get("provider") or "gitlab"
        base_url = (cfg.get("baseUrl") or "https://gitlab.com").rstrip("/")
        tok = str(cfg.get("token") or "").strip()
        if tok:
            api_url = f"{base_url}/api/v4/user" if prov == "gitlab" else f"{base_url}/api/v3/user"
            hdrs = {"PRIVATE-TOKEN": tok, "User-Agent": "FinalAgent"} if prov == "gitlab" else {
                "Authorization": f"Bearer {tok}", "Accept": "application/vnd.github+json", "User-Agent": "FinalAgent"
            }
            try:
                req = urllib.request.Request(api_url, headers=hdrs)
                with urllib.request.urlopen(req, timeout=8) as resp:
                    data = json.loads(resp.read().decode("utf-8"))
                user = data.get("username") or data.get("login") or data.get("name") or "已认证"
                return {"ok": True, "via": "token", "account": user, "message": f"{PROVIDER_LABELS.get(prov, '企业 Git')} Token 有效：{user}"}
            except Exception as exc:
                return {"ok": False, "via": "token", "message": f"连接 {base_url} 失败：{exc}"}
        return {"ok": False, "via": "none", "message": f"请填写 {PROVIDER_LABELS.get(prov, '企业 Git')} Access Token"}

    # ---- sync --------------------------------------------------------------
    def _gh_api_get(self, path: str, token: str, use_cli: bool) -> Any:
        if use_cli:
            gh = _find_cli("gh")
            if gh:
                proc = subprocess.run([gh, "api", path], capture_output=True, text=True, timeout=12)
                if proc.returncode == 0 and proc.stdout.strip():
                    return json.loads(proc.stdout)
        if token:
            url = f"https://api.github.com/{path.lstrip('/')}"
            req = urllib.request.Request(
                url,
                headers={"Authorization": f"Bearer {token}", "Accept": "application/vnd.github+json", "User-Agent": "FinalAgent"},
            )
            with urllib.request.urlopen(req, timeout=12) as resp:
                return json.loads(resp.read().decode("utf-8"))
        return None

    def _sync_github(self, cfg: dict[str, Any]) -> list[dict[str, Any]]:
        if not cfg.get("enabled"):
            return []
        tok = str(cfg.get("token") or "").strip()
        use_cli = bool(cfg.get("useGhCli", True))
        repos = cfg.get("repos") or []
        out: list[dict[str, Any]] = []
        seen_ids: set[str] = set()

        def _absorb(items: list[dict[str, Any]], repo_fallback: str = "") -> None:
            for it in items:
                if not isinstance(it, dict):
                    continue
                html_url = str(it.get("html_url") or "")
                num = it.get("number") or 0
                is_pr = "pull_request" in it or "/pull/" in html_url
                repo = repo_fallback
                if not repo:
                    repo_url = str(it.get("repository_url") or "")
                    if "/repos/" in repo_url:
                        repo = repo_url.split("/repos/", 1)[1]
                cid = f"gh-{repo.replace('/', '-')}-{num}" if repo and num else f"gh-{it.get('id', len(out))}"
                if cid in seen_ids:
                    continue
                seen_ids.add(cid)
                title = str(it.get("title") or "").strip()
                body = str(it.get("body") or "").strip()
                user = (it.get("user") or {}).get("login") or "github"
                ts_ms = _iso_to_ts_ms(str(it.get("updated_at") or it.get("created_at") or ""))
                kind = "PR" if is_pr else "Issue"
                snippet = f"[{kind} #{num}] {title}" if num else title
                full_text = f"{snippet}\n{body[:360]}" if body else snippet
                if html_url:
                    full_text = f"{full_text}\n{html_url}"
                out.append({
                    "id": cid,
                    "source": "github",
                    "sourceLabel": "GitHub",
                    "kind": kind,
                    "number": num,
                    "status": "pending",
                    "sender": user,
                    "groupId": repo,
                    "groupName": repo or "GitHub",
                    "direct": False,
                    "mentioned": True,
                    "sessionId": f"github:{repo}#{num}",
                    "messageId": str(it.get("id") or cid),
                    "title": title,
                    "url": html_url,
                    "text": full_text,
                    "snippet": snippet,
                    "attachments": [{"index": 0, "type": "link", "name": f"{kind} #{num} · {title}", "url": html_url, "size": 0, "sizeLabel": ""}] if html_url else [],
                    "messages": [{
                        "id": str(it.get("id") or cid),
                        "sender": user,
                        "timestamp": ts_ms,
                        "timeLabel": _format_time_label(ts_ms),
                        "text": full_text,
                        "attachments": [],
                    }],
                    "messageCount": 1,
                    "timestamp": ts_ms,
                    "firstTimestamp": ts_ms,
                    "timeLabel": _format_time_label(ts_ms),
                    "firstTimeLabel": _format_time_label(ts_ms),
                    "createdAt": str(it.get("created_at") or ""),
                    "note": "",
                    "taskId": "",
                    "runtime": "",
                })

        try:
            for repo in repos[:6]:
                data = self._gh_api_get(f"repos/{repo}/issues?state=open&per_page=15", tok, use_cli)
                if not isinstance(data, list):
                    raise ValueError("未能获取 GitHub 候选")
                _absorb(data, repo_fallback=repo)
            self._last_error["github"] = ""
        except Exception:
            self._last_error["github"] = "未能读取 GitHub，请检查连接和仓库权限"
        return out

    def _sync_enterprise_git(self, cfg: dict[str, Any]) -> list[dict[str, Any]]:
        if not cfg.get("enabled"):
            return []
        prov = cfg.get("provider") or "gitlab"
        base_url = (cfg.get("baseUrl") or "https://gitlab.com").rstrip("/")
        tok = str(cfg.get("token") or "").strip()
        repos = cfg.get("repos") or []
        label = PROVIDER_LABELS.get(prov, "企业 Git")
        out: list[dict[str, Any]] = []
        try:
            if tok and prov == "gitlab":
                for repo in repos[:6]:
                    enc = urllib.parse.quote(repo, safe="")
                    url = f"{base_url}/api/v4/projects/{enc}/merge_requests?state=opened&per_page=15"
                    req = urllib.request.Request(url, headers={"PRIVATE-TOKEN": tok, "User-Agent": "FinalAgent"})
                    with urllib.request.urlopen(req, timeout=12) as resp:
                        items = json.loads(resp.read().decode("utf-8"))
                    if not isinstance(items, list):
                        raise ValueError("合并请求格式异常")
                    for it in items:
                        iid = it.get("iid") or it.get("id") or 0
                        cid = f"eg-{repo.replace('/', '-')}-{iid}"
                        title = str(it.get("title") or "").strip()
                        desc = str(it.get("description") or "").strip()
                        web_url = str(it.get("web_url") or "")
                        author = (it.get("author") or {}).get("username") or (it.get("author") or {}).get("name") or "git"
                        ts_ms = _iso_to_ts_ms(str(it.get("updated_at") or it.get("created_at") or ""))
                        snippet = f"[MR !{iid}] {title}"
                        full_text = f"{snippet}\n{desc[:360]}" if desc else snippet
                        if web_url:
                            full_text = f"{full_text}\n{web_url}"
                        out.append({
                            "id": cid,
                            "source": "enterprise_git",
                            "sourceLabel": label,
                            "kind": "MR",
                            "number": iid,
                            "status": "pending",
                            "sender": author,
                            "groupId": repo,
                            "groupName": repo,
                            "direct": False,
                            "mentioned": True,
                            "sessionId": f"eg:{repo}!{iid}",
                            "messageId": cid,
                            "title": title,
                            "url": web_url,
                            "text": full_text,
                            "snippet": snippet,
                            "attachments": [{"index": 0, "type": "link", "name": f"MR !{iid} · {title}", "url": web_url, "size": 0, "sizeLabel": ""}] if web_url else [],
                            "messages": [{
                                "id": cid,
                                "sender": author,
                                "timestamp": ts_ms,
                                "timeLabel": _format_time_label(ts_ms),
                                "text": full_text,
                                "attachments": [],
                            }],
                            "messageCount": 1,
                            "timestamp": ts_ms,
                            "firstTimestamp": ts_ms,
                            "timeLabel": _format_time_label(ts_ms),
                            "firstTimeLabel": _format_time_label(ts_ms),
                            "createdAt": str(it.get("created_at") or ""),
                            "note": "",
                            "taskId": "",
                            "runtime": "",
                        })
            else:
                raise ValueError("当前来源无法同步")
            self._last_error["enterprise_git"] = ""
        except Exception:
            self._last_error["enterprise_git"] = "未能读取企业 Git，请检查平台、连接和仓库权限"
        return out

    def sync(self, *, source: str = "all") -> dict[str, Any]:
        # Serialize source reads without blocking ordinary local list/config calls.
        with self._sync_lock:
            return self._sync_sources(source)

    def _sync_sources(self, source: str) -> dict[str, Any]:
        if source == "enterprise-git":
            source = "enterprise_git"
        readers = {"github": self._sync_github, "enterprise_git": self._sync_enterprise_git}
        with self._lock:
            configs = {k: self._state[k] for k in readers if source in ("all", k)}
        fetched = {k: readers[k](config) for k, config in configs.items()}
        with self._lock:
            # Failed or stale reads must never replace a previously usable inbox.
            ready = {k for k, config in configs.items() if self._state[k] is config and
                     (not config["enabled"] or not self._last_error[k])}
            if ready:
                rows = [c for c in self._state["cached_candidates"] if c.get("source") not in ready]
                rows.extend(c for k in configs if k in ready for c in fetched[k])
                self._save(cached_candidates=rows)
                for k in ready:
                    self._last_sync[k] = time.time()
            return {"synced": bool(configs) and len(ready) == len(configs), "count": len(self._state["cached_candidates"])}

    def list_candidates(self, *, source: str = "all") -> list[dict[str, Any]]:
        with self._lock:
            actions = self._state.get("actions") or {}
            out: list[dict[str, Any]] = []
            for base in self._state.get("cached_candidates") or []:
                if source != "all" and base.get("source") != source:
                    continue
                c = dict(base)
                act = actions.get(str(c["id"]))
                if isinstance(act, dict):
                    if act.get("status") in ("pending", "confirmed", "ignored"):
                        c["status"] = act["status"]
                    if "note" in act and act["note"] is not None:
                        c["note"] = str(act["note"])
                    if act.get("task_id"):
                        c["taskId"] = str(act["task_id"])
                    if act.get("runtime"):
                        c["runtime"] = str(act["runtime"])
                # Filter at read time. Toggling a preference never destroys a
                # receipt or requires a second sync to restore a hidden item.
                if (c.get("source") == "github" and c.get("status") == "pending"
                        and not _github_event_enabled(c, self._state["github"]["events"])):
                    continue
                c["relativeTime"] = _relative_time_zh(int(c.get("timestamp") or 0))
                out.append(c)
            out.sort(key=lambda x: int(x.get("timestamp") or 0), reverse=True)
            return out

    def get_candidate(self, candidate_id: str) -> Optional[dict[str, Any]]:
        cid = str(candidate_id)
        for c in self.list_candidates(source="all"):
            if str(c.get("id")) == cid:
                return c
        return None

    def mark_ignored(self, candidate_id: str) -> Optional[dict[str, Any]]:
        c = self.get_candidate(candidate_id)
        if c is None:
            return None
        with self._lock:
            acts = self._state.setdefault("actions", {})
            prev = dict(acts.get(str(c["id"])) or {})
            prev["status"] = "ignored"
            prev["acted_at"] = time.time()
            self._save(actions={**acts, str(c["id"]): prev})
        return self.get_candidate(candidate_id)

    def set_note(self, candidate_id: str, note: str) -> Optional[dict[str, Any]]:
        c = self.get_candidate(candidate_id)
        if c is None:
            return None
        with self._lock:
            acts = self._state.setdefault("actions", {})
            prev = dict(acts.get(str(c["id"])) or {})
            prev["note"] = str(note or "").strip()
            self._save(actions={**acts, str(c["id"]): prev})
        return self.get_candidate(candidate_id)

    def mark_confirmed(self, candidate_id: str, *, task_id: str, runtime: str, note: str = "") -> Optional[dict[str, Any]]:
        c = self.get_candidate(candidate_id)
        if c is None:
            return None
        with self._lock:
            acts = self._state.setdefault("actions", {})
            prev = dict(acts.get(str(c["id"])) or {})
            prev["status"] = "confirmed"
            prev["task_id"] = task_id
            prev["runtime"] = runtime
            if note and str(note).strip():
                prev["note"] = str(note).strip()
            prev["acted_at"] = time.time()
            try:
                self._save(actions={**acts, str(c["id"]): prev})
            except OSError:
                # The task is already launched. Preserve its identity in this
                # session so another click cannot dispatch it twice.
                acts[str(c["id"])] = prev
                raise
        return self.get_candidate(candidate_id)

    def build_execution_prompt(self, candidate: dict[str, Any], note: str = "") -> tuple[str, str]:
        src_label = candidate.get("sourceLabel") or "Git"
        repo = candidate.get("groupName") or ""
        kind = candidate.get("kind") or "Issue"
        num = candidate.get("number") or ""
        title_raw = candidate.get("title") or candidate.get("snippet") or ""
        title = f"[{src_label} · {repo}] {kind} #{num}: {title_raw[:48]}"
        eff_note = (note or candidate.get("note") or "").strip()
        lines = [
            title,
            "",
            f"【{src_label} 候选任务上下文】",
            f"- 仓库：{repo}",
            f"- 类型：{kind} #{num}",
            f"- 发起人：{candidate.get('sender') or 'unknown'}",
        ]
        if candidate.get("url"):
            lines.append(f"- 链接：{candidate['url']}")
        lines.extend(["", "【原始内容】", candidate.get("text") or ""])
        if eff_note:
            lines.extend(["", "【用户补充说明】", eff_note])
        lines.extend([
            "",
            "【执行要求】",
            "- 请直接针对上述 PR / MR / Issue 给出排查结论、代码改动建议或评审意见。",
            "- 本通道默认只读：请勿自动向远端仓库发表评论、合并或 push，除非用户在对话中明确确认。",
        ])
        return title, "\n".join(lines)
