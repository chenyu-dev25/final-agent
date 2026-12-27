"""Native provider protocols. Scope overrides to the child, keeping CLI sessions per binding."""
import hashlib
import json
from pathlib import Path
from contextlib import contextmanager
import http.client
import secrets
import ssl
import threading
import tempfile
import codex_tools
import model_catalog
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from urllib.parse import urlsplit

PROTOCOLS = {
    "pi": "chat", "opencode": "chat", "aider": "chat",
    "codex": "responses", "claude": "messages", "dsh": "messages", "gemini": "generate",
}
CUSTOM_PROVIDERS = ("pi", "opencode")


def tls_context():
    """python.org builds on macOS can have an empty default CA store."""
    context = ssl.create_default_context()
    if not context.get_ca_certs() and Path("/etc/ssl/cert.pem").is_file():
        context.load_verify_locations(cafile="/etc/ssl/cert.pem")
    return context


def connection(url, timeout):
    if url.scheme == "https":
        return http.client.HTTPSConnection(url.hostname, url.port, timeout=timeout, context=tls_context())
    return http.client.HTTPConnection(url.hostname, url.port, timeout=timeout)


def model_arg(rt, pid, model):
    if rt in CUSTOM_PROVIDERS:
        return pid + "/" + model
    return "openai/" + model if rt == "aider" else model


SILICONFLOW_HOSTS = ("api.siliconflow.cn", "api.siliconflow.com")


def siliconflow(profile):
    return urlsplit(profile["url"]).hostname in SILICONFLOW_HOSTS


def image_capability(binding, model):
    """A successful text probe does not establish image support. Leave unknowns untouched."""
    if binding.get("source") == "FA" and binding.get("host") in SILICONFLOW_HOSTS:
        # SiliconFlow returns 20041 (not a VLM) for the two V4 text models.
        return {
            "deepseek-ai/DeepSeek-V4-Flash": False,
            "deepseek-ai/DeepSeek-V4-Pro": False,
            "deepseek-ai/DeepSeek-V4.1-Flash": True,
            "moonshotai/Kimi-K2.7-Code": True,
        }.get(model)
    return None


def dsh_chat(profile, model):
    # Kimi through the Messages adapter can exhaust the turn on reasoning.
    return profile.get("dsh_chat") or (siliconflow(profile) and "kimi" in model.lower())


def endpoint(rt, model):
    protocol = "chat" if rt == "dsh-chat" else PROTOCOLS[rt]
    if protocol == "generate":
        return f"/models/{model}:streamGenerateContent?alt=sse"
    return {"messages": "/messages", "responses": "/responses", "chat": "/chat/completions"}[protocol]


def headers(rt, token):
    if rt == "gemini":
        return {"x-goog-api-key": token}
    if rt in ("claude", "dsh"):
        return {"x-api-key": token, "anthropic-version": "2023-06-01"}
    return {"Authorization": "Bearer " + token}


def matches(handler, rt, token, model):
    target = "/v1" + endpoint(rt, model)
    if handler.path != target and not (rt == "claude" and handler.path == target + "?beta=true"):
        return False
    key, expected = next(iter(headers(rt, token).items()))
    return handler.headers.get(key) == expected


