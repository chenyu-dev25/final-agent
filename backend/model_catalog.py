"""Read local model declarations only. Never launch a CLI or change a user's provider here."""
from __future__ import annotations

import json
import cc_switch
import os
import re
from pathlib import Path


def _dict(value):
    return value if isinstance(value, dict) else {}


def _read(path: Path) -> dict:
    try:
        return _dict(json.loads(path.read_text(encoding="utf-8")))
    except (OSError, ValueError):
        return {}


def _directory(variable: str, fallback: Path) -> Path:
    return Path(os.environ.get(variable) or fallback).expanduser()


def valid_id(value) -> bool:
    return isinstance(value, str) and bool(re.fullmatch(r"[a-zA-Z0-9][a-zA-Z0-9._/@:+-]{0,254}", value))


def model_arg(runtime: str, model: str) -> str:
    """Return the exact CLI argument or '' for an unproven mapping. Never match by suffix."""
    if not valid_id(model):
        return ""
    home = Path.home()
    if runtime in ("pi", "opencode"):
        return next((item["arg"] for item in native_bindings(runtime) if item["model"] == model), "")
    elif runtime == "codex":
        root = _directory("CODEX_HOME", home / ".codex")
        models = _read(root / "models_cache.json").get("models")
        if isinstance(models, list) and any(_dict(m).get("slug") == model and
                                            _dict(m).get("visibility") != "hide" for m in models):
            return model
    elif runtime == "claude":
        cfg = _read(_directory("CLAUDE_CONFIG_DIR", home / ".claude") / "settings.json")
        env = _dict(cfg.get("env"))
        keys = ("ANTHROPIC_MODEL", "ANTHROPIC_DEFAULT_HAIKU_MODEL",
                "ANTHROPIC_DEFAULT_SONNET_MODEL", "ANTHROPIC_DEFAULT_OPUS_MODEL")
        if model == cfg.get("model") or any(model == (os.getenv(k) or env.get(k)) for k in keys):
            return model
    elif runtime == "gemini":
        cfg = _read(home / ".gemini/settings.json")
        if model == (os.getenv("GEMINI_MODEL") or _dict(cfg.get("model")).get("name")):
            return model
    elif runtime == "aider":
        configured = os.getenv("AIDER_MODEL", "")
        if configured == model or configured == f"openai/{model}":
            return configured
    # DSH headless has no per-task model option. Manual selection remains available.
    return ""


def opencode_receipt(session: str, message: str) -> str:
    """Read only the exact assistant record identified in this turn's CLI events."""
    if not all(isinstance(key, str) and re.fullmatch(r"[a-zA-Z0-9_-]{1,128}", key)
               for key in (session, message)):
        return ""
    root = _directory("XDG_DATA_HOME", Path.home() / ".local/share")
    folder = root / "opencode/storage/message"
    path = folder / session / f"{message}.json"
    if path.is_symlink() or path.parent.is_symlink():
        return ""
    record = _read(path)
    if (record.get("role") == "assistant" and record.get("id") == message
            and record.get("sessionID") == session and valid_id(record.get("modelID"))):
        return record["modelID"]
    return ""


def native_bindings(rt):
    """Enumerate declared models, preserving the runtime's provider order and aliases."""
    try:
        config = cc_switch.read(cc_switch.live_path(rt), jsonc=rt == "opencode")
    except (ValueError, RuntimeError):
        return
    if rt == "opencode" and any(not isinstance(config.get(k, []), list)
                                for k in ("enabled_providers", "disabled_providers")):
        return
    for provider, data in _dict(config.get("providers" if rt == "pi" else "provider")).items():
        if not valid_id(provider) or "/" in provider or not isinstance(data, dict):
            continue
        entries = data.get("models")
        if rt == "pi" and isinstance(entries, list):
            url = cc_switch.provider_base_url(data)
            for entry in entries:
                mid = entry.get("id") if isinstance(entry, dict) else entry
                if valid_id(mid):
                    yield dict(model=mid, provider=provider, arg=provider + "/" + mid,
                               host=cc_switch.host(_dict(entry).get("baseUrl") or url))
        elif rt == "opencode":
            if provider in config.get("disabled_providers", []):
                continue
            if config.get("enabled_providers") and provider not in config["enabled_providers"]:
                continue
            url = _dict(data.get("options")).get("baseURL")
            for key, spec in _dict(entries).items():
                mid = _dict(spec).get("id") or key
                if valid_id(key) and valid_id(mid):
                    yield dict(model=mid, provider=provider, arg=provider + "/" + key,
                               host=cc_switch.host(url))
