"""One isolated CLI turn per model. Only the loopback bridge holds the upstream key."""
from __future__ import annotations

import http.client
import json
import os
from pathlib import Path
import secrets
import subprocess
import tempfile
import threading
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from urllib.parse import urlencode, urlsplit

import adapters
import cc_switch
import model_catalog
import runtime_protocols as protocols

_LIMIT = 2 * 1024 * 1024
_slots = threading.BoundedSemaphore(2)
_TIMEOUT = 45
# Reasoning tokens also count toward the output limit on many chat endpoints.
_OUTPUT_LIMIT = 512


def _request(profile, suffix, payload=None, rt='pi'):
    """Never follow redirects or return provider diagnostics, which may echo credentials."""
    url = urlsplit(profile["url"])
    client = protocols.connection(url, 32)
    try:
        headers = {**protocols.headers(rt, profile["key"]), "Content-Type": "application/json"}
        client.request("GET" if payload is None else "POST", url.path + suffix, payload, headers)
        response = client.getresponse()
        if response.status != 200:
            if response.status in (401, 403):
                return "auth", b""
            return {404: "missing", 429: "limited", 402: "balance"}.get(response.status, "rejected"), b""
        raw = response.read(_LIMIT + 1)
        if not raw or len(raw) > _LIMIT:
            return "invalid", b""
        return "ok", raw
    except TimeoutError:
        return "timeout", b""
    except (http.client.HTTPException, OSError, ValueError):
        return "network", b""
    finally:
        client.close()


def models(profile):
    """Discover visible IDs. Follow cursors only on the configured endpoint."""
    host = urlsplit(profile["url"]).hostname
    client = {"api.anthropic.com": "claude", "generativelanguage.googleapis.com": "gemini"}.get(host, "pi")
    ids, skipped, seen = {}, set(), set()
    suffix = "/models"
    if host in ("api.siliconflow.cn", "api.siliconflow.com"):
        # Their unfiltered entries do not identify image, audio or embedding models.
        suffix += "?type=text&sub_type=chat"
    try:
        while suffix and len(seen) < 20:
            if suffix in seen:
                break
            seen.add(suffix)
            status, raw = _request(profile, suffix, rt=client)
            if status != "ok":
                return {"status": status, "models": []}
            page = json.loads(raw)
            items = page.get("data", page.get("models"))
            if not isinstance(items, list):
                break
            for item in items:
                if not isinstance(item, dict):
                    continue
                mid = item.get("id")
                if not mid and isinstance(item.get("name"), str):
                    mid = item["name"].removeprefix("models/")
                if not model_catalog.valid_id(mid) or profile["key"] in mid:
                    continue
                ids[mid] = None
                kind = str(item.get("type") or item.get("task") or "").lower()
                methods = item.get("supportedGenerationMethods")
                if kind in {"embedding", "embeddings", "rerank", "reranker", "image", "audio",
                            "text-to-image", "text-to-speech", "speech-to-text", "video"} or (
                        isinstance(methods, list) and "generateContent" not in methods
                        and "streamGenerateContent" not in methods):
                    skipped.add(mid)
            cursor = page.get("nextPageToken") or (page.get("has_more") and page.get("last_id"))
            if not cursor:
                if ids and not page.get("has_more"):
                    return {"status": "ok", "models": list(ids), "nonChat": sorted(skipped)}
                break
            if not isinstance(cursor, str) or len(cursor) > 2048:
                break
            param = "pageToken" if page.get("nextPageToken") else "after_id"
            suffix = "/models?" + urlencode({param: cursor})
    except (AttributeError, ValueError, TypeError, RecursionError):
        pass
    return {"status": "invalid", "models": []}


def _receipt(raw, model):
    """Require a model receipt from the provider, not just the CLI's requested alias."""
    seen = False
    try:
        for line in raw.decode().splitlines():
            if not line.startswith("data:"):
                continue
            data = line[5:].strip()
            if data == "[DONE]":
                break
            event = json.loads(data)
            if event.get("error"):
                return "rejected"
            if event.get("model"):
                if event["model"] != model:
                    return "mismatch"
                seen = True
            for choice in event.get("choices", []):
                if choice.get("finish_reason") == "length":
                    return "truncated"
                delta = choice.get("delta") or {}
                if delta.get("tool_calls") or delta.get("function_call"):
                    return "invalid"
    except (AttributeError, TypeError, ValueError, RecursionError):
        return "invalid"
    return "ok" if seen else "unconfirmed"