def setup(rt, root, url, token, model, env, cmd, *, dsh_overlay=None, vision=False):
    """Both verification and live execution use a local, single-model endpoint."""
    root.mkdir(mode=0o700, parents=True, exist_ok=True)
    env.update(NO_PROXY="127.0.0.1,localhost", no_proxy="127.0.0.1,localhost")
    if rt == "codex":
        env.update(CODEX_HOME=str(root), FA_EXECUTION_KEY=token)
        cmd[2:2] = ["-c", 'model_provider="fa"', "-c",
                    'model_providers.fa={name="FA",base_url="' + url +
                    '/v1",env_key="FA_EXECUTION_KEY",wire_api="responses",request_max_retries=0,stream_max_retries=0}']
    elif rt == "claude":
        env.pop("ANTHROPIC_AUTH_TOKEN", None)
        env.update(CLAUDE_CONFIG_DIR=str(root), ANTHROPIC_BASE_URL=url, ANTHROPIC_API_KEY=token,
                   CLAUDE_CODE_DISABLE_NONESSENTIAL_TRAFFIC="1")
    elif rt == "dsh":
        env.update(DSH_HOME=str(root), DEEPSEEK_API_KEY=token, DEEPSEEK_BASE_URL=url)
        route = dict(provider="deepseek-official", model=model)
        entry = dict(id=model)
        if vision:
            entry["inputModalities"] = ["text", "image"]
        patch = [dict(id="agent-default-model", config=route),
                 dict(id="llm-deepseek", config=dict(models=[entry], thinking="disabled"))]
        if cmd[1:3] == ["--profile", "acp"]:
            patch.append(dict(id="acp", config=route))
        # A resumed session can share its original home with other workers.
        # Never overwrite their default model during a tier change.
        if dsh_overlay is not None:
            dsh_overlay.write_text(json.dumps(patch))
            position = 3 if cmd[1:3] == ["--profile", "acp"] else 2
            cmd[position:position] = ["--patch", str(dsh_overlay)]
        elif not (root / "cordis.patch.yml").exists():
            import runtime_policy
            runtime_policy._write(root / "cordis.patch.yml", patch)
    elif rt == "gemini":
        # Gemini can run npm install -g even with a private HOME. Keep updates
        # off and select key auth explicitly for the per-task loopback relay.
        import runtime_policy
        settings = root / ".gemini" / "settings.json"
        if not settings.exists():
            runtime_policy._write(settings, {
                "general": {"enableAutoUpdate": False, "enableAutoUpdateNotification": False},
                "security": {"auth": {"selectedType": "gemini-api-key"}},
            })
        env.update(HOME=str(root), GOOGLE_GEMINI_BASE_URL=url, GOOGLE_GENAI_API_VERSION="v1",
                   GEMINI_API_KEY=token,
                   npm_config_prefix=str(root / "npm"))
    elif rt == "aider":
        env.update(HOME=str(root), OPENAI_API_BASE=url + "/v1", OPENAI_API_KEY=token,
                   LITELLM_LOCAL_MODEL_COST_MAP="True", AIDER_ANALYTICS="false")
    else:
        raise ValueError("未知接口")


def setup_dsh_chat(root, url, token, model, env, cmd, temp, profile, *, vision=False):
    """Keep transient credentials and ports out of persistent session settings."""
    provider_id = "fa-localproxy" if profile.get("dsh_chat") else "fa-siliconflow"
    root.mkdir(mode=0o700, parents=True, exist_ok=True)
    env.update(DSH_HOME=str(root), FA_DSH_TOKEN=token,
               NO_PROXY="127.0.0.1,localhost", no_proxy="127.0.0.1,localhost")
    entry = dict(id=model)
    if vision:
        entry["input"] = ["text", "image"]
    provider = dict(apiKeyEnv="FA_DSH_TOKEN", api="openai-completions",
                    baseURL=url + "/v1", models=[entry])
    route = dict(provider=provider_id, model=model)
    patch = [dict(id="agent-default-model", config=route),
             dict(id="llm-pi-ai", config=dict(providers={provider_id: provider}))]
    if cmd[1:3] == ["--profile", "acp"]:
        patch.append(dict(id="acp", config=route))
    path = Path(temp) / "provider.yml"
    path.write_text(json.dumps(patch))
    position = 3 if cmd[1:3] == ["--profile", "acp"] else 2
    cmd[position:position] = ["--patch", str(path)]


