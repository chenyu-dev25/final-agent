"""Local portrait ledger. Public operations use the StateStore connection and lock.

Conversation sequence numbers order facts. A withdrawal retains old evidence for
audit, but only sources newer than the withdrawal can appear in a projection.
"""
from __future__ import annotations

import json
import re
import time
from collections import defaultdict

from portrait_graph import (FACETS, _LABEL, _OPT_OUT, _SECRET, _label, _node_id, connected_graph,
                            extract_traits, facet_for, is_user_event)
from portrait_review import InvalidReview


_SCHEMA = """
CREATE TABLE IF NOT EXISTS memory_dimensions (
    id TEXT PRIMARY KEY, label TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS memory_entities (
    id TEXT PRIMARY KEY, label TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS memory_relations (
    id INTEGER PRIMARY KEY,
    source TEXT NOT NULL REFERENCES memory_entities(id),
    relation TEXT NOT NULL,
    target TEXT NOT NULL REFERENCES memory_entities(id),
    facet TEXT NOT NULL REFERENCES memory_dimensions(id),
    basis TEXT NOT NULL CHECK (basis IN ('explicit','observed','tentative')),
    confidence REAL NOT NULL CHECK (confidence BETWEEN 0 AND 1),
    scope TEXT NOT NULL DEFAULT '',
    confirmed INTEGER NOT NULL DEFAULT 0,
    classified INTEGER NOT NULL DEFAULT 0,
    last_seq INTEGER NOT NULL DEFAULT 0,
    through INTEGER NOT NULL DEFAULT 0,
    UNIQUE(source, relation, target)
);
CREATE TABLE IF NOT EXISTS memory_evidence (
    relation_id INTEGER NOT NULL REFERENCES memory_relations(id),
    seq INTEGER NOT NULL REFERENCES events(seq),
    action TEXT NOT NULL CHECK (action IN ('upsert','retract')),
    origin TEXT NOT NULL,
    PRIMARY KEY (relation_id, seq, action)
);
-- Excerpts use negative source IDs. They are never events or inputs to the Router.
CREATE TABLE IF NOT EXISTS memory_excerpts (
    seq INTEGER PRIMARY KEY CHECK (seq < 0),
    title TEXT NOT NULL, origin TEXT NOT NULL, excerpt TEXT NOT NULL,
    time REAL, basis TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS memory_excerpt_links (
    relation_id INTEGER NOT NULL REFERENCES memory_relations(id),
    seq INTEGER NOT NULL REFERENCES memory_excerpts(seq),
    withdrawn INTEGER NOT NULL DEFAULT 0,
    PRIMARY KEY (relation_id, seq)
);
CREATE TABLE IF NOT EXISTS memory_history (
    id INTEGER PRIMARY KEY, relation_id INTEGER NOT NULL REFERENCES memory_relations(id),
    action TEXT NOT NULL, origin TEXT NOT NULL, payload TEXT NOT NULL, created_at REAL NOT NULL
);
CREATE INDEX IF NOT EXISTS idx_memory_history_relation ON memory_history(relation_id,id);
CREATE TABLE IF NOT EXISTS memory_ingested (seq INTEGER PRIMARY KEY REFERENCES events(seq));
CREATE TABLE IF NOT EXISTS memory_meta (key TEXT PRIMARY KEY, value TEXT NOT NULL);
"""
_STRENGTH = {"tentative": 0, "observed": 1, "explicit": 2}
_PREDICATE = re.compile(r"[一-鿿]{1,8}")
_KEY = ("source", "relation", "target")


def _sequence(seq):
    return type(seq) is int and 0 < seq < 2**63


def _phrase(text):
    return (isinstance(text, str) and _LABEL.fullmatch(text) and text.casefold() != "me"
            and not text.isdigit() and not _SECRET.search(text) and text == text.strip())


def _validate(change):
    if not isinstance(change, dict):
        raise ValueError("invalid portrait change")
    relation = change.get("relation")
    confidence = change.get("confidence")
    seqs = change.get("sources")
    scope = change.get("scope", "")
    if (change.get("source") != "me" or not isinstance(relation, str)
            or not _PREDICATE.fullmatch(relation) or relation.startswith("不") or _SECRET.search(relation)
            or not _phrase(change.get("target")) or (scope != "" and not _phrase(scope))
            or not isinstance(change.get("facet"), str) or change["facet"] not in FACETS
            or not isinstance(change.get("basis"), str) or change["basis"] not in _STRENGTH
            or type(confidence) not in (int, float) or not 0 <= confidence <= 1
            or change.get("action") not in ("upsert", "retract")
            or not isinstance(seqs, list) or not 1 <= len(seqs) <= 12 or not all(map(_sequence, seqs))):
        raise ValueError("invalid portrait change")