def _native_receipt(raw, model, protocol):
    if protocol == "chat":
        return _receipt(raw, model)
    seen = False
    try:
        for line in raw.decode().splitlines():
            if not line.startswith("data:") or line[5:].strip() == "[DONE]":
                continue
            event = json.loads(line[5:])
            if event.get("error") or event.get("type") in ("error", "response.failed"):
                return "rejected"
            delta = event.get("delta")
            if event.get("type") == "response.incomplete" or (
                    isinstance(delta, dict) and delta.get("stop_reason") == "max_tokens"):
                return "truncated"
            if protocol == "generate":
                actual = event.get("modelVersion")
                for c in event.get("candidates", []):
                    if any("text" not in part or "functionCall" in part
                           for part in c.get("content", {}).get("parts", [])):
                        return "invalid"
            elif protocol == "messages":
                msg = event.get("message", {})
                actual = msg.get("model")
                if msg.get("content") or event.get("content_block", {}).get("type") not in (None, "text", "thinking"):
                    return "invalid"
            else:
                response = event.get("response", {})
                actual = response.get("model")
                for item in [event.get("item", {}), *response.get("output", [])]:
                    if item.get("type") not in (None, "message", "reasoning"):
                        return "invalid"
            if actual:
                if actual != model:
                    return "mismatch"
                seen = True
    except (AttributeError, TypeError, ValueError, RecursionError):
        return "invalid"
    return "ok" if seen else "unconfirmed"


def _probe_body(s, body):
    """An allowlist keeps system prompts, project data and tools out of verification."""
    protocol = "chat" if s.rt == "dsh-chat" else protocols.PROTOCOLS[s.rt]
    if protocol == "generate":
        messages = body["contents"]
    else:
        if body.get("model") != s.model or body.get("stream") is not True:
            raise ValueError()
        messages = body["input" if protocol == "responses" else "messages"]
    if not isinstance(messages, list):
        raise ValueError()
    # Clients can prepend environment messages. Reject auxiliary title/summary requests.
    def matches(m):
        content = m.get("content", m.get("parts"))
        if isinstance(content, list):
            return any(part.get("text", "").strip() == s.prompt for part in content)
        return isinstance(content, str) and content.strip() in (s.prompt, json.dumps(s.prompt))
    # Aider ask mode wraps the probe with a fixed no-files exchange and language hint.
    # Accept only the known wrapper. Only s.prompt is forwarded upstream.
    if s.rt == "aider":
        turns = [(m.get("role"), m.get("content")) for m in messages if m.get("role") != "system"]
        if turns[:2] == [("user", "I am not sharing the full contents of any files with you yet."),
                         ("assistant", "Ok.")]:
            turns = turns[2:]
        if len(turns) != 1 or turns[0][0] != "user" or not isinstance(turns[0][1], str):
            raise ValueError()
        content = turns[0][1].strip().removesuffix("\n\nReply in English.")
        messages = [dict(role="user", content=content)]
    users = [m for m in messages if m.get("role") == "user"]
    # DSH appends runtime metadata as a user turn. Never send that turn upstream.
    if (s.rt == "dsh-chat" and len(users) == 2
            and str(users[-1].get("content")).startswith("Current runtime context.")):
        users, messages = users[:-1], messages[:-1]
    if protocol == "chat" and (len(users) != 1 or users[0] != messages[-1]):
        raise ValueError()
    if not any(matches(m) for m in users):
        raise ValueError()
    if protocol == "generate":
        return dict(contents=[dict(role="user", parts=[dict(text=s.prompt)])],
                    generationConfig=dict(maxOutputTokens=_OUTPUT_LIMIT))
    if protocol == "responses":
        return dict(model=s.model, input=[dict(role="user", content=s.prompt)],
                    stream=True, store=False, max_output_tokens=_OUTPUT_LIMIT)
    cap = "max_completion_tokens" if "max_completion_tokens" in body else "max_tokens"
    return dict(model=s.model, messages=[dict(role="user", content=s.prompt)], stream=True, **{cap: _OUTPUT_LIMIT})


