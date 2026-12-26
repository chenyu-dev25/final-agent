"""Private, local corrections over the graph. Never edit chat events or imports."""
from __future__ import annotations

import hashlib
import json
import os
from pathlib import Path
import tempfile
import threading

from portrait_graph import FACETS, connected_graph

# A single desktop backend handles concurrent requests on different threads.
_WRITE_LOCK = threading.Lock()
_MAX_BYTES = 2_000_000


class InvalidReview(ValueError):
    pass


def _key(edge: dict) -> str:
    # No free-form text or user labels are needed on disk.
    return hashlib.sha256("\0".join(edge[k] for k in ("source", "relation", "target")).encode()).hexdigest()


def _load(path: Path) -> dict:
    # A damaged overlay must not silently re-expose or overwrite removed items.
    if path.is_symlink() or (path.exists() and not path.is_file()):
        raise OSError("invalid review path")
    try:
        with path.open("rb") as stream:
            content = stream.read(_MAX_BYTES + 1)
    except FileNotFoundError:
        return {}
    if len(content) > _MAX_BYTES:
        raise ValueError("oversized review file")
    records = json.loads(content)
    if not isinstance(records, dict) or any(
        not isinstance(r, dict) or not r or set(r) - {"through", "facet", "confirmed"}
        or type(r.get("through", 0)) is not int or r.get("through", 0) < 0
        or ("facet" in r and (not isinstance(r["facet"], str) or r["facet"] not in FACETS))
        or ("confirmed" in r and r["confirmed"] is not True)
        for r in records.values()
    ):
        raise ValueError("invalid reviews")
    return records


def _save(path: Path, records: dict):
    payload = json.dumps(records, separators=(",", ":")).encode()
    if len(payload) > _MAX_BYTES:
        raise OSError("review file too large")
    path.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
    temp = tempfile.NamedTemporaryFile(dir=path.parent, delete=False)
    try:
        with temp:
            temp.write(payload)
            temp.flush()
            os.fsync(temp.fileno())
        os.replace(temp.name, path)
    finally:
        Path(temp.name).unlink(missing_ok=True)


def apply_reviews(graph: dict, review_path: Path) -> dict:
    records = _load(review_path)
    if not records:
        return graph
    labels = {n["id"]: n["label"] for n in graph["nodes"]}
    evidence = {}
    for edge in graph["edges"]:
        sources = edge["sources"]
        entry = records.get(_key(edge), {})
        if "through" in entry:
            # Negative IDs are read-only imports. A new explicit chat event
            # restores only its own provenance, never the suppressed history.
            sources = [seq for seq in sources if seq > entry["through"]]
        if sources:
            evidence[edge["source"], edge["relation"], edge["target"]] = set(sources)
    visible = connected_graph(labels, evidence)
    original = {_key(e): e for e in graph["edges"]}
    for edge in visible["edges"]:
        # Applying a legacy review must not upgrade model guesses into facts.
        metadata = original[_key(edge)]
        for key in ("basis", "confidence", "scope", "facet", "confirmed", "classified"):
            if key in metadata:
                edge[key] = metadata[key]
        entry = records.get(_key(edge), {})
        if entry.get("facet") and not edge.get("classified"):
            edge["facet"] = entry["facet"]
        if entry.get("confirmed") is True:
            edge.update(basis="explicit", confirmed=True)
    return visible


def review(path: Path, body: dict, snapshot):
    if not isinstance(body, dict) or body.get("action") not in ("remove", "confirm", "classify"):
        raise InvalidReview("invalid action")
    with _WRITE_LOCK:
        graph = snapshot()
        edge = next((e for e in graph["edges"] if all(
            e[k] == body.get(k) for k in ("source", "relation", "target")
        )), None)
        if edge is None:
            raise InvalidReview("unknown relation")
        records = _load(path)
        record = records.setdefault(_key(edge), {})
        if body["action"] == "remove":
            record.clear()
            record["through"] = max(0, *edge["sources"])
        elif body["action"] == "confirm":
            record["confirmed"] = True
        else:
            facet = body.get("facet")
            if edge["source"] != "me" or not isinstance(facet, str) or facet not in FACETS:
                raise InvalidReview("invalid facet")
            record["facet"] = facet
        _save(path, records)
