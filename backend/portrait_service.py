"""Local, read-only projections of the main conversation for Settings."""
from __future__ import annotations

import json
import sqlite3
import time
from contextlib import closing
from dataclasses import dataclass
from pathlib import Path

from portrait_graph import FACETS, build_graph, connected_graph, extract_traits, facet_for, is_user_event

SKILL = Path(__file__).parent / "skills" / "portrait-graph" / "SKILL.md"


def capture(text: str, request_id: str) -> dict:
    """Save traits atomically with the original event; nothing is sent to Pi."""
    event = {"kind": "user", "request_id": request_id, "text": text}
    try:
        traits = extract_traits(text) if is_user_event(event) else []
    except Exception:
        # A curator failure must not prevent sending the message. Leave the
        # field absent so the projection can retry like any pre-skill event.
        return {"time": time.time()}
    return {"time": time.time(), "portrait_traits": traits}


LOCAL_PORTRAIT = Path.home() / ".fa" / "portrait.json"


@dataclass(frozen=True)
class DesktopArchive:
    """The owner's existing excerpts, for the authenticated trial view only."""
    path: Path
    state_path: Path

    def visible(self, graph: dict) -> dict:
        from portrait_review import apply_reviews
        graph = apply_reviews(graph, self.path.with_name("portrait-reviews.json"))
        # A withdrawal of a mixed (chat + excerpt) relation lives in SQLite.
        # Read just those keys. Opening a second StateStore would run migrations.
        db = self.state_path
        if db.is_symlink():
            raise OSError("invalid portrait state path")
        if db.exists():
            with closing(sqlite3.connect(db.as_uri() + "?mode=ro", uri=True, timeout=.5)) as conn:
                conn.execute("PRAGMA query_only=ON")
                if conn.execute("PRAGMA table_info(memory_relations)").fetchone():
                    hidden = set(conn.execute(
                        "SELECT source,relation,target FROM memory_relations WHERE through>0"))
                    graph["edges"] = [e for e in graph["edges"]
                                      if (e["source"], e["relation"], e["target"]) not in hidden]
        return graph


def _timestamp(value) -> int | float | None:
    # Unix seconds only. Discard invalid and future timestamps, never use
    # the import time or the file's modification time as a conversation date.
    return value if type(value) in (int, float) and 0 < value <= time.time() else None


def _import_basis(record: dict) -> str:
    if record.get("basis") in ("explicit", "observed", "tentative"):
        return record["basis"]
    if "摘要" in record["kind"]:
        return "observed"
    if "原文" in record["kind"] or "原话" in record["kind"]:
        return "explicit"
    return "tentative"


def _local_evidence(path: Path):
    """Optional, owner-only snapshot. Negative ids never collide with live turns."""
    try:
        if path.is_symlink() or not path.is_file() or path.stat().st_size > 2_000_000:
            return {}, []
        data = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError, RecursionError):
        return {}, []
    if not isinstance(data, dict) or not isinstance(data.get("records"), list):
        return {}, []
    refs = []
    for i, record in enumerate(data["records"], 1):
        if not isinstance(record, dict) or not isinstance(record.get("traits"), list):
            continue
        if not all(isinstance(record.get(key), str) for key in ("title", "kind", "text")):
            continue
        refs.append({"kind": "user", "seq": -i, "portrait_traits": record["traits"],
                     "time": _timestamp(record.get("time")), "basis": _import_basis(record),
                     "excerpt": record["text"][:4096], "title": record["title"][:120],
                     "origin": record["kind"][:80]})
    return data, refs


def _project_facets(graph: dict, labels: dict[str, str]) -> None:
    # Facets reference final edge indices, never become entities or evidence.
    facets = {key: {"id": key, "label": label, "edges": []} for key, label in FACETS.items()}
    for index, edge in enumerate(graph["edges"]):
        evidence = [graph["sources"][seq] for seq in edge["sources"]]
        edge["time"] = max((s["time"] for s in evidence if s.get("time")), default=None)
        if "basis" not in edge:
            bases = {s.get("basis", "explicit") for s in evidence}
            edge["basis"] = next(b for b in ("explicit", "observed", "tentative") if b in bases)
        if edge["source"] != "me":
            continue
        if edge.get("facet") not in facets:
            edge["facet"] = facet_for(edge["relation"], labels[edge["target"]])
        facets[edge["facet"]]["edges"].append(index)
    graph["facets"] = list(facets.values())


def _merge_imports(stored: dict, refs: list[dict], archive: DesktopArchive | None = None) -> dict:
    """Union optional desktop-only imports with active DB rows, keeping tombstones."""
    def key(e):
        return e["source"], e["relation"], e["target"]

    blocked = {key(e) for e in stored.get("suppressed", [])}
    metadata = {key(e): e for e in stored["edges"]}
    labels = {n["id"]: n["label"] for n in stored["nodes"]}
    evidence = {k: set(e["sources"]) for k, e in metadata.items()}
    if refs:
        local = build_graph(refs)
        if archive:
            local = archive.visible(local)
        for n in local["nodes"]:
            labels.setdefault(n["id"], n["label"])
        for e in local["edges"]:
            k = key(e)
            if k not in blocked:
                evidence.setdefault(k, set()).update(e["sources"])
                if archive:
                    metadata.setdefault(k, e)
    graph = connected_graph(labels, evidence)
    for edge in graph["edges"]:
        data = metadata.get(key(edge), {})
        for field in ("basis", "confidence", "scope", "facet", "confirmed", "classified"):
            if field in data:
                edge[field] = data[field]
    return graph


