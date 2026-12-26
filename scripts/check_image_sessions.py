"""Run two real CLI turns per client against an isolated loopback API on macOS.

    python3 scripts/check_image_sessions.py --mode text-image
    python3 scripts/check_image_sessions.py --mode image-text dsh gemini
    python3 scripts/check_image_sessions.py --mode all --jobs 3 --native

The endpoint always replies OK. Verify image bytes in the actual requests, not
visual comprehension. Each pair gets a fresh home, test provider and workspace.
--native checks persisted turns and FA's resume target after a store reload.
It reads installed CLI log formats (DSH requires zstd) without opening a viewer.
"""
import argparse
import base64
import json
import os
import shutil
import struct
import subprocess
import sys
import tempfile
import uuid
import zlib
from concurrent.futures import ThreadPoolExecutor
from contextlib import closing
from pathlib import Path
from unittest.mock import patch

ROOT = Path(__file__).resolve().parents[1]
CLIENTS = ("pi", "claude", "codex", "dsh", "gemini", "opencode")
MODES = ("image-image", "text-image", "image-text", "text-text")
MODEL = "deepseek-ai/DeepSeek-V4.1-Flash"
SANDBOX = "/usr/bin/sandbox-exec"
# No network access outside loopback, including for subprocesses of the clients.
PROFILE = """(version 1) (allow default)
(deny network-outbound (remote ip "*:*"))
(allow network-outbound (remote ip "localhost:*"))"""


def sample_png(rgb):
    """Generate a 64x64 RGB fixture with no EXIF or other ancillary chunks."""
    def chunk(kind, data):
        return struct.pack(">I", len(data)) + kind + data + struct.pack(">I", zlib.crc32(kind + data))

    header = struct.pack(">IIBBBBB", 64, 64, 8, 2, 0, 0, 0)
    scanlines = (b"\0" + bytes(rgb) * 64) * 64
    return (b"\x89PNG\r\n\x1a\n" + chunk(b"IHDR", header)
            + chunk(b"IDAT", zlib.compress(scanlines)) + chunk(b"IEND", b""))


def png_data(part):
    """Extract image content from Messages, Responses, Chat or GenerateContent."""
    if not isinstance(part, dict):
        return None
    if part.get("type") == "image":
        return part["source"].get("data", "")
    if part.get("type") in ("input_image", "image_url"):
        url = part["image_url"]
        if isinstance(url, dict):
            url = url["url"]
        return url.partition(",")[2] if url.startswith("data:image/") else ""
    if "inlineData" in part:
        return part["inlineData"]["data"]
    return None


def inspect_turn(calls, marker, previous, expected):
    # Some CLIs also generate a title or a session summary. Prefer the worker's
    # tool-enabled request and require the marker in its newest user message.
    matches = []
    for _, _, body in calls:
        turns = body.get("messages") or body.get("input") or body.get("contents") or []
        users = [m for m in turns if isinstance(m, dict) and m.get("role") == "user"]
        if users and marker in json.dumps(users[-1]):
            matches.append((bool(body.get("tools")), users))
    if not matches:
        return dict(correct_turn=False, error="No user request with the current marker")
    _, users = max(matches, key=lambda item: item[0])
    parts = users[-1].get("content") or users[-1].get("parts") or []
    images = [v for p in parts if (v := png_data(p)) is not None]
    history = previous in json.dumps(users[:-1]) if previous else None
    return dict(correct_turn=images == expected, history=history,
                png_blocks=len(images), png_received=sum(k in images for k in expected))