class _Bridge(BaseHTTPRequestHandler):
    """Relay exactly one matching turn. Suppress title requests, retries and tool use."""
    def log_message(self, *args):
        pass

    def do_POST(self):
        s = self.server
        if not protocols.matches(self, s.rt, s.token, s.model):
            return self.send_error(403)
        try:
            length = int(self.headers.get("Content-Length", "0"))
            if not 0 < length <= _LIMIT:
                return self.send_error(400)
            payload = _probe_body(s, json.loads(self.rfile.read(length)))
        except (KeyError, ValueError, TypeError, AttributeError, RecursionError):
            return self.send_error(400)
        with s.guard:
            if s.started:
                return self.send_error(400)
            s.started = True
        protocol = "chat" if s.rt == "dsh-chat" else protocols.PROTOCOLS[s.rt]
        convert = protocols.siliconflow(s.profile) and s.rt == "gemini"
        upstream = s.rt
        if convert:
            import gemini_chat
            upstream, protocol = "pi", "chat"
            payload = gemini_chat.request(payload, s.model)
        sf_chat = protocols.siliconflow(s.profile) and protocol == "chat"
        if sf_chat:
            payload["enable_thinking"] = False
        # The CLI gets only one answer. Only a truncated, tool-free probe may retry.
        for attempt in range(2):
            status, raw = _request(s.profile, protocols.endpoint(upstream, s.model), json.dumps(payload).encode(), upstream)
            s.status = _native_receipt(raw, s.model, protocol) if status == "ok" else status
            if not (sf_chat and s.status == "truncated" and attempt == 0):
                break
            payload["max_completion_tokens" if "max_completion_tokens" in payload else "max_tokens"] = 2 * _OUTPUT_LIMIT
        if s.status != "ok":
            return self.send_error(400)
        if convert:
            try:
                raw = b"".join(gemini_chat.stream(raw.splitlines(), s.model))
            except (ValueError, KeyError, TypeError, AttributeError):
                s.status = "invalid"
                return self.send_error(400)
        self.send_response(200)
        self.send_header("Content-Type", "text/event-stream")
        self.send_header("Content-Length", str(len(raw)))
        self.end_headers()
        self.wfile.write(raw)


