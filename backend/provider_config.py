"""User-managed LLM Provider & API Key configuration (~/.fa/provider.json).

Never auto-enables without explicit user action:
- If ~/.fa/provider.json does not exist, FA keeps its default env-based behavior.
- Supports custom OpenAI-compatible endpoints.
"""
from __future__ import annotations

import json
import os
import sqlite3
import runtime_protocols
import time
import urllib.error
import urllib.request
from pathlib import Path
from typing import Any, Optional

PROVIDER_CONFIG_PATH = Path.home() / ".fa" / "provider.json"


def mask_api_key(key: str) -> str:
    k = (key or "").strip()
    if not k:
        return ""
    if k == "PROXY_MANAGED":
        return "PROXY_MANAGED"
    if len(k) <= 10:
        return "*" * len(k)
    return f"{k[:6]}••••{k[-4:]}"


def load_provider_config(path: Path = PROVIDER_CONFIG_PATH) -> Optional[dict[str, Any]]:
    """Return raw saved provider config dict, or None if not explicitly configured."""
    if not path.exists():
        return None
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
        if not isinstance(data, dict):
            return None
        if not data.get("enabled", True):
            return None
        return data
    except Exception:
        return None


def public_provider_view(path: Path = PROVIDER_CONFIG_PATH) -> dict[str, Any]:
    """Safe view for GET /api/provider (masks raw API key)."""
    saved = load_provider_config(path)
    if not saved:
        return {
            "configured": False,
            "preset": "custom",
            "baseUrl": "",
            "hasApiKey": False,
            "apiKeyMasked": "",
            "routerModel": "",
        }
    key = str(saved.get("apiKey") or "")
    return {
        "configured": True,
        "preset": str(saved.get("preset") or "custom"),
        "baseUrl": str(saved.get("baseUrl") or ""),
        "hasApiKey": bool(key),
        "apiKeyMasked": mask_api_key(key),
        "routerModel": str(saved.get("routerModel") or ""),
    }


