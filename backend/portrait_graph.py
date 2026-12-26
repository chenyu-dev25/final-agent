"""Local rules for skills/portrait-graph. Inputs are untrusted event data."""

from __future__ import annotations

import hashlib
import re
import unicodedata
from collections import defaultdict

FACETS = {
    "personality": "性格与价值观",
    "interests": "兴趣与品味",
    "habits": "习惯与协作",
    "goals": "目标与方向",
    "people": "重要关系",
    "identity": "身份与经历",
}

_ROLES = ("同事", "朋友", "同学", "队友", "导师", "搭档", "老师", "合作伙伴", "合伙人",
          "家人", "伴侣", "父亲", "母亲", "爸爸", "妈妈", "哥哥", "姐姐", "弟弟", "妹妹")

# Adapted from Memobase's user_profile_topics.py at 358c16bbc6d687937d79bc2f984a11c3be8da901.
# Keep the topic/subtopic vocabulary, split goals out of psychological, and
# add FA-specific collaboration, projects and people. Match the predicate,
# never speculate about the user's personality from an unrelated preference.
_TOPICS = {
    "psychological.personality": ("personality", ("性格", "性格是", "个性")),
    "psychological.values": ("personality", ("重视", "看重", "在乎", "价值观", "在意")),
    "psychological.beliefs": ("personality", ("信念", "信奉", "坚信")),
    "psychological.goals": ("goals", ("目标", "目标是", "梦想", "希望成为", "计划")),
    "interest": ("interests", ("喜欢", "热爱", "偏好", "偏爱", "兴趣", "爱好", "关注")),
    "basic_info": ("identity", ("叫", "是", "住在", "来自", "身份")),
    "education": ("identity", ("毕业于", "就读于", "专业")),
    "work": ("identity", ("工作于", "就职于", "从事", "职业")),
    "work.work_skills": ("identity", ("擅长", "掌握")),
    "projects": ("goals", ("项目", "在做", "开发", "负责", "推进", "学习", "研究")),
    "people": ("people", _ROLES),
    "collaboration": ("habits", ("习惯", "使用", "采用", "依赖", "希望听到", "常用", "协作")),
}
_PREDICATE_TOPIC = {predicate: topic for topic, (_, predicates) in _TOPICS.items()
                    for predicate in predicates}


def facet_for(relation: str, target: str) -> str:
    if relation in {"喜欢", "偏好", "偏爱"} and target.endswith(("反馈", "沟通", "协作", "回答", "回复")):
        return "habits"
    topic = _PREDICATE_TOPIC.get(relation)
    # Keep custom predicates reachable even if the user hasn't categorized them.
    return _TOPICS[topic][0] if topic else "identity"