def _run(binary, rt, model, home, bridge):
    env = dict(HOME=str(home), PATH=os.environ.get("PATH", os.defpath), TMPDIR=str(home),
               XDG_CONFIG_HOME=str(home / ".config"), XDG_DATA_HOME=str(home / ".local/share"),
               XDG_CACHE_HOME=str(home / ".cache"), LANG="en_US.UTF-8", NO_PROXY="127.0.0.1")
    if rt == "gemini":
        # Only this fresh, empty, FA-owned probe directory. Never trust a task workspace here.
        env["GEMINI_CLI_TRUST_WORKSPACE"] = "true"
    pid = bridge.profile["id"]
    url = f"http://127.0.0.1:{bridge.server_port}"
    arg = protocols.model_arg(rt, pid, model)
    prompt = bridge.prompt
    if rt in protocols.CUSTOM_PROVIDERS:
        config = cc_switch.provider_config(rt, dict(bridge.profile, url=url + "/v1", models=[model]))
    if rt == "pi":
        agent = home / ".pi/agent"
        agent.mkdir(parents=True)
        (agent / "models.json").write_text(json.dumps({"providers": {pid: config}}))
        env.update(PI_CODING_AGENT_DIR=str(agent), FA_EXECUTION_KEY=bridge.token,
                   PI_SKIP_VERSION_CHECK="1", PI_OFFLINE="1")
        cmd = [binary, "-p", "--mode", "json", "--no-session", "--no-tools", "--no-extensions",
               "--no-skills", "--model", arg, "--", prompt]
    elif rt == "opencode":
        config["options"]["apiKey"] = bridge.token
        inline = dict(provider={pid: config}, enabled_providers=[pid], model=arg, small_model=arg,
                      permission="deny", share="disabled", autoupdate=False)
        env.update(NPM_CONFIG_REGISTRY="http://127.0.0.1:1", BUN_CONFIG_REGISTRY="http://127.0.0.1:1",
                   BUN_CONFIG_NO_INSTALL="1", OPENCODE_DISABLE_PROJECT_CONFIG="1")
        # A capability probe must not load a parent project's Claude skills,
        # even when the system temporary directory is inside that project.
        env["OPENCODE_DISABLE_CLAUDE_CODE_SKILLS"] = "1"
        env.update(OPENCODE_CONFIG_CONTENT=json.dumps(inline), OPENCODE_DISABLE_AUTOUPDATE="1",
                   OPENCODE_DISABLE_MODELS_FETCH="1", OPENCODE_DISABLE_DEFAULT_PLUGINS="1")
        cmd = [binary, "run", "--format", "json", "--model", arg, "--", prompt]
    else:
        cmd = [binary, *{
            "codex": ["exec", "--json", "--ephemeral", "--skip-git-repo-check", "--sandbox", "read-only",
                      "--model", arg, "--", prompt],
            "claude": ["-p", "--bare", "--tools", "", "--no-session-persistence", "--model", arg,
                       "--output-format", "json", "--", prompt],
            "dsh": ["headless", "--json", "--", prompt],
            "gemini": ["--output-format", "stream-json", "--model", arg, "--prompt=" + prompt],
            "aider": ["--no-pretty", "--stream", "--no-show-release-notes", "--chat-language", "English", "--no-git", "--no-check-update", "--no-show-model-warnings",
                      "--edit-format", "ask", "--model", arg, "--message=" + prompt],
        }[rt]]
        if rt == "dsh" and protocols.dsh_chat(bridge.profile, model):
            bridge.rt = "dsh-chat"
            protocols.setup_dsh_chat(home / ".runtime", url, bridge.token, model, env, cmd, home, bridge.profile)
        else:
            protocols.setup(rt, home / ".runtime", url, bridge.token, model, env, cmd)
    with subprocess.Popen(cmd, cwd=home, env=env, start_new_session=True, stdin=subprocess.DEVNULL,
                          stdout=subprocess.PIPE, stderr=subprocess.DEVNULL) as proc:
        try:
            output, _ = proc.communicate(timeout=_TIMEOUT)
        except subprocess.TimeoutExpired:
            adapters._terminate_bounded(proc, grace=0.4)
            return "timeout"
    if bridge.status != "ok":
        return bridge.status
    if proc.returncode:
        return "cli"
    for line in output.decode(errors="replace").splitlines():
        if rt == "aider" and line.strip() == "OK":
            return "ok"
        event = adapters._parse_event(line) or {}
        kind = event.get("type")
        if rt == "codex" and kind == "item.completed":
            item = event.get("item", {})
            if item.get("type") == "agent_message" and item.get("text", "").strip():
                return "ok"
        if rt == "claude" and kind == "result" and not event.get("is_error") and event.get("result", "").strip():
            return "ok"
        if rt == "dsh" and kind == "final" and event.get("text", "").strip():
            return "ok"
        if rt == "gemini" and kind == "message" and event.get("role") == "assistant" and event.get("content", "").strip():
            return "ok"
        if rt == "pi" and event.get("type") == "message_end":
            msg = event.get("message") or {}
            if msg.get("role") == "assistant" and adapters._assistant_text(msg).strip() and not msg.get("errorMessage"):
                return "ok" if msg.get("model") == model else "mismatch"
        if rt == "opencode" and event.get("type") == "text" and (event.get("part") or {}).get("text", "").strip():
            return "ok"
    return "empty"


def check(profile, rt, model):
    if rt not in protocols.PROTOCOLS:
        return "unsupported"
    binary = adapters.resolve_runtime_bin(rt)
    if not binary:
        return "not_installed"
    with _slots:
        try:
            with tempfile.TemporaryDirectory(prefix="fa-verify-") as tmp, \
                    ThreadingHTTPServer(("127.0.0.1", 0), _Bridge) as bridge:
                bridge.token = secrets.token_hex(20)
                bridge.rt = rt
                bridge.model = model
                bridge.prompt = "Reply only OK. Check " + secrets.token_hex(6)
                bridge.profile = profile
                bridge.started = False
                bridge.guard = threading.Lock()
                bridge.status = "cli"
                worker = threading.Thread(target=bridge.serve_forever, args=(0.05,), daemon=True)
                worker.start()
                try:
                    return _run(binary, rt, model, Path(tmp), bridge)
                finally:
                    bridge.shutdown()
                    worker.join()
        except (OSError, ValueError, TypeError, AttributeError, subprocess.SubprocessError):
            return "cli"