def _record_model(server, line):
    """Read only model metadata from a complete JSON or SSE line."""
    try:
        data = json.loads(line.removeprefix(b"data:").strip())
        value = (data.get("model") or data.get("modelVersion")
                 or data.get("response", {}).get("model") or data.get("message", {}).get("model"))
        if model_catalog.valid_id(value) and server.actual_model in ("", server.model):
            server.actual_model = value
    except (ValueError, AttributeError, RecursionError):
        pass


# DSH's pi-ai chat adapter appends this synthetic user entry *after* the
# multimodal turn. Only its immediate predecessor can contain this turn's images.
_DSH_CONTEXT_HEADER = "Current runtime context. This snapshot supersedes earlier runtime-context snapshots."


def _user_image_count(payload, *, runtime=""):
    """Measure image parts on one user turn, never count paths or a tool transcript."""
    turns = payload.get("messages") or payload.get("input") or payload.get("contents") or []
    if runtime == "dsh-chat" and len(turns) >= 2:
        last = turns[-1]
        if (isinstance(last, dict) and last.get("role") == "user"
                and isinstance(last.get("content"), str)
                and last["content"].startswith(_DSH_CONTEXT_HEADER + "\n")):
            turns = turns[-2:-1]
    for turn in reversed(turns):
        if not isinstance(turn, dict) or turn.get("role") != "user":
            continue
        parts = turn.get("content") or turn.get("parts")
        if not isinstance(parts, list):
            return 0
        return sum(1 for p in parts if isinstance(p, dict) and (
            (p.get("type") in ("image_url", "input_image") and p.get("image_url")) or
            (p.get("type") == "image" and p.get("source")) or p.get("inlineData")))
    return 0


class _TaskRelay(BaseHTTPRequestHandler):
    """Only the configured upstream receives the real key. Never follow redirects."""
    def log_message(self, *args):
        pass

    def do_POST(self):
        s = self.server
        if not matches(self, s.rt, s.token, s.model):
            return self.send_error(403)
        try:
            length = int(self.headers.get("Content-Length", "0"))
            if not 0 < length <= 32 * 1024 * 1024:
                return self.send_error(400)
            payload = self.rfile.read(length)
            aliases = {}
            if s.rt != "gemini":
                request = json.loads(payload)
                if request.get("model") != s.model:
                    return self.send_error(400)
                if s.rt == "codex" and siliconflow(s.profile):
                    aliases = codex_tools.prepare(request)
                    if aliases:
                        payload = json.dumps(request, ensure_ascii=False, separators=(",", ":")).encode()
        except (ValueError, AttributeError, RecursionError, KeyError, TypeError):
            return self.send_error(400)
        u = urlsplit(s.profile["url"])
        conn = connection(u, 180)
        try:
            convert = siliconflow(s.profile) and s.rt == "gemini"
            upstream = s.rt
            if convert:
                import gemini_chat
                upstream = "pi"
                try:
                    payload = json.dumps(gemini_chat.request(json.loads(payload), s.model)).encode()
                except (ValueError, KeyError, TypeError, AttributeError, RecursionError):
                    return self.send_error(400)
            opts = headers(upstream, s.profile["key"])
            opts["Content-Type"] = "application/json"
            for name in ("anthropic-version", "anthropic-beta", "OpenAI-Beta", "Accept"):
                if name in self.headers:
                    opts[name] = self.headers[name]
            conn.request("POST", u.path + endpoint(upstream, s.model), payload, opts)
            res = conn.getresponse()
            if res.status != 200:
                if s.expected_images and res.status in (400, 413, 415, 422):
                    s.image_rejected = True
                return self.send_error(res.status if res.status >= 400 else 502)
            if s.expected_images and _user_image_count(json.loads(payload), runtime=s.rt) >= s.expected_images:
                s.images_sent = True
            self.send_response(200)
            self.send_header("Content-Type", res.getheader("Content-Type", "text/event-stream"))
            self.end_headers()
            if convert:
                try:
                    for event in gemini_chat.stream(res, s.model):
                        _record_model(s, event)
                        self.wfile.write(event)
                except (ValueError, KeyError, TypeError, AttributeError, RecursionError):
                    server_error = b'data: {"error":{"code":502,"message":"Incomplete model response"}}\n\n'
                    self.wfile.write(server_error)
                return
            if aliases:
                # Restore only complete events, including calls split across transport chunks.
                for line in res:
                    _record_model(s, line)
                    self.wfile.write(codex_tools.restore(line, aliases))
                return
            pending = b""
            while chunk := res.read1(65536):
                self.wfile.write(chunk)
                *lines, pending = (pending + chunk).split(b"\n")
                for line in lines:
                    if line.startswith((b"data:", b"{")):
                        _record_model(s, line)
                if len(pending) > 65536:
                    pending = b""
            if pending:
                _record_model(s, pending)
        except (http.client.HTTPException, OSError, ValueError):
            self.close_connection = True
        finally:
            conn.close()


