"""CC Switch native provider bridge. Adapted from farion1231/cc-switch
f89bd58 (MIT, Copyright (c) 2025 Jason Young). See THIRD_PARTY.md.
Read only the live CLI documents, never the backup or provider database.
"""
from contextlib import contextmanager
import json
import tempfile
import os
import re
from pathlib import Path
from urllib.parse import urlsplit


def read(path, jsonc=False):
    try:
        raw = path.read_text(encoding="utf-8-sig")
        if jsonc:
            # Preserve string literals, including URLs and escaped quotes.
            string = r'"(?:[^"\\]|\\.)*"'
            raw = re.sub(f'({string})|//[^\\n]*|/\\*.*?\\*/',
                         lambda m: m[1] or " ", raw, flags=re.S)
            raw = re.sub(f'({string})|,(?=\\s*[}}\\]])', lambda m: m[1] or "", raw)
        value = json.loads(raw)
        return value if isinstance(value, dict) else {}
    except (OSError, ValueError, RecursionError):
        return {}


def live_path(rt):
    # Port of pi_config::resolve_pi_agent_dir and opencode_config::resolve_config_path.
    # FA also honors OPENCODE_CONFIG and XDG_CONFIG_HOME for isolated workers.
    home = Path.home()
    settings = read(home / ".cc-switch/settings.json")
    override = settings.get(rt + "ConfigDir")
    root = Path(override).expanduser() if isinstance(override, str) and override.strip() else None
    if root and not root.is_absolute():
        raise ValueError("CC Switch 配置目录需要绝对路径")
    if rt == "pi":
        return (root or Path(os.getenv("PI_CODING_AGENT_DIR") or home / ".pi/agent").expanduser()) / "models.json"
    if not root and os.getenv("OPENCODE_CONFIG"):
        return Path(os.environ["OPENCODE_CONFIG"]).expanduser()
    root = root or Path(os.getenv("XDG_CONFIG_HOME") or home / ".config") / "opencode"
    return next((root / name for name in ("opencode.jsonc", "opencode.json")
                 if (root / name).exists()), root / "opencode.json")


def provider_base_url(config):
    # pi_config::provider_base_url (provider-level URL, then first model URL).
    entries = config.get("models")
    for item in [config] + (entries if isinstance(entries, list) else []):
        url = item.get("baseUrl") if isinstance(item, dict) else None
        if isinstance(url, str) and url.strip():
            return url.strip()
    return ""


def host(url):
    try:
        return urlsplit(url).hostname or "" if isinstance(url, str) else ""
    except ValueError:
        return ""


def provider_config(rt, profile, *, images=False):
    """Adapt CC Switch's OpenAI-compatible presets. No key in the config file."""
    url = profile["url"]
    if rt == "opencode":
        # src/config/opencodeProviderPresets.ts, SiliconFlow settingsConfig
        options = {"baseURL": url, "apiKey": "{env:FA_EXECUTION_KEY}"}
        if host(url) == "api.siliconflow.cn":
            options["setCacheKey"] = True
        vision = {"attachment": True, "modalities": {"input": ["text", "image"], "output": ["text"]}} if images else {}
        return {"npm": "@ai-sdk/openai-compatible", "name": profile["name"],
                "options": options, "models": {m: {"name": m, **vision} for m in profile["models"]}}
    return {"name": profile["name"], "baseUrl": url, "api": "openai-completions",
            "apiKey": "$FA_EXECUTION_KEY",
            "models": [{"id": m, "name": m, "input": ["text", "image"] if images else ["text"]}
                       for m in profile["models"]]}

@contextmanager
def opencode_snapshot(env):
    """OpenCode 1.1 writes $schema back to the input. Confine writes to this launch."""
    with tempfile.TemporaryDirectory(prefix="fa-opencode-") as tmp:
        directory = Path(tmp) / "opencode"
        directory.mkdir(mode=0o700)
        standard = Path(env.get("XDG_CONFIG_HOME") or Path.home() / ".config") / "opencode"
        selected = live_path("opencode")
        env["XDG_CONFIG_HOME"] = tmp
        env.pop("OPENCODE_CONFIG", None)
        paths = [standard / name for name in ("config.json", "opencode.json", "opencode.jsonc")]
        if selected not in paths:
            paths.append(selected)
        for source in paths:
            if not source.is_file():
                continue
            target = directory / source.name
            if source.parent != standard:
                target = Path(tmp) / ("selected" + source.suffix)
                env["OPENCODE_CONFIG"] = str(target)
            with target.open("xb") as f:
                os.fchmod(f.fileno(), 0o600)
                f.write(source.read_bytes())
        yield

def opencode_mcp(config):
    """Port of get_mcp_servers: v2 nested servers shadow v1 flat entries."""
    mcp = config.get("mcp")
    if not isinstance(mcp, dict):
        return {}
    def reserved(key, value):
        return key in ("servers", "timeout") and value.get("type") not in ("local", "remote")
    result = {k: v for k, v in mcp.items() if isinstance(v, dict) and not reserved(k, v)}
    native = mcp.get("servers")
    if isinstance(native, dict) and reserved("servers", native):
        result.update(native)
    return result


def declared_mcp(rt):
    """Return enabled server names only. No processes, remote calls or secrets."""
    home = Path.home()
    try:
        if rt == "opencode":
            servers = opencode_mcp(read(live_path(rt), jsonc=True))
        elif rt == "codex":
            import tomllib
            path = Path(os.getenv("CODEX_HOME") or home / ".codex") / "config.toml"
            servers = tomllib.loads(path.read_text(encoding="utf-8")).get("mcp_servers")
        elif rt == "claude":
            servers = read(home / ".claude.json").get("mcpServers")
        elif rt == "gemini":
            servers = read(home / ".gemini/settings.json").get("mcpServers")
        else:
            return set()
    except (ValueError, OSError, RuntimeError, ImportError):
        return set()
    if not isinstance(servers, dict):
        return set()
    return {k for k, v in servers.items() if isinstance(v, dict) and
            v.get("enabled") is not False and not v.get("disabled") and
            (v.get("command") or v.get("url") or v.get("httpUrl")) and
            re.fullmatch(r"[a-zA-Z0-9_.-]{1,64}", k)}
