"""One read-only Feishu bot connection. The caller owns retries and message storage.

Wire format and event ACKs follow larksuite/oapi-sdk-python, lark_oapi/ws/
(client.py and pb/pbbp2_pb2.py). No event bodies or signed URLs are logged.
"""
from __future__ import annotations

from contextlib import closing
from functools import lru_cache
from http.client import HTTPSConnection
import json
import logging
import re
import threading
from time import monotonic
from typing import Callable
from urllib.parse import parse_qs, urlsplit

from runtime_protocols import tls_context


_MAX_BYTES = 8 * 1024 * 1024
_PLACEHOLDERS = {
    "image": "[图片]", "img": "[图片]", "file": "[文件]", "media": "[视频]",
    "audio": "[语音]", "sticker": "[表情]", "interactive": "[消息卡片]",
    "share_chat": "[群名片]", "share_user": "[个人名片]", "merge_forward": "[合并转发]",
    "location": "[位置]", "folder": "[文件夹]", "post": "[富文本]", "text": "[文本]",
}


@lru_cache(maxsize=1)
def _frame_type():
    """Build the two pbbp2.proto messages in a private pool, without protoc."""
    from google.protobuf import descriptor_pb2, descriptor_pool
    from google.protobuf.message_factory import GetMessageClass

    field = descriptor_pb2.FieldDescriptorProto
    schema = descriptor_pb2.FileDescriptorProto(name="pbbp2.proto", package="pbbp2", syntax="proto2")
    header = schema.message_type.add(name="Header")
    for number, name in enumerate(("key", "value"), 1):
        header.field.add(name=name, number=number, type=field.TYPE_STRING, label=field.LABEL_REQUIRED)
    frame = schema.message_type.add(name="Frame")
    for number, name in enumerate(("SeqID", "LogID", "service", "method"), 1):
        kind = field.TYPE_UINT64 if number <= 2 else field.TYPE_INT32
        frame.field.add(name=name, number=number, type=kind, label=field.LABEL_REQUIRED)
    frame.field.add(name="headers", number=5, type=field.TYPE_MESSAGE,
                    type_name=".pbbp2.Header", label=field.LABEL_REPEATED)
    for number, name in enumerate(("payload_encoding", "payload_type", "payload", "LogIDNew"), 6):
        kind = field.TYPE_BYTES if name == "payload" else field.TYPE_STRING
        frame.field.add(name=name, number=number, type=kind, label=field.LABEL_OPTIONAL)
    pool = descriptor_pool.DescriptorPool()
    pool.Add(schema)
    return GetMessageClass(pool.FindMessageTypeByName("pbbp2.Frame"))


def _interval(config: dict | None, default: int = 120) -> int:
    value = (config or {}).get("PingInterval")
    return value if type(value) is int and value > 0 else default


def _endpoint(app_id: str, secret: str, context) -> tuple[str, int, int]:
    # Do not follow redirects with the credentials. The signed WSS URL is short-lived.
    with closing(HTTPSConnection("open.feishu.cn", timeout=5, context=context)) as conn:
        conn.request("POST", "/callback/ws/endpoint",
                     body=json.dumps({"AppID": app_id, "AppSecret": secret}).encode(),
                     headers={"Content-Type": "application/json", "locale": "zh"})
        response = conn.getresponse()
        if response.status != 200:
            raise ConnectionError()
        result = json.loads(response.read(65536))
    if result.get("code") != 0:
        raise ConnectionError()
    data = result["data"]
    url = data["URL"]
    parts = urlsplit(url)
    if (parts.scheme != "wss" or parts.fragment or parts.path != "/ws/v2"
            or not re.fullmatch(r"msg-frontier(?:-[a-z0-9]+)*\.feishu\.cn(?::443)?", parts.netloc)
            or re.search(r"[\x00-\x20\x7f]", url)):
        raise ValueError()
    service, = parse_qs(parts.query, max_num_fields=64)["service_id"]
    if not service.isdecimal() or not 0 < int(service) < 2 ** 31:
        raise ValueError()
    return url, int(service), _interval(data.get("ClientConfig"))


def _inline(node: dict) -> str:
    tag = node.get("tag")
    if tag == "at":
        name = node.get("user_name") or node.get("user_id") or "用户"
        return "@" + name.lstrip("@")
    if tag == "emotion":
        return "[" + (node.get("emoji_type") or "表情") + "]"
    if tag in ("text", "a", "md", "code_block"):
        return node.get("text") or node.get("href") or ""
    return _PLACEHOLDERS.get(tag, "")


def _text(message: dict) -> str:
    kind = message["message_type"]
    placeholder = _PLACEHOLDERS.get(kind, "[其他消息]")
    if kind not in ("text", "post"):
        return placeholder
    content = message["content"]
    if isinstance(content, str):
        content = json.loads(content)
    if kind == "text":
        text = content.get("text") or ""
    else:
        # Receive events typically have a single post. Also accept localized posts.
        post = content.get("post") or content
        if "content" not in post:
            post = post.get("zh_cn") or next((v for v in post.values() if isinstance(v, dict)), {})
        lines = [post.get("title") or ""]
        for row in post.get("content") or []:
            lines.append("".join(_inline(node) for node in row))
        text = "\n".join(lines)
    names = {m["key"]: "@" + m["name"].lstrip("@") for m in message.get("mentions") or []
             if m.get("key") and m.get("name")}
    text = re.sub(r"@_user_\d+", lambda m: names.get(m[0], m[0]), text)
    return text.strip() or placeholder