def _literal_changes(event):
    if _OPT_OUT.search(event["text"]):
        return ()
    traits = (event["portrait_traits"] if "portrait_traits" in event
              else extract_traits(event.get("text")))
    changes = {}
    for fact in traits if isinstance(traits, list) else ():
        if not isinstance(fact, dict):
            continue
        source = "me" if fact.get("source") == "me" else _label(fact.get("source"))
        target = _label(fact.get("target"))
        verb = fact.get("relation")
        if (not source or not target or source.casefold() == target.casefold()
                or not isinstance(verb, str) or not _PREDICATE.fullmatch(verb)
                or verb == "不" or _SECRET.search(verb)):
            continue
        relation = verb.removeprefix("不")
        key = source.casefold(), relation, target.casefold()
        changes[key] = dict(source=source, relation=relation, target=target,
                            facet=facet_for(relation, target), basis="explicit", confidence=1,
                            sources=[event["seq"]], action="retract" if verb != relation else "upsert")
    return changes.values()


class PortraitStore:
    def __init__(self, db, lock):
        self._db, self._lock = db, lock
        with lock, db:
            db.executescript(_SCHEMA)
            db.executemany("INSERT INTO memory_dimensions VALUES (?,?) "
                           "ON CONFLICT(id) DO UPDATE SET label=excluded.label "
                           "WHERE label != excluded.label", FACETS.items())
            db.execute("INSERT OR IGNORE INTO memory_entities VALUES ('me','我')")

    def get_meta(self, key, default=None):
        with self._lock:
            row = self._db.execute("SELECT value FROM memory_meta WHERE key=?", (key,)).fetchone()
            return json.loads(row[0]) if row else default

    def set_meta(self, key, value):
        data = json.dumps(value, ensure_ascii=False, allow_nan=False)
        with self._lock, self._db:
            self._db.execute("INSERT INTO memory_meta VALUES (?,?) "
                             "ON CONFLICT(key) DO UPDATE SET value=excluded.value", (key, data))

    def import_archive(self, archive, review_path=None):
        """Explicit one-time migration. Keep the original file and all chat events untouched."""
        from portrait_service import prepare_import
        with self._lock, self._db:
            db = self._db
            db.execute("BEGIN IMMEDIATE")
            if db.execute("SELECT 1 FROM memory_meta WHERE key='archive'").fetchone():
                return False
            suppressed = [dict(r) for r in db.execute(
                "SELECT source,relation,target FROM memory_relations WHERE through>0")]
            meta, graph = prepare_import(archive, review_path, suppressed)
            db.executemany("INSERT OR IGNORE INTO memory_entities(id,label) VALUES (?,?)",
                           [(n["id"], n["label"]) for n in graph["nodes"]])
            db.executemany(
                "INSERT INTO memory_excerpts(seq,title,origin,excerpt,time,basis) VALUES (?,?,?,?,?,?)",
                [(seq, s["title"], s["origin"], s["excerpt"], s["time"], s["basis"])
                 for seq, s in graph["sources"].items()])
            labels = {n["id"]: n["label"] for n in graph["nodes"]}
            for edge in graph["edges"]:
                key = tuple(edge[k] for k in _KEY)
                # Chat metadata and manual classification win on a shared triple.
                facet = edge.get("facet") or facet_for(edge["relation"], labels[edge["target"]])
                db.execute("INSERT INTO memory_relations(source,relation,target,facet,basis,confidence,"
                           "confirmed,classified) VALUES(?,?,?,?,?,0,?,?) "
                           "ON CONFLICT(source,relation,target) DO NOTHING",
                           (*key, facet, edge["basis"], int(bool(edge.get("confirmed"))),
                            int(bool(edge.get("classified")))))
                rid = db.execute("SELECT id FROM memory_relations WHERE source=? AND relation=? AND target=?",
                                 key).fetchone()[0]
                db.executemany("INSERT INTO memory_excerpt_links(relation_id,seq) VALUES(?,?)",
                               [(rid, seq) for seq in edge["sources"]])
                self._history(rid, "upsert", "archive", edge["sources"])
            db.execute("INSERT INTO memory_meta(key,value) VALUES('archive',?)", (json.dumps(meta),))
            return True

    def _events(self, seqs, *, unseen=False):
        # Read canonical evidence, not model-supplied text or copies of chat events.
        found = {}
        ordered = sorted(seqs)
        for i in range(0, len(ordered), 400):
            chunk = ordered[i:i+400]
            sql = "SELECT seq,payload FROM events WHERE seq IN (" + ",".join("?" * len(chunk)) + ")"
            if unseen:
                sql += " AND NOT EXISTS (SELECT 1 FROM memory_ingested m WHERE m.seq=events.seq)"
            for seq, payload in self._db.execute(sql, chunk):
                event = json.loads(payload)
                if (is_user_event(event) and event.get("seq") == seq
                        and isinstance(event.get("text"), str) and event["text"].strip()):
                    found[seq] = event
        return found

    def ingest(self, events):
        """Process each persisted user event once. Missing rows are retried on next ingest."""
        ids = {e["seq"] for e in events if is_user_event(e) and _sequence(e.get("seq"))}
        with self._lock, self._db:
            rows = self._events(ids, unseen=True)
            for seq in sorted(rows):
                for change in _literal_changes(rows[seq]):
                    self._write(change, "rule")
                self._db.execute("INSERT INTO memory_ingested VALUES (?)", (seq,))
            return len(rows)

    def apply(self, changes):
        """One transaction for a validated batch, including paired corrections."""
        if not isinstance(changes, list):
            raise ValueError("invalid portrait batch")
        seqs = set()
        for change in changes:
            _validate(change)
            seqs.update(change["sources"])
        with self._lock, self._db:
            rows = self._events(seqs)
            if rows.keys() != seqs:
                raise ValueError("missing user evidence")
            return sum(self._write(change, "model") for change in changes)

    def _history(self, rid, action, origin, sources):
        row = self._db.execute("SELECT * FROM memory_relations WHERE id=?", (rid,)).fetchone()
        audit = dict(row, sources=sources)
        self._db.execute("INSERT INTO memory_history(relation_id,action,origin,payload,created_at) "
                         "VALUES(?,?,?,?,?)", (rid, action, origin, json.dumps(audit), time.time()))

    def _write(self, change, origin):
        start, end = _node_id(change["source"]), _node_id(change["target"])
        key = start, change["relation"], end
        seqs = sorted(set(change["sources"]))
        action, basis = change["action"], change["basis"]
        old = self._db.execute("SELECT * FROM memory_relations WHERE source=? AND relation=? AND target=?",
                               key).fetchone()
        if old:
            seqs = [seq for seq in seqs if seq > old["through"]]
            if not seqs:
                return False
            # Weaker inferences must not refresh the date or inflate evidence
            # counts of a stronger claim. Only a literal user correction or
            # a manual removal can invalidate a confirmed relation.
            if origin == "model" and old["last_seq"] > old["through"]:
                if _STRENGTH[basis] < _STRENGTH[old["basis"]] or (old["confirmed"] and action == "retract"):
                    return False
            rid = old["id"]
        else:
            self._db.executemany("INSERT OR IGNORE INTO memory_entities VALUES (?,?)",
                                 ((start, "我" if start == "me" else change["source"]), (end, change["target"])))
            rid = self._db.execute(
                "INSERT INTO memory_relations(source,relation,target,facet,basis,confidence,scope) "
                "VALUES(?,?,?,?,?,?,?)",
                (*key, change["facet"], basis, change["confidence"], change.get("scope", ""))).lastrowid
        inserted = self._db.executemany(
            "INSERT OR IGNORE INTO memory_evidence VALUES(?,?,?,?)",
            ((rid, seq, action, origin) for seq in seqs))
        if not inserted.rowcount:
            return False
        latest = seqs[-1]
        if action == "retract":
            # Also keep a tombstone when the only prior occurrence is an import.
            self._db.execute("UPDATE memory_relations SET through=?, "
                             "confirmed=CASE WHEN last_seq<=? THEN 0 ELSE confirmed END, "
                             "classified=CASE WHEN last_seq<=? THEN 0 ELSE classified END WHERE id=?",
                             (latest, latest, latest, rid))
        else:
            active = old and old["last_seq"] > old["through"]
            if not active or (not old["confirmed"] and latest >= old["last_seq"]
                              and _STRENGTH[basis] >= _STRENGTH[old["basis"]]):
                self._db.execute(
                    "UPDATE memory_relations SET facet=CASE WHEN classified THEN facet ELSE ? END, "
                    # Confirming a local excerpt does not confirm a later model inference.
                    "confirmed=CASE WHEN last_seq=0 THEN 0 ELSE confirmed END, "
                    "basis=?,confidence=?,scope=? WHERE id=?",
                    (change["facet"], basis, change["confidence"], change.get("scope", ""), rid))
            self._db.execute("UPDATE memory_relations SET last_seq=max(last_seq,?) WHERE id=?", (latest, rid))
        self._history(rid, action, origin, seqs)
        return True

    def review(self, body):
        if (not isinstance(body, dict) or body.get("action") not in ("confirm", "classify", "remove")
                or not all(isinstance(body.get(k), str) for k in _KEY)):
            raise InvalidReview("invalid review")
        key = tuple(body[k] for k in _KEY)
        action = body["action"]
        with self._lock, self._db:
            row = self._db.execute(
                "SELECT id FROM memory_relations WHERE source=? AND relation=? AND target=? "
                "AND (last_seq>through OR (through=0 AND id IN "
                "(SELECT relation_id FROM memory_excerpt_links WHERE withdrawn=0)))", key).fetchone()
            if not row:
                raise InvalidReview("unknown relation")
            rid = row[0]
            if action == "classify":
                facet = body.get("facet")
                if key[0] != "me" or not isinstance(facet, str) or facet not in FACETS:
                    raise InvalidReview("invalid facet")
                self._db.execute("UPDATE memory_relations SET facet=?, classified=1 WHERE id=?", (facet, rid))
            elif action == "confirm":
                self._db.execute("UPDATE memory_relations SET confirmed=1,basis='explicit',confidence=1 "
                                 "WHERE id=?", (rid,))
            else:
                self._db.execute("UPDATE memory_excerpt_links SET withdrawn=1 WHERE relation_id=?", (rid,))
                self._db.execute("UPDATE memory_relations SET through=(SELECT coalesce(max(seq),0) FROM events), "
                                 "confirmed=0, classified=0 WHERE id=?", (rid,))
            self._history(rid, action, "user", [])
            return True

    def excluded_sources(self):
        """Do not recycle the evidence of withdrawn claims into further guesses."""
        with self._lock:
            return {row[0] for row in self._db.execute(
                "SELECT DISTINCT e.seq FROM memory_evidence e JOIN memory_relations r "
                "ON r.id=e.relation_id WHERE e.seq<=r.through")}

    def graph(self, *, include_archive=False):
        with self._lock:
            labels = dict(self._db.execute("SELECT id,label FROM memory_entities ORDER BY rowid"))
            relations = self._db.execute(
                "SELECT * FROM memory_relations ORDER BY last_seq DESC, CASE WHEN last_seq=0 THEN id ELSE -id END"
            ).fetchall()
            sources = defaultdict(set)
            for rid, seq in self._db.execute(
                    "SELECT e.relation_id,e.seq FROM memory_evidence e JOIN memory_relations r "
                    "ON r.id=e.relation_id WHERE e.action='upsert' AND e.seq>r.through"):
                sources[rid].add(seq)
            imported = include_archive and self._db.execute(
                "SELECT value FROM memory_meta WHERE key='archive'").fetchone()
            if imported:
                excerpts = [dict(row) for row in self._db.execute("SELECT * FROM memory_excerpts")]
                for rid, seq in self._db.execute(
                        "SELECT l.relation_id,l.seq FROM memory_excerpt_links l JOIN memory_relations r "
                        "ON r.id=l.relation_id WHERE l.withdrawn=0 AND r.through=0"):
                    sources[rid].add(seq)
        evidence, metadata, suppressed = {}, {}, []
        for row in relations:
            if row["through"]:
                suppressed.append({field: row[field] for field in _KEY})
            if row["id"] in sources:
                key = tuple(row[field] for field in _KEY)
                metadata[key] = row
                evidence[key] = sources[row["id"]]
        graph = connected_graph(labels, evidence)
        for edge in graph["edges"]:
            row = metadata[tuple(edge[k] for k in _KEY)]
            edge["basis"] = row["basis"]
            if row["source"] == "me" or row["last_seq"]:
                edge["facet"] = row["facet"]
            if row["last_seq"]:
                edge.update(confidence=row["confidence"], scope=row["scope"])
            if row["classified"]:
                edge["classified"] = True
            if row["confirmed"]:
                edge["confirmed"] = True
        graph["suppressed"] = suppressed
        if imported:
            graph["archive"] = json.loads(imported[0])
            graph["excerpts"] = excerpts
        return graph
