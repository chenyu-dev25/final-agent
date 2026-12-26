#!/bin/sh
# FA Router Web 启动：从 pi 的私有配置读 key 注入环境变量（不落新副本），起浏览器前端。
set -e
# 包内不许写字节码：__pycache__ 会在签名之后出现，等于把 .app 的封条撕开
export PYTHONDONTWRITEBYTECODE=1
if [ -f "$(dirname "$0")/assistant.trial" ]; then
  trial="$HOME/Library/Application Support/Final Agent Assistant Trial"
  export FA_ASSISTANT_TRIAL=1 FA_OUT_DIR="$trial/Tasks" FA_STATE_PATH="$trial/state.sqlite3"
  export FA_MEMORY_DIR="$trial" FA_AUTOMATIONS_PATH="$trial/automations.json"
  export FA_GIT_TRIGGERS_PATH="$trial/git.json" FA_LOCAL_INBOX_STATE_PATH="$trial/local_inbox.json"
fi
# 优先选用已安装 onnxruntime/lightgbm 的 Python（.app 启动时 PATH 仅含 /usr/bin，会落到系统旧版 Python）
PY_BIN=""
for cand in \
  "/Library/Frameworks/Python.framework/Versions/Current/bin/python3" \
  "/Library/Frameworks/Python.framework/Versions/3.13/bin/python3" \
  "/opt/homebrew/bin/python3" \
  "$(command -v python3 2>/dev/null || true)"; do
  if [ -n "$cand" ] && [ -x "$cand" ] && "$cand" -c "import onnxruntime, lightgbm" >/dev/null 2>&1; then
    PY_BIN="$cand"
    break
  fi
done
if [ -z "$PY_BIN" ]; then
  PY_BIN="$(command -v python3 || echo /usr/bin/python3)"
fi
# An explicit environment wins, then FA settings. Pi supplies the legacy fallback only.
if [ -z "$FA_ROUTER_API_KEY" ] && ! (cd "$(dirname "$0")" && "$PY_BIN" -c \
    'import provider_config as p; raise SystemExit(0 if p.load_provider_config() else 1)'); then
  FA_ROUTER_API_KEY=$("$PY_BIN" - <<'EOF'
import json, os
try:
    with open(os.path.expanduser("~/.pi/agent/models.json")) as f:
        print(json.load(f)["providers"]["siliconflow"]["apiKey"])
except Exception:
    print("")
EOF
)
  export FA_ROUTER_API_KEY
fi
exec "$PY_BIN" "$(dirname "$0")/server.py" "$@"
