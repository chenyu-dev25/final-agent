"""Per-user runtime scope, provider bindings and public dispatch explanations."""
from __future__ import annotations

import hashlib
import hmac
import secrets
import time
import json
import os
import re
import tempfile
import threading
import uuid
from pathlib import Path
from urllib.parse import urlsplit

import cc_switch
import model_catalog
import runtime_protocols as protocols

_lock = threading.RLock()
PROFILE_RUNTIMES = tuple(protocols.PROTOCOLS)
# These CLIs own both authentication and model choice. They never use an FA API profile.
NATIVE_ONLY = frozenset({"antigravity"})


def native_environment(env):
    """Use the CLI's login. Do not expose provider credentials to it, even for --version."""
    keep = {"HOME", "PATH", "USER", "LOGNAME", "SHELL", "LANG", "TERM", "TMPDIR", "TMP", "TEMP",
            "CFFIXED_USER_HOME", "XDG_CONFIG_HOME", "XDG_DATA_HOME", "XDG_CACHE_HOME", "TZ",
            "SSL_CERT_FILE", "SSL_CERT_DIR", "HTTP_PROXY", "HTTPS_PROXY", "ALL_PROXY", "NO_PROXY"}
    return {k: v for k, v in env.items() if k.upper() in keep or k.startswith("LC_")}


def _root():
    return Path.home() / ".fa"


def _write(path, data):
    path.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
    with tempfile.NamedTemporaryFile("w", dir=path.parent, delete=False, encoding="utf-8") as f:
        try:
            json.dump(data, f, ensure_ascii=False)
            f.flush()
            os.replace(f.name, path)
        finally:
            Path(f.name).unlink(missing_ok=True)


def read():
    try:
        p = json.loads((_root() / "runtime-policy.json").read_text(encoding="utf-8"))
        if (isinstance(p, dict) and isinstance(p.get("allowed"), list)
                and isinstance(p.get("revision"), int) and isinstance(p.get("profiles"), list)
                and all(isinstance(k, str) for k in p["allowed"])
                and all(isinstance(v, dict) and isinstance(v.get("id"), str) and
                        re.fullmatch(r"fa-[0-9a-f]{16}", v["id"]) for v in p["profiles"])):
            for profile in p["profiles"]:
                _profile(profile, profile["id"])
                checks = profile.get("checks", [])
                if not isinstance(checks, list) or not all(
                    isinstance(r, dict) and r.get("agent") in profile["agents"]
                    and r.get("model") in profile["models"] and isinstance(r.get("status"), str)
                    and isinstance(r.get("time"), int) for r in checks
                ):
                    raise InvalidSetting("验证记录格式错误")
            p.pop("linked", None)
            return p
    except FileNotFoundError:
        return {"revision": 0, "allowed": None, "preferred": "", "first": "resume", "profiles": []}
    except (ValueError, OSError, RecursionError):
        pass
    # Do not silently re-enable agents on a broken settings file.
    return {"revision": -1, "allowed": [], "profiles": [], "error": "运行时设置损坏，已暂停派发"}


def allowed(rt, p=None):
    scope = (p or read())["allowed"]
    return scope is None or rt in scope


def default_runtime(p=None):
    """Read legacy preferences without writing or broadening the allowed set."""
    p = p or read()
    if "defaultRuntime" in p:
        rt = p["defaultRuntime"]
        return rt if isinstance(rt, str) and allowed(rt, p) else ""
    scope = p["allowed"]
    if scope is None:
        return "pi"
    preferred = p.get("preferred")
    if preferred and preferred in scope:
        return preferred
    if len(scope) == 1:
        return scope[0]
    return "pi" if "pi" in scope else ""


