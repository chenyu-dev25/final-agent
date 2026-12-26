"""Commit local settings without exposing partial files or secrets."""
import json
import os
from pathlib import Path
import tempfile


def write_settings(path: Path, data) -> None:
    path.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
    # mkstemp requests 0600 from creation; never write a key to a public file.
    fd, name = tempfile.mkstemp(dir=path.parent, prefix="." + path.name + ".")
    tmp = Path(name)
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as out:
            json.dump(data, out, ensure_ascii=False, indent=2)
            out.flush()
            os.fsync(out.fileno())
        tmp.replace(path)
    finally:
        tmp.unlink(missing_ok=True)