def prepare_import(archive: DesktopArchive, review_path: Path | None, suppressed: list[dict]):
    """Use the same validated, connected relationships as the desktop preview."""
    data, refs = _local_evidence(archive.path)
    if (not refs or len(refs) != len(data["records"]) or
            any(len(r["text"]) > 4096 or len(r["title"]) > 120 or len(r["kind"]) > 80
                for r in data["records"])):
        raise ValueError("invalid or incomplete portrait archive")
    empty = {"nodes": [{"id": "me", "label": "我"}], "edges": [], "suppressed": suppressed}
    graph = _merge_imports(empty, refs, archive)
    if review_path:
        from portrait_review import apply_reviews
        graph = apply_reviews(graph, review_path)
    if not graph["edges"]:
        raise ValueError("no visible relationships to import")
    meta = {"name": data.get("name", "")[:40] if isinstance(data.get("name"), str) else "",
            "focus": [s for s in data["focus"][:6] if isinstance(s, str)]
            if isinstance(data.get("focus"), list) else []}
    return meta, _project(graph, [], meta, refs)


def snapshot(events: list[dict], *, local_path: Path | None = None, review_path: Path | None = None,
             stored: dict | None = None, archive: DesktopArchive | None = None) -> dict:
    # Once imported, the database owns the snapshot. Never re-read the old file,
    # even if the user has subsequently removed every imported relationship.
    if stored is not None and "archive" in stored:
        graph = _merge_imports(stored, [])
        return _project(graph, events, stored["archive"], stored.get("excerpts", []), local_archive=True)
    # An explicitly supplied trial file always wins, even if empty or invalid.
    if archive and stored is not None and local_path and not local_path.is_symlink() and not local_path.exists():
        local_path = archive.path
    else:
        archive = None
    data, refs = _local_evidence(local_path) if local_path else ({}, [])
    graph = build_graph(events + refs) if stored is None else _merge_imports(stored, refs, archive)
    if review_path is not None:
        from portrait_review import apply_reviews
        graph = apply_reviews(graph, review_path)
    return _project(graph, events, data, refs, local_archive=bool(archive))


def _project(graph, events, data, refs, *, local_archive=False):
    if refs:
        if isinstance(data.get("name"), str) and data["name"].strip():
            graph["nodes"][0]["label"] = data["name"].strip()[:40]
        # Keep the original orientation as new messages arrive.
        if isinstance(data.get("focus"), list):
            order = {s: i for i, s in enumerate(data["focus"][:6]) if isinstance(s, str)}
            labels = {n["id"]: n["label"] for n in graph["nodes"]}
            graph["edges"].sort(key=lambda e: order.get(labels[e["target"]], 6)
                                if e["source"] == "me" else 7)
    # Summaries contain only the extracted relationships. Never duplicate a
    # raw turn (e.g. a pasted log or file path) into the settings graph.
    sources = {}
    labels = {n["id"]: n["label"] for n in graph["nodes"]}
    for edge in graph["edges"]:
        summary = f'{labels[edge["source"]]} · {edge["relation"]} · {labels[edge["target"]]}'
        for seq in edge["sources"]:
            item = sources.setdefault(seq, {"text": ""})
            if len(item["text"]) < 96:
                item["text"] = (item["text"] + "  /  " + summary) if item["text"] else summary
    for event in events:
        if event["seq"] in sources:
            sources[event["seq"]]["time"] = _timestamp(event.get("time"))
    for ref in refs:
        if ref["seq"] in sources:
            sources[ref["seq"]].update({k: ref[k] for k in ("excerpt", "title", "origin", "time", "basis")})
    graph["sources"] = sources
    if local_archive and any(seq < 0 for seq in sources):
        graph["localArchive"] = True
    _project_facets(graph, labels)
    try:
        text = SKILL.read_text(encoding="utf-8")
        graph["skill"] = text.split("\n---\n", 1)[-1].strip()
    except OSError:
        graph["skill"] = ""
    return graph


def conversation(events: list[dict], seq: int) -> dict | None:
    """Recover the original screen segment, never mixing in a later session."""
    index = next((i for i, e in enumerate(events) if e["seq"] == seq), None)
    if index is None or not is_user_event(events[index]):
        return None
    start = index
    while start > 0 and events[start - 1]["kind"] != "stream_clear":
        start -= 1
    messages = []
    for i in range(start, len(events)):
        event = events[i]
        kind, text = event["kind"], event.get("text", "")
        if kind == "stream_clear":
            break
        if kind == "delivery":
            try:
                payload = json.loads(text)
            except (ValueError, TypeError):
                continue
            text = payload.get("text", "") if isinstance(payload, dict) else ""
        elif kind not in ("user", "router", "ack") or (
            kind == "router" and text.startswith("FA Router 已启动")
        ):
            continue
        if text:
            messages.append({"seq": event["seq"], "role": "user" if kind == "user" else "router",
                             "text": text})
    return {"seq": seq, "messages": messages}
