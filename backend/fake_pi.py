#!/usr/bin/env python3
"""pi 替身：不联网，按约定返回结果，用于确定性测试。

规则（输入文本里的约定）：
  - 包含 "SLOW"   → 睡 3 秒（体验异步）
  - 包含 "FAIL"   → 退出码 1
  - 其他           → 立即回 "stand-in reply to: <输入>"
  - --session-id 存在时回显，证明续接同一会话
"""
import sys
import time

session_id = ""
args = sys.argv[1:]
if "--session-id" in args:
    session_id = args[args.index("--session-id") + 1]
text = ""
if "--" in args:
    text = " ".join(args[args.index("--") + 1:])
if not text and args and not args[0].startswith("-"):
    text = args[-1]

if "SLOW" in text:
    time.sleep(3)
if "FAIL" in text:
    print("stand-in simulated failure", file=sys.stderr)
    sys.exit(1)
print(f"stand-in[session={session_id}] reply to: {text}")