def _credentials(data):
    url = str(data.get("url", "")).strip().rstrip("/")
    u = urlsplit(url)
    if (not u.hostname or u.username is not None or u.query or u.fragment or not all(32 < ord(c) < 127 for c in url)
            or any(c in url for c in '{}$\\') or not (u.scheme == "https" or
            (u.scheme == "http" and u.hostname in ("127.0.0.1", "localhost", "::1")))):
        raise InvalidSetting("请使用 HTTPS 或本机回环接口，不要在地址中填写密钥")
    _ = u.port
    key = data.get("key")
    if not isinstance(key, str) or not key.strip() or len(key) > 4096 or not key.isascii() or not key.isprintable():
        raise InvalidSetting("请填写 API Key")
    return dict(url=url, key=key.strip())


def _profile(data, existing_id=None):
    credentials = _credentials(data)
    name = data.get("name")
    if not isinstance(name, str) or not name.strip() or len(name) > 40 or any(c in name for c in '{}$\r\n'):
        raise InvalidSetting("请填写供应商名称")
    models, agents = data.get("models"), data.get("agents")
    if not isinstance(models, list) or not 1 <= len(models) <= 256 or not all(map(model_catalog.valid_id, models)):
        raise InvalidSetting("请填写有效的完整模型 ID")
    if not isinstance(agents, list) or not agents or not all(r in PROFILE_RUNTIMES for r in agents):
        raise InvalidSetting("请选择兼容的执行器")
    return dict(id=existing_id or "fa-" + uuid.uuid4().hex[:16], name=name.strip(), **credentials,
                models=list(dict.fromkeys(models)), agents=list(dict.fromkeys(agents)))


class InvalidSetting(ValueError):
    pass


class Conflict(Exception):
    pass


# Receipts only live between the check and Save. A client cannot attest its own results.
_signing_key = secrets.token_bytes(32)


def _fingerprint(v):
    data = [v[k] for k in ("url", "key", "models", "agents")]
    return hashlib.sha256(json.dumps(data).encode()).hexdigest()


def _sign(v, revision, result):
    message = json.dumps([_fingerprint(v), revision, result], sort_keys=True)
    return hmac.digest(_signing_key, message.encode(), "sha256").hex()


def _checks(v):
    if v.get("fingerprint") != _fingerprint(v):
        return []
    return v.get("checks", [])


def _verified(v, rt, model):
    return any(r["agent"] == rt and r["model"] == model and r["status"] == "ok" for r in _checks(v))


def _verified_checks(v, revision, receipts):
    if not isinstance(receipts, list):
        raise InvalidSetting("请先测试兼容性")
    checks = []
    pairs = {(rt, model) for rt in v["agents"] for model in v["models"]}
    for item in receipts:
        if not isinstance(item, dict):
            raise InvalidSetting("请重新测试兼容性")
        result = {k: item.get(k) for k in ("agent", "model", "status", "time")}
        proof = item.get("proof")
        if (not isinstance(proof, str) or not proof.isascii()
                or not hmac.compare_digest(proof, _sign(v, revision, result))
                or time.time() - result["time"] > 1800
                or (result["agent"], result["model"]) not in pairs):
            raise InvalidSetting("配置或检测结果已变更，请重新测试")
        pairs.remove((result["agent"], result["model"]))
        checks.append(result)
    if pairs:
        raise InvalidSetting("请完成全部组合的检测")
    return checks


def _accept(v, revision, receipts):
    checks = _verified_checks(v, revision, receipts)
    if not any(r["status"] == "ok" for r in checks):
        raise InvalidSetting("请完成检测并确保至少一个组合通过")
    v.update(fingerprint=_fingerprint(v), checks=checks)