def native_turns(rt, root, cwd, sid, target):
    """Read only the session addressed by the intercepted viewer in the test home."""
    import agent_sessions

    if rt == "opencode":
        storage = Path.home() / ".local/share/opencode/storage"
        session, = (storage / "session").glob(f"*/{sid}.json")
        meta = json.loads(session.read_text())
        if meta["id"] != sid or Path(meta["directory"]).resolve() != cwd.resolve():
            raise ValueError("Wrong OpenCode session or workspace")
        for path in sorted((storage / "message" / sid).glob("msg_*.json")):
            msg = json.loads(path.read_text())
            if msg["sessionID"] != sid:
                raise ValueError("Wrong OpenCode message owner")
            parts = [json.loads(p.read_text()) for p in sorted((storage / "part" / msg["id"]).glob("*.json"))]
            yield msg["role"], agent_sessions._extract_text_content(parts)
        return
    if rt == "gemini":
        path, = root.glob(f".gemini/tmp/*/chats/session-*-{sid[:8]}.jsonl")
        header, *entries = map(json.loads, path.read_text().splitlines())
        if header["sessionId"] != sid:
            raise ValueError("Wrong Gemini session")
        for msg in entries:
            if msg.get("type") in ("user", "gemini"):
                role = "assistant" if msg["type"] == "gemini" else "user"
                yield role, agent_sessions._extract_text_content(msg["content"])
        return
    if rt == "dsh":
        path, = root.glob(f"sessions/*/{sid}/session.*jsonl*")
        data = subprocess.check_output(["zstd", "-dc", str(path)]) if path.suffix == ".zstd" else path.read_bytes()
        header, *entries = map(json.loads, data.splitlines())
        if header["id"] != sid or Path(header["cwd"]).resolve() != cwd.resolve():
            raise ValueError("Wrong DSH session or workspace")
        for msg in entries:
            if msg["type"] == "user/message":
                yield "user", agent_sessions._extract_text_content(msg["data"]["content"])
            if msg["type"] == "assistant/message":
                yield "assistant", agent_sessions._extract_text_content(msg["data"]["message"]["content"])
        return

    if rt == "codex":
        # event_msg mirrors response_item. Count only the actual messages.
        path, = root.glob(f"sessions/*/*/*/rollout-*-{sid}.jsonl")
        header, *entries = map(json.loads, path.read_text().splitlines())
        meta = header["payload"]
        if meta["id"] != sid or Path(meta["cwd"]).resolve() != cwd.resolve():
            raise ValueError("Wrong Codex session or workspace")
        for entry in entries:
            msg = entry["payload"]
            if entry["type"] == "response_item" and msg["type"] == "message":
                yield msg["role"], agent_sessions._extract_text_content(msg["content"])
        return

    if rt == "pi":
        path = Path(target)
    else:
        path, = root.glob(f"projects/*/{sid}.jsonl")
    log = agent_sessions._parse_session_file("claude_code" if rt == "claude" else rt, path)
    if log["declared_id"] != sid or Path(log["cwd"]).resolve() != cwd.resolve():
        raise ValueError("Wrong native session or workspace")
    for turn in log["turns"]:
        yield turn.role, turn.text


def readback(db, task, rt, sid, cwd, markers):
    import adapters
    import agent_sessions
    import native_session
    from engine import Engine
    from state_store import StateStore

    ref = dict(task_id=task.id, session_id=task.session_id)
    with closing(StateStore(db)) as store:
        engine = Engine(store=store)
        source, root = native_session._resolve(engine, store, ref)
        if (source["runtime"] != rt or source["native_id"] != sid or Path(source["workspace"]) != cwd
                or (root and not root.resolve().is_relative_to(Path.home().resolve()))):
            raise ValueError("FA restored the wrong native session")
        with (patch.object(native_session, "_terminal") as terminal,
              patch.object(native_session, "_dsh_web", return_value="http://127.0.0.1:0") as web,
              patch.object(subprocess, "run", side_effect=AssertionError("Unexpected viewer launch"))):
            result = native_session.open_native(engine, store, ref)
    binary = adapters.resolve_runtime_bin(rt)
    target = agent_sessions.pi_task_file(cwd, sid) if rt == "pi" else sid
    if rt == "dsh":
        web.assert_called_once_with(binary, root, sid)
        terminal.assert_not_called()
        if result["session"] != sid:
            raise ValueError("Wrong DSH viewer target")
    else:
        web.assert_not_called()
        terminal.assert_called_once()
        argv, folder, env = terminal.call_args.args
        flags = {"pi": "--session", "claude": "--resume", "codex": "resume",
                 "opencode": "--session", "gemini": "--resume"}
        if folder != cwd or argv[:2] != [binary, flags[rt]] or target not in argv[2:]:
            raise ValueError("Wrong CLI resume arguments")
        if rt in ("claude", "codex", "gemini"):
            key = {"claude": "CLAUDE_CONFIG_DIR", "codex": "CODEX_HOME", "gemini": "HOME"}[rt]
            if Path(env[key]) != root or MODEL not in argv:
                raise ValueError("Wrong CLI resume home or model")
        if rt == "opencode":
            providers = json.loads(env["OPENCODE_CONFIG_CONTENT"])["provider"]
            if MODEL not in providers[source["profile"]]["models"]:
                raise ValueError("Wrong OpenCode profile")
    events = []
    for role, text in native_turns(rt, root, cwd, sid, target):
        if role == "user":
            events.extend(i + 1 for i, marker in enumerate(markers) if marker in text)
        elif role == "assistant" and text.strip() == "OK":
            events.append("OK")
    return dict(resume_target=True, events=events, ok=events == [1, "OK", 2, "OK"])


