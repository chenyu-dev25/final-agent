"""Receive DingTalk bot callbacks over one Stream connection. No chat replies.

Wire protocol: https://opensource.dingtalk.com/developerpedia/docs/learn/stream/protocol/
"""
from __future__ import annotations

import http.client
import json
import logging
import re
import threading
from contextlib import closing
from typing import Callable
from urllib.parse import urlencode

from runtime_protocols import tls_context


_TOPIC = "/v1.0/im/bot/messages/get"
_PLACEHOLDERS = {
    "picture": "[图片]", "image": "[图片]", "file": "[文件]",
    "audio": "[语音]", "voice": "[语音]", "video": "[视频]",
}


def _stream_uri(app_id, secret, context):
    # A single POST to a fixed host, without redirects or credential logging.
    body = json.dumps({
        "clientId": app_id, "clientSecret": secret,
        "subscriptions": [{"type": "CALLBACK", "topic": _TOPIC}],
    }).encode()
    with closing(http.client.HTTPSConnection("api.dingtalk.com", timeout=8, context=context)) as conn:
        conn.request("POST", "/v1.0/gateway/connections/open", body,
                     {"Content-Type": "application/json", "Accept": "application/json"})
        response = conn.getresponse()
        if response.status != 200:
            raise ConnectionError
        result = json.loads(response.read(65536))
    endpoint, ticket = result["endpoint"], result["ticket"]
    # DingTalk assigns the host and path dynamically. Reject userinfo, queries,
    # non-TLS endpoints and domains outside DingTalk before adding the ticket.
    if not re.fullmatch(r"wss://(?:[a-z0-9-]+\.)+dingtalk\.com(?::443)?/[\w./~-]+",
                        endpoint, flags=re.ASCII | re.IGNORECASE):
        raise ValueError
    if not isinstance(ticket, str) or not ticket.strip():
        raise ValueError
    return endpoint + "?" + urlencode({"ticket": ticket})


def _text(msg: dict) -> str:
    kind = msg["msgtype"]
    if kind == "text":
        return msg["text"]["content"].strip() or "[文本消息]"
    if kind == "richText":
        parts = []
        for part in msg["content"]["richText"]:
            if isinstance(part.get("text"), str):
                parts.append(part["text"])
            elif "downloadCode" in part:
                parts.append("[图片]")
            else:
                parts.append(_PLACEHOLDERS.get(part.get("type"), "[附件]"))
        return "".join(parts).strip() or "[富文本消息]"
    return _PLACEHOLDERS.get(kind, "[其他消息]")


def _item(msg: dict, headers: dict) -> dict:
    # Store only inbox fields. Never forward sessionWebhook or downloadCode.
    sender = (msg.get("senderStaffId") or msg.get("senderId") or "").strip()
    session = (msg.get("conversationId") or "").strip()
    if not sender or not session:
        raise ValueError
    name = (msg.get("senderNick") or "").strip() or sender
    direct = str(msg["conversationType"]) == "1"
    group = name if direct else (msg.get("conversationTitle") or "").strip() or session
    robot = msg.get("chatbotUserId")
    mentioned = msg.get("isInAtList") in (True, "true") or bool(robot and any(
        user.get("dingtalkId") == robot for user in msg.get("atUsers") or []
    ))
    return {
        "messageId": (msg.get("msgId") or "").strip() or headers["messageId"],
        "sessionId": session, "groupName": group,
        "sender": sender, "senderName": name,
        "direct": direct, "text": _text(msg),
        "timestamp": int(msg.get("createAt") or headers["time"]), "mentioned": mentioned,
    }


def _handle(stream, frame, receive):
    headers = frame["headers"]
    kind, topic = frame["type"], headers["topic"]
    if kind == "SYSTEM" and topic == "disconnect":
        raise ConnectionError
    if (kind, topic) not in (("SYSTEM", "ping"), ("CALLBACK", _TOPIC)):
        return
    delivery_id = headers["messageId"]
    if not isinstance(delivery_id, str) or not delivery_id.strip():
        raise ValueError
    data = frame["data"]
    if isinstance(data, str):
        data = json.loads(data)
    if kind == "SYSTEM":
        ack = {"opaque": data["opaque"]}
    else:
        if receive(_item(data, headers)) is False:
            raise ConnectionError
        ack = {"response": None}
    # The delivery ID belongs to the envelope, not the chat message.
    stream.send(json.dumps({
        "code": 200, "message": "OK", "data": json.dumps(ack),
        "headers": {"contentType": "application/json", "messageId": delivery_id},
    }))


def listen(app_id: str, secret: str, stop: threading.Event, ready: Callable[[], None],
           receive: Callable[[dict], None]) -> None:
    """Return on stop. Let the caller reconnect with a fresh single-use ticket."""
    if stop.is_set():
        return
    try:
        from websockets.sync.client import connect
    except ImportError:
        raise ImportError("钉钉长连接需要 websockets") from None

    # WebSocket debug logs can include both the request target and full frames.
    logger = logging.Logger(__name__)
    logger.disabled = True
    problem = "钉钉 Stream 注册失败，请检查应用凭据、机器人配置和网络"
    try:
        context = tls_context()
        uri = _stream_uri(app_id, secret, context)
        if stop.is_set():
            return
        problem = "钉钉 Stream 长连接建立失败"
        with connect(uri, ssl=context, logger=logger, open_timeout=8, close_timeout=1) as stream:
            if stop.is_set():
                return
            problem = "钉钉 Stream 连接中断或消息接收失败"
            ready()
            while not stop.is_set():
                try:
                    raw = stream.recv(timeout=0.5)
                except TimeoutError:
                    continue
                if not stop.is_set():
                    _handle(stream, json.loads(raw), receive)
    except Exception:
        # Do not expose a handshake URL, callback body or remote close reason.
        if not stop.is_set():
            raise ConnectionError(problem) from None
