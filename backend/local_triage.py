"""Conservative Chinese semantic triage. No network, changes of source state or transcript storage."""
from __future__ import annotations

import hashlib
import re
import threading

# Contrastive examples, not a general purpose instruction model.
QUIET = ("收到", "已收到谢谢", "好的", "知道了", "谢谢大家", "辛苦大家了", "好滴辛苦啦", "早上好",
         "哈哈哈", "欢迎新同学加入", "系统通知：打卡提醒", "点赞", "感谢支持")
KEEP = ("收到请加一下权限", "请确认", "帮我看看", "收到我看看", "请发一下链接", "今天上线",
        "部署失败", "紧急告警", "稍等我来处理", "有问题", "进度怎么样", "明天开会")
_PROTECT = re.compile(r"[?？@:/]|请|帮|能否|需要|怎么|吗|查|确认|一下|给我|提醒我|今天|明天|截止|完成|处理|问题|风险|异常|告警|上线|反馈|尽快|审批|申请|故障|失败|阻塞|紧急|权限|马上|修复|发布|[0-9]")
_SOCIAL = re.compile(r"收到|好[的滴哒]|谢|辛苦|感谢|点赞|赞|哈哈|明白|知道了|早上好|欢迎|打卡提醒|^ok$|^嗯+$", re.I)


def local_embeddings(texts):
    """Share the offline encoder and yield the router lock between small batches."""
    from tier_router import _get_squilla_model
    import numpy as np
    model = _get_squilla_model()
    if model is None:
        raise RuntimeError("BGE unavailable")
    batches = []
    for start in range(0, len(texts), 8):
        rows = texts[start:start+8]
        with model._lock:
            vectors = model._encoder.encode(rows, segment_kinds=["current_request"] * len(rows))
        batches.append(vectors / np.maximum(np.linalg.norm(vectors, axis=1, keepdims=True), 1e-9))
    return np.concatenate(batches)


def related_embeddings(texts, *, deadline=None, cache=None):
    """Use the same offline BGE session for chat. Do not mix variable-width
    inference with the Squilla tier model's fixed-width feature cache.
    """
    import time
    import numpy as np
    from tier_router import _get_squilla_model
    from squilla_local._vendor.features.runtime import _tokenizer_content_ids, truncate_content_tokens

    model = _get_squilla_model()
    if model is None:
        raise RuntimeError("BGE unavailable")
    encoder = model._encoder
    vectors = {} if cache is None else cache
    with model._lock:
        specs = encoder._input_specs()
        width = specs["input_ids"].shape[1]
    for text in dict.fromkeys(texts):
        if text in vectors:
            continue
        with model._lock:
            if deadline is not None and time.monotonic() >= deadline:
                raise TimeoutError("local selection deadline")
            ids = _tokenizer_content_ids(encoder.tokenizer, text)
            tokens = truncate_content_tokens("current_request", ids, max_content_tokens=encoder.max_content_tokens)
            sequence = [encoder.cls_token_id, *tokens, encoder.sep_token_id]
            vector = encoder._run_sequence(sequence, specs=specs, width=width if isinstance(width, int) else len(sequence))
        vectors[text] = vector / max(np.linalg.norm(vector), 1e-9)
    return np.stack([vectors[text] for text in texts])


class LocalTriage:
    def __init__(self):
        self.lock = threading.Lock()
        self.reference = None
        self.cache = {}
        self.status = "等待本机模型"

    def scores(self, texts):
        if self.reference is None:
            self.reference = local_embeddings(QUIET + KEEP)
        sim = local_embeddings(texts) @ self.reference.T
        return [(float(max(row[:len(QUIET)])), float(max(row[len(QUIET):]))) for row in sim]

    def classify(self, candidates):
        pending = {}
        for c in candidates:
            msg = str(c.get("text") or c.get("snippet") or "").strip().strip(" 。.!！~～，,👍")
            if (c.get("source") != "local_inbox" or c.get("status") != "pending" or c.get("mentioned")
                    or c.get("attachments") or c.get("messageCount", 1) != 1 or c.get("note")
                    or not msg or len(msg) > 30 or _PROTECT.search(msg) or not _SOCIAL.search(msg)):
                continue
            key = hashlib.sha256(msg.encode()).digest()
            pending.setdefault(key, (msg, []))[1].append(c)
        if not pending:
            return
        with self.lock:
            try:
                missing = [k for k in pending if k not in self.cache]
                if len(self.cache) + len(missing) > 1200:
                    self.cache.clear()
                    missing = list(pending)
                for start in range(0, len(missing), 8):
                    keys = missing[start:start+8]
                    self.cache.update(zip(keys, self.scores([pending[k][0] for k in keys]), strict=True))
                self.status = "本机 BGE 已就绪"
                for key, (_, rows) in pending.items():
                    quiet, action = self.cache[key]
                    if quiet >= .82 and quiet - action >= .09:
                        for c in rows:
                            c.update(folded=True, priorityReason="本机 BGE · 寒暄、致谢或例行通知")
            except Exception:
                self.status = "本机模型不可用，已保留全部消息"
