"""Preserve Codex function namespaces across providers returning a bare tool name."""
import hashlib
import json
import re


def prepare(request):
    """Map namespaced functions to wire names for this request and its history."""
    tools = request.get("tools") or []
    names = {t["name"] for t in tools if t.get("name") and t.get("type") != "namespace"}
    aliases = {}
    flattened = []
    for tool in tools:
        if tool.get("type") != "namespace" or not tool.get("tools") or not all(
                fn.get("type") == "function" for fn in tool["tools"]):
            flattened.append(tool)
            continue
        # This provider drops namespaces. Preserve the scope of the shared
        # instructions in tool metadata, never in a system or user message.
        shared = tool.get("description")
        for index, fn in enumerate(tool["tools"]):
            pair = tool["name"], fn["name"]
            full_name = name = "__".join(pair)
            if name in names or not re.fullmatch(r"[A-Za-z0-9_-]{1,64}", name):
                name = "fa_" + hashlib.sha256(json.dumps(pair).encode()).hexdigest()[:28]
            if name in names or pair in aliases:
                raise ValueError("ambiguous tool")
            aliases[pair] = name
            names.add(name)
            copied = dict(fn, name=name)
            description = fn.get("description") or ""
            if name != full_name:
                # A hashed alias no longer identifies its group or function.
                description = f"[{full_name}] {description}"
            if shared and index == 0:
                if len(tool["tools"]) > 1:
                    description = (f"Shared instructions for all {tool['name']}__* tools:\n"
                                   f"{shared}\n\nThis function:\n{description}")
                else:
                    description = shared + "\n" + description
            if description:
                copied["description"] = description
            flattened.append(copied)
    if not aliases:
        return {}
    request["tools"] = flattened
    history = request.get("input")
    for item in history if isinstance(history, list) else ():
        if not isinstance(item, dict) or item.get("type") != "function_call":
            continue
        name = aliases.get((item.get("namespace"), item.get("name")))
        if name:
            item.pop("namespace")
            item["name"] = name
    return {name: pair for pair, name in aliases.items()}


def restore(line, aliases):
    """Restore aliases in a complete SSE event or a non-streaming Responses reply."""
    if b"function_call" not in line or not line.startswith((b"data:", b"{")):
        return line
    prefix = b"data: " if line.startswith(b"data:") else b""
    event = json.loads(line.removeprefix(b"data:"))
    if not isinstance(event, dict):
        return line
    response = event.get("response", event)
    items = [event.get("item")]
    if isinstance(response, dict) and isinstance(response.get("output"), list):
        items.extend(response["output"])
    changed = False
    for item in items:
        if not isinstance(item, dict) or item.get("type") != "function_call":
            continue
        if not isinstance(item.get("name"), str):
            continue
        pair = aliases.get(item["name"])
        if pair:
            item["namespace"], item["name"] = pair
            changed = True
    if not changed:
        return line
    ending = line[len(line.rstrip(b"\r\n")):]
    return prefix + json.dumps(event, ensure_ascii=False).encode() + ending
