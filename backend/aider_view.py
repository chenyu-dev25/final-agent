"""Show the original Aider transcript and load it in Aider without appending to the worker file."""
import os
from pathlib import Path
import subprocess
import sys
import tempfile


def show(binary, source, model):
    with tempfile.TemporaryDirectory(prefix="fa-aider-view-") as tmp:
        history = Path(tmp) / "chat.md"
        with open(source, "rb", opener=lambda path, flags: os.open(path, flags | os.O_NOFOLLOW)) as src:
            history.write_bytes(src.read())
        # Restore populates Aider's context but doesn't repaint previous turns.
        # Skip its startup blockquotes and never interpret terminal control codes.
        with history.open(encoding="utf-8", errors="replace") as f:
            for line in f:
                if not line.startswith("> "):
                    print("".join(c for c in line if c.isprintable() or c in "\n\t"), end="")
        print("\n正在查看 Aider 历史。如需继续此任务，请回到 FA。", flush=True)
        config = Path(tmp) / "viewer.yml"
        config.write_text("{}\n")
        args = [binary, "--no-git", "--no-check-update", "--no-show-release-notes",
                "--no-show-model-warnings", "--config", str(config), "--env-file", os.devnull,
                "--restore-chat-history", "--chat-history-file", str(history),
                "--input-history-file", str(Path(tmp) / "input")]
        args.extend(["--model", "openai/" + (model or "history")])
        env = {k: os.environ[k] for k in ("PATH", "LANG", "TERM", "TMPDIR") if k in os.environ}
        env.update(HOME=tmp, AIDER_ANALYTICS="false", LITELLM_LOCAL_MODEL_COST_MAP="True",
                   OPENAI_API_BASE="http://127.0.0.1:0/v1", OPENAI_API_KEY="history-only")
        return subprocess.call(args, env=env)


if __name__ == "__main__":
    sys.exit(show(*sys.argv[1:]))
