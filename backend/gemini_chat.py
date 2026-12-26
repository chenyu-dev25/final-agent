"""Gemini CLI text, image and function turns on a SiliconFlow Chat endpoint.

The CLI owns permissions and execution. This module never runs a tool, accepts
arbitrary upstream URLs, or converts attachments into text.
"""
import base64
import json


def _inline_image(image):
    mime = image["mimeType"]
    data = image["data"]
    if mime not in ("image/png", "image/jpeg", "image/webp", "image/gif") or not data:
        raise ValueError("unsupported inline image")
    base64.b64decode(data, validate=True)
    return dict(type="image_url", image_url=dict(url=f"data:{mime};base64,{data}"))


def request(body, model):
    messages = []
    system = body.get("systemInstruction") or {}
    if system:
        messages.append(dict(role="system", content="\n".join(p["text"] for p in system["parts"])))
    pending = []
    for turn in body["contents"]:
        role = {"user": "user", "model": "assistant", "function": "tool"}[turn["role"]]
        parts, calls = [], []
        for p in turn["parts"]:
            if p.get("thought"):
                continue
            if "text" in p:
                parts.append(dict(type="text", text=p["text"]))
            elif "inlineData" in p and role == "user":
                parts.append(_inline_image(p["inlineData"]))
            elif "functionCall" in p and role == "assistant":
                f = p["functionCall"]
                cid = f.get("id") or f"call_{len(messages)}_{len(calls)}"
                pending.append((f["name"], cid))
                calls.append(dict(id=cid, type="function", function=dict(
                    name=f["name"], arguments=json.dumps(f.get("args", {}), ensure_ascii=False))))
            elif "functionResponse" in p and role in ("user", "tool"):
                f = p["functionResponse"]
                match = next((x for x in pending if x[0] == f["name"] and f.get("id", x[1]) == x[1]), None)
                if not match:
                    raise ValueError("unmatched tool result")
                pending.remove(match)
                messages.append(dict(role="tool", tool_call_id=match[1],
                                     content=json.dumps(f["response"], ensure_ascii=False)))
            else:
                raise ValueError("unsupported Gemini part")
        if parts or calls:
            content = (parts if any(p["type"] == "image_url" for p in parts)
                       else "\n".join(p["text"] for p in parts))
            msg = dict(role=role, content=content)
            if calls:
                msg["tool_calls"] = calls
            messages.append(msg)
    if pending:
        raise ValueError("missing tool result")
    payload = dict(model=model, messages=messages, stream=True)
    config = body.get("generationConfig") or {}
    if "maxOutputTokens" in config:
        payload["max_tokens"] = config["maxOutputTokens"]
    mode = body.get("toolConfig", {}).get("functionCallingConfig", {})
    tools = []
    if mode.get("mode") != "NONE":
        for group in body.get("tools", []):
            for fn in group["functionDeclarations"]:
                if mode.get("allowedFunctionNames") and fn["name"] not in mode["allowedFunctionNames"]:
                    continue
                schema = fn.get("parametersJsonSchema") or fn.get("parameters") or {"type": "object", "properties": {}}
                tools.append(dict(type="function", function=dict(name=fn["name"],
                    description=fn.get("description", ""), parameters=schema)))
    if tools:
        payload["tools"] = tools
    return payload


def stream(lines, model):
    """Forward text as it arrives. Emit a call only after receiving complete JSON."""
    calls = {}
    seen = False
    for line in lines:
        if not line.startswith(b"data:"):
            continue
        data = line[5:].strip()
        if data == b"[DONE]":
            break
        chunk = json.loads(data)
        if chunk.get("error") or chunk.get("model", model) != model:
            raise ValueError("invalid upstream receipt")
        seen |= chunk.get("model") == model
        for choice in chunk.get("choices", []):
            parts = []
            delta = choice.get("delta") or {}
            if delta.get("content"):
                parts.append(dict(text=delta["content"]))
            for call in delta.get("tool_calls", []):
                f = call["function"]
                acc = calls.setdefault(call["index"], {"name": "", "arguments": ""})
                for key in acc:
                    acc[key] += f.get(key) or ""
            stop = choice.get("finish_reason")
            if stop:
                if stop not in ("stop", "tool_calls") or not seen:
                    raise ValueError("incomplete upstream answer")
                for f in calls.values():
                    args = json.loads(f["arguments"] or "{}")
                    if not f["name"] or not isinstance(args, dict):
                        raise ValueError("invalid tool call")
                    parts.append(dict(functionCall=dict(name=f["name"], args=args)))
            candidate = dict(index=0, content=dict(role="model", parts=parts))
            if stop:
                candidate["finishReason"] = "STOP"
            if parts or stop:
                if not seen:
                    raise ValueError("missing model receipt")
                yield b"data: " + json.dumps(dict(candidates=[candidate], modelVersion=model)).encode() + b"\n\n"
            if stop:
                return
    raise ValueError("stream ended early")