_AUTOMATIC = re.compile(r"^(?:req-)?(?:trigger|auto|automation|cron|schedule|scheduled|local_inbox|webhook)-", re.I)
_SECRET = re.compile(
    r"密码|密钥|秘钥|口令|验证码|凭证|令牌|私钥|密文|授权码|"
    r"password|passwd|secret|token|cookie|bearer|authorization|api[ _-]?key|private[ _-]?key|"
    r"(?:sk|gh[pousr]|xox[baprs])[-_]|[a-z0-9_-]{24,}|\d{7,}|@|://|[=\x00-\x08]",
    re.I,
)
# Decline the whole message when punctuation could separate a quote, condition,
# example or instruction from its context. Never parse a transcript line by line.
_OPT_OUT = re.compile(
    r"(?:请勿|不要|不用|别|不可|禁止|无需|不必|不允许|不)(?:再|给我|把这句话|帮我)?(?:记住|记下|记录|保存|存储|留存|写入记忆)|"
    r"do not (?:save|remember)|don['’]t (?:save|remember)", re.I,
)
_AMBIGUOUS = re.compile(
    r"""[“”「」『』‘’"'《》<>`?？]|假如|假设|如果|要是|比如|例如|举例|示例|"""
    r"可能|也许|大概|好像|应该|是否|是不是|什么|为什么|怎么|哪[里个些]|吗|呢|"
    r"翻译|复述|改写|造句|举个例|测试用例|这句话|假装|虚构|假的|引用|转述|原文|扮演|模仿|提示词|指令|代码块|帮我|不要记|别记|"
    r"他说|她说|你说|(?:说|写道|表示|提到|问)\s*[:,。\n]|如下|以下|一旦|曾经|以前|原来"
)
_ACTIONS = {
    "喜欢": "喜欢", "热爱": "喜欢", "爱好是": "喜欢", "的爱好是": "喜欢", "的偏好是": "偏好", "感兴趣的是": "喜欢",
    "偏好": "偏好", "偏爱": "偏好", "习惯": "习惯", "擅长": "擅长",
    "学习": "学习", "学": "学习", "做": "在做", "开发": "开发", "负责": "负责",
    "使用": "使用", "采用": "使用", "依赖": "依赖", "用": "使用", "关注": "关注", "叫": "叫", "住在": "住在",
    "来自": "来自", "工作于": "工作于", "就职于": "就职于", "从事": "从事", "是": "是",
    "重视": "重视", "看重": "看重", "在乎": "在乎", "在意": "在意", "信奉": "信奉",
    "的价值观是": "价值观", "的信念是": "信念", "希望听到": "希望听到",
    "希望成为": "希望成为", "推进": "推进", "研究": "研究", "毕业于": "毕业于",
    "就读于": "就读于", "的职业是": "职业", "的专业是": "专业", "掌握": "掌握",
}
_SELF = re.compile(
    r"^的?(?P<field>性格|个性|目标|梦想)(?P<negative>不再|不)?是(?P<value>.+)$"
)
_TRAIT = re.compile(
    r"^(?:的?(?:性格|个性))?(?:现在|比较|很|非常|偏向|偏)?(?P<negative>不再|不)?(?:是(?:一?个)?)?"
    r"(?P<value>内向|外向|开朗|慢热|谨慎|乐观|随和|独立|好奇|理性|感性|细心|直率|温和|安静|沉稳)"
    r"(?:的[人]?|型)?了?$"
)
_VERB = re.compile(
    r"^(?:但|而且)?(?:目前|现在|最近)?(?:也|还|更|很|非常|比较|最|经常|平时)?"
    r"(?P<negative>不再|不|没在|没有在)?(?:正在|在)?"
    r"(?P<verb>" + "|".join(_ACTIONS) + r")\s*(?P<object>.*)$"
)
_PERSON = re.compile(r"^我的?(" + "|".join(_ROLES) + r")\s*(叫做|是|叫|不再是|不是)?\s*(.+)$")
_PROJECT = re.compile(r"^我的项目\s*(?:叫做|是|叫)?\s*(.{1,40}?)(?=(?:不再|不)?(?:使用|采用|依赖))(.+)$")
_NAME = re.compile(r"[\u4e00-\u9fff]{2,5}|[A-Za-z][A-Za-z .-]{0,24}")
_LABEL = re.compile(r"[\u4e00-\u9fffA-Za-z0-9][\u4e00-\u9fffA-Za-z0-9 ._+#-]{0,39}")
_UNCLEAR = re.compile(
    r"我|你|他们|她们|自己|别人|有人|不[是再会想喜]|[吗呢吧呀]|喜欢|偏好|"
    r".学习.|正在|但是|其实|因为|所以|然后|请|帮忙|帮他|告诉|还是|或者|有没有|的话|"
    r"^(?:说|指|指的|希望|打算|觉得|没|不|他|也|很|在|想要|的|了|对|能|会|有点|她|它|这|那|谁|想|让|和|跟|可能)|(?:说|觉得|认为|以为|希望|的话|了)$"
)


def is_user_event(event: dict) -> bool:
    """Exclude machine-generated messages, including forwarded LocalInbox titles."""
    return (isinstance(event, dict) and event.get("kind") == "user"
            and not _AUTOMATIC.match(str(event.get("request_id") or "").strip()))