def _item(payload: bytes, app_id: str) -> dict | None:
    envelope = json.loads(payload)
    header = envelope.get("header") or {}
    if header.get("event_type") != "im.message.receive_v1" or header.get("app_id", app_id) != app_id:
        return None
    event = envelope["event"]
    sender = event["sender"]
    if sender.get("sender_type") != "user":
        return None
    ids = sender["sender_id"]
    author = ids.get("open_id") or ids.get("user_id") or ids.get("union_id")
    msg = event["message"]
    chat_id, message_id = msg["chat_id"], msg["message_id"]
    if not all(isinstance(v, str) and v.strip() for v in (author, chat_id, message_id)):
        raise ValueError()
    direct = msg["chat_type"] == "p2p"
    name = sender.get("name") or author
    return {
        "messageId": message_id, "sessionId": chat_id, "direct": direct,
        "groupName": name if direct else (msg.get("chat_name") or chat_id),
        "sender": author, "senderName": name, "text": _text(msg),
        "timestamp": int(msg.get("create_time") or header["create_time"]),
        # Mentions can refer to any user. No profile or bot-info requests are made.
        "mentioned": bool(msg.get("mentions")),
    }


def _combine(pending: dict, headers: dict, payload: bytes) -> bytes | None:
    total, seq = int(headers.get("sum", "1")), int(headers.get("seq", "0"))
    if not (0 <= seq < total <= 256):
        raise ValueError()
    if total == 1:
        return payload
    now = monotonic()
    for key, (deadline, _) in list(pending.items()):
        if deadline <= now:
            del pending[key]
    key = headers["message_id"]
    if not key or (key not in pending and len(pending) >= 32):
        raise ValueError()
    _, parts = pending.setdefault(key, (now + 5, [None] * total))
    if len(parts) != total or parts[seq] not in (None, payload):
        raise ValueError()
    parts[seq] = payload
    if sum(len(p) for _, chunks in pending.values() for p in chunks if p) > _MAX_BYTES:
        raise ValueError()
    if None in parts:
        return None
    del pending[key]
    return b"".join(parts)


def listen(app_id: str, secret: str, stop: threading.Event, ready: Callable[[], None],
           receive: Callable[[dict], None]) -> None:
    """Run one session. A failed delivery raises before ACK so Feishu can retry."""
    if stop.is_set():
        return
    if not app_id.strip() or not secret.strip():
        raise ValueError("请填写飞书应用的 App ID 和 App Secret")
    try:
        from websockets.sync.client import connect
        Frame = _frame_type()
    except ImportError:
        raise ImportError("飞书长连接需要 websockets 和 protobuf") from None

    # Even global DEBUG logging must not expose the ticket in the WS handshake.
    logger = logging.Logger("feishu.websocket")
    logger.disabled = True
    problem = "无法获取飞书长连接地址，请检查应用凭据和网络"
    try:
        context = tls_context()
        url, service, interval = _endpoint(app_id, secret, context)
        if stop.is_set():
            return
        problem = "飞书长连接建立失败"
        with connect(url, ssl=context, open_timeout=5, close_timeout=1, proxy=None,
                     logger=logger, max_size=_MAX_BYTES) as ws:
            if stop.is_set():
                return
            ready()
            ping = Frame(SeqID=0, LogID=0, service=service, method=0)
            ping.headers.add(key="type", value="ping")
            pending = {}
            last_ping = None
            while not stop.is_set():
                problem = "飞书长连接中断"
                now = monotonic()
                if last_ping is None or now - last_ping >= interval:
                    ws.send(ping.SerializeToString())
                    last_ping = now
                try:
                    packet = ws.recv(timeout=0.5)
                except TimeoutError:
                    continue
                if stop.is_set():
                    return
                problem = "飞书事件解析失败"
                frame = Frame.FromString(packet)
                if not frame.IsInitialized():
                    raise ValueError()
                headers = {h.key: h.value for h in frame.headers}
                if frame.method == 0:
                    if headers.get("type") == "pong" and frame.payload:
                        interval = _interval(json.loads(frame.payload), interval)
                    continue
                if frame.method != 1 or headers.get("type") != "event":
                    continue
                body = _combine(pending, headers, frame.payload)
                if body is None:
                    continue
                started = monotonic()
                item = _item(body, app_id)
                if item is not None:
                    problem = "飞书消息接收处理失败"
                    if receive(item) is False:
                        raise ConnectionError()
                # Deliberately filtered events are consumed as no-ops. This ACK
                # acknowledges transport only, with no response message or card.
                problem = "飞书事件确认失败"
                frame.headers.add(key="biz_rt", value=str(int((monotonic() - started) * 1000)))
                frame.payload = b'{"code":200}'
                ws.send(frame.SerializeToString())
    except Exception:
        if not stop.is_set():
            raise ConnectionError(problem) from None