def probe(body):
    """No lock during network calls. Saved profiles are retested by ID only."""
    import runtime_probe
    p = read()
    if p.get("error") or body.get("revision") != p["revision"]:
        raise Conflict()
    data = body.get("draft")
    existing = body.get("profile")
    if existing:
        v = next((v for v in p["profiles"] if v["id"] == existing), None)
        if not v or data is not None or body["probe"] != "check":
            raise InvalidSetting("请刷新供应商列表")
    elif isinstance(data, dict):
        if body["probe"] == "models":
            import adapters
            inventory = adapters.detect_runtimes()
            catalog = runtime_probe.models(_credentials(data))
            catalog["runtimes"] = [
                dict(id=r["id"], protocol=protocols.PROTOCOLS.get(r["id"], ""),
                     status="not_installed" if not r["available"] else
                     "disabled" if not allowed(r["id"], p) else
                     "pending" if r["id"] in PROFILE_RUNTIMES else "unsupported")
                for r in inventory
            ]
            return catalog
        v = _profile(data)
    else:
        raise InvalidSetting("请填写供应商信息")
    if body["probe"] == "report":
        checks = _verified_checks(v, p["revision"], body.get("receipts"))
        with _lock:
            if read()["revision"] != p["revision"]:
                raise Conflict()
            _store_report(v, checks)
            return {"report": latest_report()}
    rt, model = body.get("agent"), body.get("model")
    if (body["probe"] != "check" or rt not in v["agents"] or model not in v["models"]
            or not allowed(rt, p)):
        raise InvalidSetting("请检查已启用的执行器和模型")
    status = runtime_probe.check(v, rt, model)
    result = dict(agent=rt, model=model, status=status, time=int(time.time()))
    if not existing:
        return dict(result, proof=_sign(v, p["revision"], result))
    with _lock:
        if read()["revision"] != p["revision"]:
            raise Conflict()
        checks = [r for r in _checks(v) if (r["agent"], r["model"]) != (rt, model)]
        v.update(fingerprint=_fingerprint(v), checks=checks + [result])
        p["revision"] += 1
        _write(_root() / "runtime-policy.json", p)
        return dict(result, revision=p["revision"])


def save(body, runtimes):
    with _lock:
        p = read()
        if p.get("error") or body.get("revision") != p["revision"]:
            raise Conflict()
        scope = body.get("allowed")
        if not isinstance(scope, list) or not all(r in runtimes for r in scope):
            raise InvalidSetting("请选择可用的执行器范围")
        preferred = body.get("preferred", "")
        first = body.get("first", "resume")
        if preferred not in ["", *scope] or first not in ("resume", "load"):
            raise InvalidSetting("请检查调度优先级")
        default = body.get("defaultRuntime", preferred or default_runtime(p))
        if "defaultRuntime" not in body and default not in scope:
            default = scope[0] if len(scope) == 1 else ""
        if default not in ["", *scope]:
            raise InvalidSetting("请先启用所选的默认执行器")
        if body.get("remove"):
            if not any(v["id"] == body["remove"] for v in p["profiles"]):
                raise Conflict()
            p["profiles"] = [v for v in p["profiles"] if v["id"] != body["remove"]]
        if "add" in body:
            if not isinstance(body["add"], dict):
                raise InvalidSetting("供应商格式错误")
            new = _profile(body["add"])
            for v in p["profiles"]:
                if set(new["models"]) & set(v["models"]) and set(new["agents"]) & set(v["agents"]):
                    raise InvalidSetting("同一执行器和模型已绑定其他 FA 接口，请先移除旧映射")
            _accept(new, p["revision"], body.get("receipts"))
            p["profiles"].append(new)
        p.update(revision=p["revision"] + 1, allowed=list(dict.fromkeys(scope)),
                 defaultRuntime=default, preferred=preferred, first=first)
        _write(_root() / "runtime-policy.json", p)
        return p


def _report_tag(url, key, checks):
    payload = json.dumps(["fa-runtime-checks-v1", url, checks], sort_keys=True)
    return hmac.digest(key.encode(), payload.encode(), "sha256").hex()