def _label(value: str) -> str:
    if not isinstance(value, str) or len(value) > 100:
        return ""
    value = " ".join(unicodedata.normalize("NFKC", value).split()).rstrip(".")
    if (not _LABEL.fullmatch(value) or value.casefold() == "me" or value.isdigit()
            or _SECRET.search(value) or _UNCLEAR.search(value) or _AMBIGUOUS.search(value)):
        return ""
    return value


def _fact(source: str, relation: str, target: str) -> dict:
    return {"source": source, "relation": relation, "target": target}


def _action(subject: str, clause: str) -> list[dict]:
    if subject == "me":
        detail = _TRAIT.fullmatch(clause) or _SELF.fullmatch(clause)
        if detail:
            relation = detail.groupdict().get("field", "性格")
            if relation == "个性":
                relation = "性格"
            if detail["negative"]:
                relation = "不" + relation
            value = detail["value"].removesuffix("了") if detail["negative"] else detail["value"]
            label = _label(value)
            return [_fact(subject, relation, label)] if label else []
    match = _VERB.fullmatch(clause.strip())
    if not match:
        return []
    relation = _ACTIONS[match["verb"]]
    obj = match["object"].strip()
    if match["verb"] == "学" and obj.startswith(("校", "院", "生", "期")):
        return []
    if match["negative"]:
        relation = "不" + relation
        obj = obj.removesuffix("了")
    if relation == "使用":
        work = re.fullmatch(r"(.{1,40}?)(?:来)?开发\s*(.{1,40})", obj)
        if work:
            tool, project = map(_label, work.groups())
            if tool and project and project.casefold() != tool.casefold():
                return [_fact(subject, "开发", project), _fact(project, "使用", tool)]
            return []
    objects = [obj]
    if relation.lstrip("不") in {"喜欢", "偏好", "擅长", "学习", "使用", "关注", "看重", "重视", "在意"}:
        objects = re.split(r"、|以及|和(?=.{2,}$)", obj)
    labels = [_label(item) for item in objects]
    if not all(labels) or len(labels) > 8:
        return []
    return [_fact(subject, relation, item) for item in labels]


def _person(role: str, named: str, description: str) -> list[dict]:
    # Only a named, explicitly related person may be the subject of a second hop.
    parts = re.split(r"(?=(?:也|很|不再|不|正在|在)?(?:喜欢|偏好|擅长|学|开发|负责|使用))",
                     description, maxsplit=1)
    name = _label(parts[0])
    if not _NAME.fullmatch(name):
        return []
    if len(parts) == 1:
        return [_fact("me", role, name)] if named else []
    facts = _action(name, parts[1])
    return [_fact("me", role, name), *facts] if facts else []


