"""Final Agent DSH prompt settings — single canonical store.

Canonical DSH defaults come from the bundled Final Agent `index.html`
(`<script id="dsh-prompts-data">`), read from `ROOT.parent/index.html` when
bundled into the app shell, otherwise from the source prototype
`ROOT.parent/prototype/openwork-preview/index.html`. We only parse the JSON
block and never duplicate the text.

`compose_main` reproduces the frontend's `composePrompt('main')` exactly: the
main Session sections in the front's `PROMPT_FULL['main']` order (omitting
worker-only sections and skills); environment/policy are optional appended
blocks that preserve the edited text.

`PromptSettings` is the single canonical store: it reads/writes versioned
overrides from the StateStore (SQLite), merges them over the canonical
defaults, composes the main prompt, and enforces CAS revision semantics on save.
"""
from __future__ import annotations

import json
import re
import threading
from pathlib import Path

ROOT = Path(__file__).resolve().parent

# Mirrors the frontend PROMPT_FULL['main'] order: (section_id, heading).
# `None` heading means the section body is appended verbatim (no "##" line).
MAIN_ORDER = [
    ("shared", None),
    ("orchestrator", None),
    ("communication", "Communication"),
    ("scope", "Ticket scope"),
    ("delivery", "Delivery requirements"),
    ("subscriptions", "subscriptions"),
    ("replies", "replies"),
    ("dispatch", "dispatch"),
    ("admission", None),
    ("handoffMain", None),
]


class CasConflict(Exception):
    """The submitted revision does not match the current saved revision."""


def canonical_document_path() -> Path:
    """Bundled shell index.html first, else the source prototype document."""
    bundled = ROOT.parent / "index.html"
    if bundled.exists():
        return bundled
    source = ROOT.parent / "prototype" / "openwork-preview" / "index.html"
    if source.exists():
        return source
    raise FileNotFoundError(
        "No canonical Final Agent index.html (dsh-prompts-data) found under "
        f"{ROOT.parent}"
    )


def load_canonical_data() -> dict:
    """Parse the canonical DSH defaults from the bundled index.html."""
    doc = canonical_document_path().read_text(encoding="utf-8")
    match = re.search(r'id=["\']dsh-prompts-data["\'][^>]*>(.*?)</script>',
                      doc, re.S)
    if not match:
        raise ValueError("dsh-prompts-data script block not found")
    data = json.loads(match.group(1).strip())
    if not isinstance(data, dict):
        raise ValueError("dsh-prompts-data must be a JSON object")
    return data


def compose_main(values: dict, *, sections=MAIN_ORDER) -> str:
    """Compose the main Session prompt, matching the frontend composePrompt('main')."""
    parts = []
    for section_id, heading in sections:
        text = str(values.get(section_id, "") or "").strip()
        parts.append(("## " + heading + "\n" + text) if heading else text)
    env = str(values.get("environment", "") or "").strip()
    if env:
        parts.append(env)
    policy = str(values.get("policy", "") or "").strip()
    if policy:
        parts.append(policy)
    return "\n\n".join(parts)


def _validate_values(values) -> dict:
    if not isinstance(values, dict):
        raise ValueError("values must be an object")
    for key, value in values.items():
        if key == "skills":
            if not isinstance(value, dict) or not all(
                re.fullmatch(r"[a-z][a-z0-9-]*", name) and isinstance(text, str)
                for name, text in value.items()
            ):
                raise ValueError("skills must map names to prompt text")
            continue
        if not isinstance(value, str):
            raise ValueError(f"values['{key}'] must be a string")
    return values


class PromptSettings:
    """Single canonical prompt store: defaults + versioned overrides + CAS."""

    def __init__(self, store) -> None:
        self._store = store
        self._defaults = load_canonical_data()
        self._lock = threading.Lock()

    def snapshot(self):
        """Return (revision, full_values). Fresh store => revision 0 + defaults."""
        stored = self._store.load_prompts()
        if stored is not None:
            return stored[0], stored[1]
        return 0, dict(self._defaults)

    def full_values(self) -> dict:
        return self.snapshot()[1]

    def current_main(self, *, report_only=False) -> str:
        """Main prompt composed from the current saved values (frontend drafts ignored)."""
        values = dict(self.full_values())
        # A result has a bound task already. Keep DSH reply rules and every
        # edited section, without shipping admission or subscription defaults.
        sections = MAIN_ORDER
        if report_only:
            sections = [(key, title) for key, title in MAIN_ORDER
                        if key in ("shared", "replies") or values.get(key) != self._defaults.get(key)]
            for key in ("environment", "policy"):
                if values.get(key) == self._defaults.get(key):
                    values.pop(key, None)
        # Resolve only the installation fields, never interpolate arbitrary user text or secrets.
        values["environment"] = values.get("environment", "").replace(
            "{variables}", "Final Agent local host. No DSH installation variables are provided.")
        values["policy"] = values.get("policy", "").replace(
            "{version}", "FA-local").replace("{mode}", "explicit requests only")
        return compose_main(values, sections=sections)

    def get(self):
        """(revision, full_values) for GET /api/prompts."""
        return self.snapshot()

    def compose(self, values: dict) -> str:
        return compose_main(values)

    def save(self, expected_revision, values):
        """CAS save over the current revision. Raises CasConflict/ValueError."""
        values = _validate_values(values)
        if isinstance(expected_revision, bool) or not isinstance(expected_revision, int):
            raise ValueError("revision must be an integer")
        with self._lock:
            current = self._store.load_prompts()
            current_rev = current[0] if current is not None else 0
            if expected_revision != current_rev:
                raise CasConflict(current_rev)
            new_rev = current_rev + 1
            merged = dict(self._defaults)
            merged.update(values)
            self._store.save_prompts(new_rev, merged)
            return new_rev, merged
