"""Offline placeholder for the optional local inbox. No account or chat access."""
from __future__ import annotations
import datetime as _dt
import mimetypes

def detect_mime_type(data: bytes, name: str = "", mime_hint: str = "") -> str:
    if data.startswith(b"\x89PNG\r\n\x1a\n"):
        return "image/png"
    if data.startswith(b"\xff\xd8\xff"):
        return "image/jpeg"
    if data.startswith((b"GIF87a", b"GIF89a")):
        return "image/gif"
    if len(data) >= 12 and data[:4] == b"RIFF" and data[8:12] == b"WEBP":
        return "image/webp"
    if data.startswith(b"BM"):
        return "image/bmp"
    if data.startswith(b"%PDF-"):
        return "application/pdf"
    if mime_hint and "/" in mime_hint:
        return mime_hint
    guessed, _ = mimetypes.guess_type(name or "")
    if guessed:
        return guessed
    return "application/octet-stream"

def message_time_seconds(timestamp: float | int | str | None, created_iso: str = "") -> float:
    """Use the same instant for inbox ordering, absolute labels and relative times."""
    try:
        value = float(timestamp or 0)
    except (TypeError, ValueError, OverflowError):
        value = 0
    # Python datetime ends at year 9999. Ignore invalid timestamps and use createdAt.
    if 0 < value < 253_402_300_800_000:
        return value / 1000 if value > 1e11 else value
    if isinstance(created_iso, str) and created_iso:
        try:
            return _dt.datetime.fromisoformat(created_iso.replace("Z", "+00:00")).timestamp()
        except (ValueError, OSError, OverflowError):
            pass
    return 0.0


class LocalInboxSource:
    def __init__(self, *, state_path=None, dsh_db_path=None):
        # Compatibility only. This build never opens a local message database.
        pass

    def get_config(self):
        return dict(enabled=False, dshConnected=False, account="", groups=[], knownGroups=[])

    def list_candidates(self, **options):
        return dict(config=self.get_config(), candidates=[], counts={}, total=0)

    def update_config(self, patch):
        if patch.get("enabled"):
            raise OSError("No local inbox adapter in this build")
        return self.get_config()

    def get_candidate(self, *args):
        return None

    get_attachment_file = get_candidate
    set_note = mark_ignored = get_candidate

    def related(self, *args, **kwargs):
        return {"available": False}

    history = task_context = related

    def sync(self, **options):
        return {"synced": False, "reason": "unavailable"}