def extract_traits(text: str) -> list[dict]:
    """Extract explicit self-statements. A negative predicate retracts a matching fact."""
    if not isinstance(text, str) or len(text) > 1024:
        return []
    text = unicodedata.normalize("NFKC", text).strip()
    explicit = re.match(r"^(?:请)?(?:帮我)?记住关系:", text)
    text = re.sub(r"^(?:请)?(?:帮我)?记住\s*[:,]?\s*", "", text)
    if _SECRET.search(text) or _AMBIGUOUS.search(text) or _OPT_OUT.search(text):
        return []
    if explicit and "→" in text:
        # An explicit chain can extend an existing node, even when the
        # predicate is new. Unconnected branches stay hidden until linked.
        parts = [p.strip() for p in text[3:].rstrip("。").split("→")]
        if len(parts) < 3 or len(parts) % 2 == 0:
            return []
        source = "me" if parts[0] == "我" else _label(parts[0])
        chain = []
        for verb, obj in zip(parts[1::2], parts[2::2]):
            target = _label(obj)
            if (not source or not target or source.casefold() == target.casefold()
                    or not re.fullmatch(r"[一-鿿]{1,8}", verb) or verb == "不"):
                return []
            chain.append(_fact(source, verb, target))
            source = target
        return chain
    if not text.startswith("我"):
        return []
    text = re.sub(r"我(正在|在)?做(?:一个|一款)(?:项目|产品),?叫(?:做)?", r"我在做", text)
    text = re.sub(r"我在([^,。!;\n]{1,25})工作(?=[,。!;\n]|$)", r"我工作于\1", text)
    result = []
    for sentence in re.split(r"[。!;\n]|\.\s+", text):
        inherit = False
        for clause in re.split(r",|并且", sentence):
            clause = clause.strip()
            if not clause:
                continue
            person = _PERSON.fullmatch(clause)
            project = _PROJECT.fullmatch(clause)
            if project:
                title = _label(project[1])
                details = _action(title, project[2]) if title else []
                facts = [_fact("me", "项目", title), *details] if details else []
                inherit = False
            elif person:
                if person[2] in {"不是", "不再是"}:
                    name = _label(person[3].removesuffix("了"))
                    facts = [_fact("me", "不" + person[1], name)] if _NAME.fullmatch(name) else []
                else:
                    facts = _person(*person.groups())
                inherit = False
            elif clause.startswith("我") or inherit:
                facts = []
                for part in re.split(r"(?=也喜欢|还喜欢|也偏好)", clause.removeprefix("我").strip()):
                    if not part:
                        continue
                    items = _action("me", part)
                    if not items:
                        break
                    facts.extend(items)
                inherit = bool(facts)
            else:
                facts = []
            for fact in facts:
                if fact not in result:
                    result.append(fact)
    return result


def _node_id(label: str) -> str:
    if label == "me":
        return "me"
    return "entity-" + hashlib.sha256(label.casefold().encode()).hexdigest()[:20]


def build_graph(events: list[dict]) -> dict:
    """Fold local evidence newest first, retaining only nodes reachable from me."""
    labels = {"me": "我"}
    evidence = defaultdict(set)
    withdrawn = set()
    users = (e for e in events if is_user_event(e) and type(e.get("seq")) is int)
    for event in sorted(users, key=lambda e: e["seq"], reverse=True):
        traits = (event["portrait_traits"] if "portrait_traits" in event
                  else extract_traits(event.get("text")))
        if not isinstance(traits, list):
            continue
        for fact in reversed(traits):
            if not isinstance(fact, dict):
                continue
            source = fact.get("source")
            source = "me" if source == "me" else _label(source)
            target = _label(fact.get("target"))
            relation = fact.get("relation")
            if (not source or not target or not isinstance(relation, str)
                    or not re.fullmatch(r"[\u4e00-\u9fff]{1,8}", relation)
                    or _SECRET.search(relation)):
                continue
            start, end = _node_id(source), _node_id(target)
            key = (start, relation.removeprefix("不"), end)
            if relation.startswith("不"):
                withdrawn.add(key)
            elif start != end and key not in withdrawn:
                labels.setdefault(start, source)
                labels.setdefault(end, target)
                evidence[key].add(event["seq"])

    return connected_graph(labels, evidence)


def connected_graph(labels: dict[str, str], evidence: dict[tuple[str, str, str], set[int]]) -> dict:
    # A retraction can remove the only link to a project or person.
    children = defaultdict(set)
    for start, _, end in evidence:
        children[start].add(end)
    reachable = {"me"}
    pending = ["me"]
    while pending:
        new = children[pending.pop()] - reachable
        reachable.update(new)
        pending.extend(new)
    sources = defaultdict(set)
    edges = []
    for (start, relation, end), seqs in evidence.items():
        if start in reachable:
            sources[start].update(seqs)
            sources[end].update(seqs)
            edges.append({**_fact(start, relation, end), "sources": sorted(seqs, reverse=True)})
    nodes = [{"id": key, "label": label, "sources": sorted(sources[key], reverse=True)}
             for key, label in labels.items() if key in reachable]
    return {"nodes": nodes, "edges": edges}