def save_provider_config(
    payload: dict[str, Any],
    *,
    path: Path = PROVIDER_CONFIG_PATH,
) -> dict[str, Any]:
    """Validate and persist provider config to ~/.fa/provider.json (0600)."""
    prev = load_provider_config(path) or {}
    preset = str(payload.get("preset") or "custom").strip()
    if preset != "custom":
        preset = "custom"
    base_url = str(payload.get("baseUrl") or "").strip().rstrip("/")
    router_model = str(payload.get("routerModel") or "").strip()
    raw_key = str(payload.get("apiKey") or "").strip()

    if not raw_key or "••••" in raw_key:
        raw_key = str(prev.get("apiKey") or "") if base_url == prev.get("baseUrl") else ""

    if not base_url:
        raise ValueError("请填写 Base URL")
    if not raw_key:
        raise ValueError("请填写 API Key")
    if not router_model:
        raise ValueError("请填写主控模型名称")

    cfg = {
        "enabled": True,
        "preset": preset,
        "baseUrl": base_url,
        "apiKey": raw_key,
        "routerModel": router_model,
        "updatedAt": time.time(),
    }
    path.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
    tmp = path.with_suffix(".json.tmp")
    tmp.write_text(json.dumps(cfg, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
    os.chmod(tmp, 0o600)
    os.replace(tmp, path)

    return cfg


def test_provider_connection(
    payload: dict[str, Any],
    *,
    path: Path = PROVIDER_CONFIG_PATH,
    timeout: float = 15.0,
) -> dict[str, Any]:
    """Run a tiny real chat/completions ping to verify URL, key, and model."""
    prev = load_provider_config(path) or {}
    preset = str(payload.get("preset") or "custom").strip()
    base_url = str(payload.get("baseUrl") or "").strip().rstrip("/")
    model = str(payload.get("routerModel") or "").strip()
    key = str(payload.get("apiKey") or "").strip()

    if (not key or "••••" in key) and prev.get("apiKey") and base_url == prev.get("baseUrl"):
        key = str(prev["apiKey"])

    if not base_url or not key or not model:
        return {"ok": False, "error": "请先填完整 Base URL、API Key 和模型名"}

    body = json.dumps({
        "model": model,
        "messages": [{"role": "user", "content": "只回复：OK"}],
        "max_tokens": 16,
    }).encode("utf-8")
    req = urllib.request.Request(
        f"{base_url}/chat/completions",
        data=body,
        headers={
            "Content-Type": "application/json",
            "Authorization": f"Bearer {key}",
        },
        method="POST",
    )
    t0 = time.time()
    try:
        is_local = base_url.startswith(("http://127.0.0.1", "http://localhost", "https://127.0.0.1", "https://localhost"))
        if is_local:
            opener = urllib.request.build_opener(urllib.request.ProxyHandler({}))
            resp_ctx = opener.open(req, timeout=timeout)
        else:
            ctx = runtime_protocols.tls_context() if base_url.startswith("https://") else None
            resp_ctx = urllib.request.urlopen(req, timeout=timeout, context=ctx)
        with resp_ctx as resp:
            data = json.loads(resp.read().decode("utf-8", "replace"))
            ms = int((time.time() - t0) * 1000)
            choices = data.get("choices") or []
            msg = (choices[0].get("message") or {}) if choices else {}
            text = (msg.get("content") or msg.get("reasoning_content") or "").strip()
            return {"ok": True, "latencyMs": ms, "model": data.get("model") or model, "reply": text[:40]}
    except urllib.error.HTTPError as e:
        ms = int((time.time() - t0) * 1000)
        err_body = ""
        try:
            err_body = e.read().decode("utf-8", "replace")[:200]
        except Exception:
            pass
        return {"ok": False, "latencyMs": ms, "error": f"HTTP {e.code}: {err_body or e.reason}"}
    except Exception as e:
        ms = int((time.time() - t0) * 1000)
        return {"ok": False, "latencyMs": ms, "error": str(e)}


def fetch_remote_models(
    payload: dict[str, Any],
    *,
    path: Path = PROVIDER_CONFIG_PATH,
    timeout: float = 10.0,
) -> dict[str, Any]:
    """Fetch full model list from GET {baseUrl}/models (and merge local LocalProxy catalog if applicable)."""
    prev = load_provider_config(path) or {}
    preset = str(payload.get("preset") or "custom").strip()
    base_url = str(payload.get("baseUrl") or "").strip().rstrip("/")
    key = str(payload.get("apiKey") or "").strip()

    if (not key or "••••" in key) and prev.get("apiKey") and base_url == prev.get("baseUrl"):
        key = str(prev["apiKey"])

    models: list[str] = []
    def _add(m: Any) -> None:
        s = str(m or "").strip()
        if s and s not in models:
            models.append(s)

    remote_err = ""
    if base_url and key:
        req = urllib.request.Request(
            f"{base_url}/models",
            headers={"Authorization": f"Bearer {key}"},
            method="GET",
        )
        try:
            is_local = base_url.startswith(("http://127.0.0.1", "http://localhost", "https://127.0.0.1", "https://localhost"))
            if is_local:
                opener = urllib.request.build_opener(urllib.request.ProxyHandler({}))
                resp_ctx = opener.open(req, timeout=timeout)
            else:
                ctx = runtime_protocols.tls_context() if base_url.startswith("https://") else None
                resp_ctx = urllib.request.urlopen(req, timeout=timeout, context=ctx)
            with resp_ctx as resp:
                data = json.loads(resp.read().decode("utf-8", "replace"))
                items = data.get("data") if isinstance(data, dict) else data
                if isinstance(items, list):
                    for it in items:
                        if isinstance(it, dict):
                            _add(it.get("id") or it.get("slug") or it.get("name"))
                        elif isinstance(it, str):
                            _add(it)
        except Exception as exc:
            remote_err = str(exc)

    if models:
        return {"ok": True, "models": models, "count": len(models)}
    return {"ok": False, "models": [], "count": 0, "error": remote_err or "请先填写 Base URL 和 API Key"}