def _store_report(v, checks):
    # Only called after verifying all the short-lived probe receipts. Do not
    # persist a draft secret or take an execution endpoint from a report.
    snapshot = dict(host=cc_switch.host(v["url"]), checks=checks)
    linked = dict(snapshot, tag=_report_tag(v["url"], v["key"], checks))
    if _linked_profile(dict(linked, agents=v["agents"], models=v["models"])):
        # An unrelated draft must not displace active routes. A partial
        # retest replaces exactly the tested pairs, including failures.
        previous = active_report()
        if previous:
            merged = {(r["agent"], r["model"]): r for r in previous["checks"]}
            for r in checks:
                pair = r["agent"], r["model"]
                if r["time"] >= merged.get(pair, {}).get("time", 0):
                    merged[pair] = r
            linked["checks"] = list(merged.values())
            linked["tag"] = _report_tag(v["url"], v["key"], linked["checks"])
        _write(route_path(), linked)
    _write(report_path(), snapshot)


def _linked_profile(report):
    import provider_config
    saved = provider_config.load_provider_config(_root() / "provider.json")
    if not saved:
        return None
    try:
        cred = _credentials(dict(url=saved.get("baseUrl", ""), key=saved.get("apiKey")))
        host = cc_switch.host(cred["url"])
        if host != report["host"] or cred["key"] == "PROXY_MANAGED":
            return None
        tag = _report_tag(cred["url"], cred["key"], report["checks"])
        if not hmac.compare_digest(tag, report["tag"]):
            return None
        pid = "fa-" + hashlib.sha256(cred["url"].encode()).hexdigest()[:16]
        # The linked catalog can combine multiple batches of 256 models.
        v = dict(cred, id=pid, name=host[:40], agents=report["agents"], models=report["models"])
        v.update(checks=report["checks"], fingerprint=_fingerprint(v))
        return v
    except (KeyError, TypeError, ValueError):
        return None


def needs_handoff(task):
    p = read()
    if not allowed(task.runtime, p):
        return True
    return False


def for_dispatch(p=None):
    # Project a verified report only at dispatch time. Never serialize the
    # provider credential into the runtime policy or a task.
    p = p or read()
    if "linked" in p:
        return p
    linked = active_report()
    profiles = p["profiles"]
    if linked:
        profiles = [linked, *profiles] if linked.get("dsh_chat") else [*profiles, linked]
    return dict(p, profiles=profiles, linked=linked)


def managed(model, p=None):
    return bool(model and any(model in v["models"] for v in for_dispatch(p)["profiles"]))


def binding(rt, model, p=None):
    """Public metadata only. Never attach the profile or endpoint URL to a task."""
    if rt in NATIVE_ONLY:
        return {}
    p = for_dispatch(p)
    for v in p["profiles"]:
        if rt in v["agents"] and model in v["models"]:
            if not _verified(v, rt, model):
                return {}
            return {"id": v["id"], "provider": v["name"], "host": cc_switch.host(v["url"]),
                    **({"verified_alias": v["reported"]} if v.get("dsh_chat") else {}),
                    "arg": protocols.model_arg(rt, v["id"], model), "source": "FA"}
    if managed(model, p):
        # Never bypass a failed or missing check through another native provider.
        return {}
    if rt in protocols.CUSTOM_PROVIDERS:
        native = next((v for v in model_catalog.native_bindings(rt) if v["model"] == model), None)
        if not native:
            return {}
        return dict(provider=native["provider"], host=native["host"], arg=native["arg"], source="本机")
    arg = model_catalog.model_arg(rt, model)
    if not arg:
        return {}
    return {"provider": "执行器配置", "host": "", "arg": arg, "source": "本机"}