def check(fixture, rt, mode, row, native):
    import adapters
    import agent_sessions
    import runtime_policy as policy
    import runtime_protocols as protocols

    api = fixture.fixture()
    url = f"http://127.0.0.1:{api.server_port}/v1"
    if fixture.v["url"] != url:
        raise ValueError("Expected a loopback fixture")
    # Exercise the SiliconFlow wire format, while keeping the endpoint local.
    fixture.enterContext(patch.object(protocols, "siliconflow", lambda p: p["url"] == url))
    draft = dict(fixture.v, agents=[rt], models=[MODEL])
    receipt = policy.probe(dict(probe="check", draft=draft, agent=rt, model=MODEL, revision=0))
    if receipt["status"] != "ok":
        raise ValueError("Local probe failed: " + receipt["status"])
    policy.save(dict(fixture.body, allowed=[rt], add=draft, receipts=[receipt]), [rt])
    binding = policy.binding(rt, MODEL)
    if not binding.get("id"):
        raise ValueError("Missing verified provider binding")

    cwd = fixture.home / "workspace"
    cwd.mkdir()
    # Match a local attachment cache outside the task directory. Include spaces
    # and non-ASCII filenames. Keep the expected bytes separate from the copies.
    files = fixture.home / "isolated attachments"
    files.mkdir()
    samples = []
    for i, rgb in enumerate(((255, 0, 0), (0, 255, 0), (0, 0, 255))):
        data = sample_png(rgb)
        path = files / (f"样例 附图 {i}" + (".png" if i == 0 else ""))
        path.write_bytes(data)
        samples.append((str(path), base64.b64encode(data).decode("ascii")))

    ids = []
    markers = []
    bind = ids.append
    sid = str(uuid.uuid4())
    if native:
        from engine import Engine
        from state_store import StateStore

        db = fixture.home / "test.sqlite3"
        store = fixture.enterContext(closing(StateStore(db)))
        task = Engine(store=store).create("Test", model=MODEL, runtime=rt, workspace=str(cwd),
                                          dispatch=dict(binding=binding))
        sid = task.session_id

        def bind(native_id):
            store.bind_runtime_session(sid, rt, native_id)
            ids.append(native_id)

    adapter = adapters.PiAdapter(timeout=45)
    fixture.addCleanup(adapter.shutdown)
    previous = None
    for i, kind in enumerate(mode.split("-")):
        marker = "FA_TURN_" + uuid.uuid4().hex
        markers.append(marker)
        selected = (samples[:2] if i == 0 else samples[2:]) if kind == "image" else []
        kwargs = {}
        if i:
            if rt == "pi":
                kwargs["pi_session_file"] = agent_sessions.pi_task_file(str(cwd), sid)
            else:
                kwargs["native_session"] = ids[0]
        api.calls.clear()
        result = adapter.run(marker + " Reply only OK.", sid, cwd=str(cwd), task_id="task-0001",
                             runtime=rt, model=MODEL, expected_binding=binding, on_session=bind,
                             session_model=MODEL if i else "", images=[p for p, _ in selected], **kwargs)
        calls = list(api.calls)
        turn = inspect_turn(calls, marker, previous, [data for _, data in selected])
        session = len(ids) == 1
        if rt == "pi" and result.ok:
            session = bool(agent_sessions.pi_task_file(str(cwd), sid))
        verified = bool(calls) and result.actual_model == MODEL and all(
            auth == "Bearer " + draft["key"] and body.get("model") == MODEL for _, auth, body in calls)
        turn.update(round=i + 1, cli_ok=result.ok, session=session, verified_model=verified,
                    requests=len(calls), png_expected=len(selected))
        turn["ok"] = bool(result.ok and "OK" in result.output and session and verified
                          and turn["correct_turn"] and (not i or turn.get("history")))
        if not result.ok:
            turn["error"] = result.output[:180]
        row["rounds"].append(turn)
        if not result.ok or not session:
            return
        previous = marker
    if native:
        store.close()
        row["native"] = readback(db, task, rt, sid if rt == "pi" else ids[0], cwd, markers)
    row["ok"] = all(t["ok"] for t in row["rounds"]) and (not native or row["native"]["ok"])


