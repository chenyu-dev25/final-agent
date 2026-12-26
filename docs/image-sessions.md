# 从消息打开原生会话

FA 把一条消息的文字和图片一起交给选定的 Agent。在 FA 创建的任务目录内，普通附件临时提供给执行器，调用结束后清理。Claude Code 通过原生 `@"相对路径"` 引用这些文件，文件名中的双引号和 `@` 在临时副本中替换为下划线。用户选定的项目和外部会话使用原上传路径，访问权限由执行器决定。图片只从输入框上传记录取，不从消息正文猜测本地文件名。FA 不做 OCR。客户端可能自行调整图片格式，例如 DSH 对带元数据的 PNG 可能改用 WebP。

## 选择什么接口

沿用 [CC Connect 的会话绑定方式](https://github.com/chenhg5/cc-connect/blob/4122a5075274cf2d81b9e5530f9cdaa2b3d87bce/core/session.go#L530)，把原生会话标识与执行器一起保存。FA 还保留任务工作目录、最初的执行配置目录和交接前的绑定。不同 Agent 的会话不能互相替代。

| 执行器 | 无头发送图片 | 续聊凭据 | 在 FA 里打开 |
| --- | --- | --- | --- |
| [Pi](https://github.com/chenhg5/cc-connect/blob/4122a5075274cf2d81b9e5530f9cdaa2b3d87bce/agent/pi/session.go#L521) | 每张图用一个独立的 `@路径` 参数 | 校验会话文件中的 ID 和工作目录 | Pi 终端打开该文件 |
| [Claude Code](https://github.com/chenhg5/cc-connect/blob/4122a5075274cf2d81b9e5530f9cdaa2b3d87bce/agent/claudecode/session.go#L1583) | `stream-json` 标准输入里的图文块 | 初始化或结果事件的 `session_id` | 同一配置目录中 `claude --resume` |
| [Codex](https://github.com/chenhg5/cc-connect/blob/4122a5075274cf2d81b9e5530f9cdaa2b3d87bce/agent/codex/session.go#L449) | `codex exec --json`，每张图用 `-i` | `thread.started` 返回的 `thread_id` | 默认目录可尝试桌面深链，独立目录用 `codex resume` |
| DSH | `dsh --profile acp` 的图片块 | `sessionId`，纯文本轮用 `headless --json` | DSH Web 打开原目录中的指定会话 |
| [Gemini CLI](https://github.com/chenhg5/cc-connect/blob/4122a5075274cf2d81b9e5530f9cdaa2b3d87bce/agent/gemini/session.go#L69) | `gemini --acp` 的图片块 | ACP 的 `sessionId` 或文本轮的 `session_id` | 同一目录中 `gemini --resume` |
| [OpenCode](https://github.com/chenhg5/cc-connect/blob/4122a5075274cf2d81b9e5530f9cdaa2b3d87bce/agent/opencode/session.go#L729) | `run --format json`，每张图用 `--file` | 事件或消息片段的 `sessionID` | `opencode --session` |
| Antigravity | `agy acp --stdio`，文字和图片一起提交 | ACP 的完整会话 UUID 和原工作目录 | 在终端用 `agy --resume` 打开对应会话 |

Antigravity 全程使用本机 CLI 的账号和模型，FA 按会话返回的 `currentModelId` 展示模型。没有模型信息时保持空白。

Antigravity 的文字和图片任务，以及 DSH、Gemini 的图片任务，可能通过 ACP 申请工具权限。FA 桌面端会在对应任务里显示命令和工作目录，或单个文件的操作与路径。核对后点击「允许一次」，原会话会继续执行并把结果传回 FA。选择「拒绝」或两分钟未处理，会取消这一步。已经完成的步骤不会回滚。请求没有单次许可选项、操作内容无法核对或可能包含敏感信息时，FA 会取消请求。

使用硅基流动自动档时，FA 会在执行前检查已知的图片输入限制。如果当前模型只支持文本，优先采用同一 Agent、同一供应商已验证的更高档识图模型。固定档位无法识图时会说明原因。不会因识图失败重复执行任务。

OpenCode 依靠文件后缀识别图片。缓存图片没有正确后缀时，FA 用带正确后缀的临时副本发送，原图字节不变，客户端退出后清理副本。

CC Connect 的 Gemini 和通用 ACP 适配器可把图片路径写进提示。FA 在 DSH 和 Gemini 的图片轮用 [ACP 会话协商](https://github.com/chenhg5/cc-connect/blob/4122a5075274cf2d81b9e5530f9cdaa2b3d87bce/agent/acp/session.go#L265)，确认客户端支持图片后直接提交图片块。续聊时按客户端声明选择 `session/resume` 或 `session/load`，恢复失败就报告错误。只接收本轮的回答，忽略加载历史时的回放。

## 为什么桌面应用里可能找不到

会话 ID 要和存储目录一起用。比如 Codex 使用 FA 管理的独立 `CODEX_HOME` 时，即使切换成 [CC Connect 支持的 app-server](https://github.com/chenhg5/cc-connect/blob/4122a5075274cf2d81b9e5530f9cdaa2b3d87bce/agent/codex/codex.go#L679)，读取线程也要指向原目录。FA 保留各自的配置，不把会话复制进个人目录。打开历史不会重新派发任务。需要继续执行时，回到 FA 的原任务发送消息。

## 回归检查

在已装好六个支持自定义接口的客户端和 `zstd` 的 macOS 上运行以下命令。也可在末尾指定单个客户端，例如 `dsh`。

```sh
python3 -B scripts/check_image_sessions.py --mode all --native
```

每组使用临时目录和本机回环服务，禁用客户端外网访问。检查图文交替、两轮发图和两轮纯文本，核对每轮图片的数量、顺序和字节、第二轮的上下文，再重新打开 FA 状态库核对原生会话与打开参数。脚本不启动图形界面。回环服务固定返回 OK，模型识图能力需要另外用只存在于图片里的信息验证。

Antigravity 使用单独的 ACP 测试。运行 `python3 -B -m unittest discover -s backend -p 'test_antigravity.py'` 可在临时目录检查图文、会话标识和模型回报，无需登录。验证真实账号时，在主窗口发一张只包含随机编号的图片，记录首轮结果，再在原任务追问编号。检查每轮模型、会话和回答，最后从结果栏打开原生会话核对。