def configure(rt, model, expected, env, *, images=False):
    """Bind one worker only. Credentials never enter command arguments or the parent environment."""
    p = read()
    if not allowed(rt, p):
        raise InvalidSetting("执行器已禁用，请在「运行时」启用后续聊，或选择其他执行器交接。")
    if rt in NATIVE_ONLY:
        if model or expected:
            raise InvalidSetting("该执行器仅支持原生模型。")
        clean = native_environment(env)
        env.clear()
        env.update(clean)
        return
    if rt not in PROFILE_RUNTIMES or not model:
        return
    p = for_dispatch(p)
    b = binding(rt, model, p)
    if not b or b != expected:
        raise InvalidSetting("模型或供应商映射已更改，本轮未执行。")
    if not b.get("id"):
        if rt not in protocols.CUSTOM_PROVIDERS:
            return
        path = cc_switch.live_path(rt)
        if rt == "pi":
            env["PI_CODING_AGENT_DIR"] = str(path.parent)
        return
    v = next(x for x in p["profiles"] if x["id"] == b["id"])
    env.pop("FA_ROUTER_API_KEY", None)
    # Image capabilities belong to this invocation, never to a shared config file.
    if images or v is p["linked"] or rt not in protocols.CUSTOM_PROVIDERS or protocols.siliconflow(v):
        return v
    config = cc_switch.provider_config(rt, v)
    if rt == "pi":
        env["FA_EXECUTION_KEY"] = v["key"]
        root = _root() / ("pi-" + v["id"])
        _write(root / "models.json", {"providers": {v["id"]: config}})
        env["PI_CODING_AGENT_DIR"] = str(root)
    else:
        inline = json.loads(env.get("OPENCODE_CONFIG_CONTENT") or "{}")
        if not isinstance(inline, dict) or not isinstance(inline.get("provider", {}), dict):
            raise InvalidSetting("OpenCode 内联设置格式错误")
        # OpenCode 1.1.21 does not interpolate {env:...} in inline JSON.
        # Pass the resolved value only to this child, never via argv or files.
        config["options"]["apiKey"] = v["key"]
        inline.setdefault("provider", {})[v["id"]] = config
        env["OPENCODE_CONFIG_CONTENT"] = json.dumps(inline)


def required_mcp(text):
    return set(re.findall(r"(?<!\S)@mcp:([a-zA-Z0-9_.-]{1,64})(?![a-zA-Z0-9_.-])", text or ""))


def select(model, candidates, ready, loads, excluded=(), explicit="", p=None, required=None):
    p = p or read()
    target = explicit or default_runtime(p)
    if target in NATIVE_ONLY:
        model = ""
    else:
        p = for_dispatch(p)
    rows, eligible = [], []
    for rt in candidates:
        if rt != target:
            continue
        b = binding(rt, model, p) if model else {}
        row = dict(runtime=rt, load=loads.get(rt, 0), **b)
        if not allowed(rt, p):
            reason = "已禁用"
        elif rt in excluded:
            reason = "本次排除"
        elif required and not required.issubset(cc_switch.declared_mcp(rt)):
            reason = "未声明所需 MCP"
        elif not b and managed(model, p):
            reason = "接口未通过验证" if any(
                rt in v["agents"] and model in v["models"] for v in p["profiles"]) else "未验证此接口"
        elif explicit and rt not in NATIVE_ONLY:
            reason = "指定执行器"
            eligible.append(row)
        elif rt not in ready:
            reason = "未就绪或暂时不可用"
        elif not b and rt not in NATIVE_ONLY:
            reason = "仅支持手选默认模型" if rt == "dsh" else "未匹配此模型"
        else:
            reason = "可选"
            eligible.append(row)
        row["reason"] = reason
        rows.append(row)
    why = "指定执行器" if explicit else "默认执行器"
    if not eligible:
        trace = {"rows": rows}
        if managed(model, p) and not any(row.get("arg") for row in rows):
            trace["blocked"] = "该模型没有通过验证的执行器，请在「运行时」中重新测试供应商。"
        if required:
            trace["blocked"] = "没有同时匹配模型和所需 MCP 的执行器：" + "、".join(sorted(required))
        return "", trace
    chosen = eligible[0]
    chosen["reason"] = why
    return chosen["runtime"], {"selected": chosen["runtime"], "reason": why,
                               "binding": {k: v for k, v in chosen.items() if k not in ("reason", "runtime", "load")},
                               "rows": rows}


def report_path():
    return _root() / "reports" / "runtime-checks.json"