def child(rt, mode, native):
    sys.path.insert(0, str(ROOT / "backend"))
    from test_runtime_probe import ProbeTests

    row = dict(agent=rt, mode=mode, ok=False, rounds=[])
    fixture = ProbeTests()
    fixture.setUp()
    try:
        check(fixture, rt, mode, row, native == "1")
    except Exception as exc:
        row["error"] = type(exc).__name__ + " " + str(exc)[:180]
    finally:
        fixture.doCleanups()
    print(json.dumps(row, ensure_ascii=False))


def run(pair):
    rt, mode, native = pair
    with tempfile.TemporaryDirectory(prefix="fa-image-check-") as folder:
        path = os.pathsep.join([str(Path.home() / p) for p in (".local/bin", ".opencode/bin")] + [os.environ["PATH"]])
        env = dict(HOME=folder, TMPDIR=folder + "/", PATH=path, LANG="en_US.UTF-8", PYTHONDONTWRITEBYTECODE="1",
                   OPENCODE_DISABLE_DEFAULT_PLUGINS="1", OPENCODE_DISABLE_MODELS_FETCH="1",
                   OPENCODE_DISABLE_AUTOUPDATE="1", OPENCODE_DISABLE_PROJECT_CONFIG="1",
                   BUN_CONFIG_NO_INSTALL="1", PI_SKIP_VERSION_CHECK="1", PI_OFFLINE="1",
                   GEMINI_CLI_TRUST_WORKSPACE="true", NO_PROXY="localhost,127.0.0.1")
        cmd = [SANDBOX, "-p", PROFILE, sys.executable, "-B", "-c",
               "import sys; sys.path.insert(0,sys.argv[1]); from check_image_sessions import child; child(*sys.argv[2:])",
               str(ROOT / "scripts"), rt, mode, str(int(native))]
        p = subprocess.run(cmd, cwd=folder, env=env, capture_output=True, text=True)
        if p.returncode or not p.stdout.strip():
            return dict(agent=rt, mode=mode, ok=False, error="Check process failed", exit=p.returncode)
        return json.loads(p.stdout.strip().splitlines()[-1].replace(folder, "<temp>"))


def main():
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("agents", nargs="*", help="Defaults to " + ", ".join(CLIENTS))
    parser.add_argument("--native", action="store_true", help="Verify persisted native history and resume target")
    parser.add_argument("--jobs", type=int, default=3)
    parser.add_argument("--mode", choices=(*MODES, "all"), default="image-image")
    args = parser.parse_args()
    if not shutil.which(SANDBOX):
        parser.error("macOS sandbox-exec is required to block external network access")
    if args.jobs < 1 or not set(args.agents).issubset(CLIENTS):
        parser.error("Expected positive --jobs and supported clients")
    modes = MODES if args.mode == "all" else [args.mode]
    pairs = [(rt, mode, args.native) for mode in modes for rt in (args.agents or CLIENTS)]
    with ThreadPoolExecutor(max_workers=args.jobs) as pool:
        failed = 0
        for row in pool.map(run, pairs):
            print(json.dumps(row, ensure_ascii=False), flush=True)
            failed += not row["ok"]
    print(f"{len(pairs) - failed}/{len(pairs)} session pairs passed", file=sys.stderr)
    return int(failed != 0)


if __name__ == "__main__":
    sys.exit(main())