def aider_history(home, session_id):
    # Aider normally shares one .aider.chat.history.md across a workspace.
    return Path(home) / "aider" / "sessions" / hashlib.sha256(session_id.encode()).hexdigest() / "chat.md"


def session_root(home, rt, profile_id, model):
    return Path(home) / rt / profile_id / hashlib.sha256(model.encode()).hexdigest()[:16]


@contextmanager
def task_endpoint(profile, rt, model, env, cmd, home, *, session_model="", image_count=0):
    with tempfile.TemporaryDirectory() as temp, ThreadingHTTPServer(("127.0.0.1", 0), _TaskRelay) as server:
        server.profile, server.rt, server.model = profile, rt, model
        server.token = secrets.token_hex(24)
        # The session belongs to its original home. Only this round's
        # provider and request validation use the newly selected model.
        root = session_root(home, rt, profile["id"], session_model or model)
        server.actual_model = ""
        server.expected_images = image_count
        server.images_sent = server.image_rejected = False
        vision = bool(image_count)
        url = f"http://127.0.0.1:{server.server_port}"
        if rt == "dsh" and dsh_chat(profile, model):
            server.rt = "dsh-chat"
            setup_dsh_chat(root, url, server.token, model, env, cmd, temp, profile, vision=vision)
        elif rt in CUSTOM_PROVIDERS:
            import cc_switch
            import runtime_policy
            # The CLI also uses these modalities to rebuild existing user turns.
            # Text-only follow-ups must not strip earlier images from a vision session.
            capability = image_capability({"source": "FA", "host": urlsplit(profile["url"]).hostname}, model)
            config = cc_switch.provider_config(rt, dict(profile, url=url + "/v1", models=[model]),
                                               images=vision or capability is True)
            pid = profile["id"]
            if rt == "pi":
                runtime_policy._write(Path(temp) / "models.json", {"providers": {pid: config}})
                env.update(PI_CODING_AGENT_DIR=temp, FA_EXECUTION_KEY=server.token)
            else:
                inline = json.loads(env.get("OPENCODE_CONFIG_CONTENT") or "{}")
                if not isinstance(inline, dict) or not isinstance(inline.get("provider", {}), dict):
                    raise ValueError("OpenCode 内联设置格式错误")
                config["options"]["apiKey"] = server.token
                inline.setdefault("provider", {})[pid] = config
                env["OPENCODE_CONFIG_CONTENT"] = json.dumps(inline)
        else:
            overlay = Path(temp) / "provider.yml" if rt == "dsh" and (vision or (session_model and session_model != model)) else None
            if rt == "codex" and siliconflow(profile):
                # Invocation-only overrides avoid app schemas and analytics export at shutdown.
                cmd[2:2] = ["-c", "features.apps=false", "-c", "analytics.enabled=false"]
            setup(rt, root, url, server.token, model, env, cmd, dsh_overlay=overlay, vision=vision)
        worker = threading.Thread(target=server.serve_forever, args=(.05,), daemon=True)
        worker.start()
        try:
            yield server
        finally:
            server.shutdown()
            worker.join()
