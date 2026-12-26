#!/bin/sh
# FA Router 启动脚本：从 pi 的私有模型配置读取 SiliconFlow key 注入环境变量。
# key 只存在于 ~/.pi/agent/models.json（权限 600），本脚本不落任何新副本。
set -e
KEY=$(python3 - <<'EOF'
import json
try:
    cfg = json.load(open(os.path.expanduser("~/.pi/agent/models.json"))) if False else json.load(open(__import__("os").path.expanduser("~/.pi/agent/models.json")))
    print(cfg["providers"]["siliconflow"]["apiKey"])
except Exception:
    print("")
EOF
)
if [ -z "$KEY" ]; then
  echo "未找到 SiliconFlow key（~/.pi/agent/models.json），Router 将以纯任务分发器降级运行"
  unset FA_ROUTER_API_KEY
else
  export FA_ROUTER_API_KEY="$KEY"
fi
exec python3 "$(dirname "$0")/main.py" "$@"