def route_path():
    return _root() / "reports" / "runtime-routes.json"


def _read_report(path):
    try:
        if path.stat().st_size > 1024 * 1024:
            return None
        data = json.loads(path.read_text(encoding="utf-8"))
        host = data["host"]
        if not isinstance(host, str) or not re.fullmatch(r"[a-zA-Z0-9.:-]{1,253}", host):
            return None
        checks = []
        seen = set()
        for row in data["checks"]:
            agent, model, status, stamp = (row[k] for k in ("agent", "model", "status", "time"))
            if (agent not in PROFILE_RUNTIMES or not model_catalog.valid_id(model)
                    or not isinstance(status, str) or not re.fullmatch(r"[a-z_]{1,24}", status)
                    or not isinstance(stamp, int) or not 0 < stamp < 10**11
                    or (agent, model) in seen):
                return None
            seen.add((agent, model))
            checks.append(dict(agent=agent, model=model, status=status, time=stamp))
        if checks:
            return dict(host=host, tag=data.get("tag", ""), agents=list(dict.fromkeys(r["agent"] for r in checks)),
                        models=list(dict.fromkeys(r["model"] for r in checks)), checks=checks)
    except (OSError, KeyError, ValueError, TypeError, RecursionError):
        pass
    return None


def active_report():
    report = _read_report(route_path())
    return _linked_profile(report) if report else None


def _public_report(report, active):
    if report:
        pairs = {(r["agent"], r["model"]): r for r in active["checks"]} if active else {}
        report["linked"] = bool(active and report["host"] == cc_switch.host(active["url"])
                                and all(pairs.get((r["agent"], r["model"])) == r for r in report["checks"]))
        report.pop("tag", None)
    return report


def latest_report():
    return _public_report(_read_report(report_path()), active_report())


def public(p, runtimes, tier_models, ready, loads, ready_for_model=None):
    from tier_router import TIER_DEFAULTS, normalize_model_id
    result = {k: p[k] for k in ("revision", "first", "preferred", "error") if k in p}
    result["allowed"] = [r for r in runtimes if allowed(r, p)]
    result["defaultRuntime"] = default_runtime(p)
    active = active_report()
    result["report"] = _public_report(_read_report(report_path()), active)
    if active:
        result["linked"] = dict(host=cc_switch.host(active["url"]), linked=True,
                                agents=active["agents"], models=active["models"], checks=active["checks"])
    result["supported"] = [rt for rt in runtimes if rt in PROFILE_RUNTIMES]
    result["nativeOnly"] = [rt for rt in runtimes if rt in NATIVE_ONLY]
    result["protocols"] = protocols.PROTOCOLS
    result["profiles"] = [dict(name=v["name"], id=v["id"], host=cc_switch.host(v["url"]),
                               agents=v["agents"], models=v["models"],
                               checks=[{k: r[k] for k in ("agent", "model", "status", "time")}
                                       for r in _checks(v)]) for v in p["profiles"]]
    result["native"] = {rt: list(model_catalog.native_bindings(rt)) for rt in protocols.CUSTOM_PROVIDERS}
    result["mcp"] = {rt: sorted(cc_switch.declared_mcp(rt)) for rt in runtimes}
    result["order"] = list(runtimes)
    result["tiers"] = {}
    result["ccSwitch"] = (Path.home() / ".cc-switch/settings.json").is_file()
    if not tier_models:
        return result
    p = for_dispatch(p)
    for tier, d in TIER_DEFAULTS.items():
        model = ("" if result["defaultRuntime"] in NATIVE_ONLY else
                 normalize_model_id(str(tier_models.get(tier) or "")) or d["model"])
        eligible = ready_for_model(model, p, ready) if ready_for_model else ready
        _, trace = select(model, [result["defaultRuntime"]] if result["defaultRuntime"] else [], eligible, loads, p=p)
        result["tiers"][tier] = {"model": model, **trace}
    return result
