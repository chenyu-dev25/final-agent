# Final Agent

你的 AI 工作流里，最后一块拼图。

Final Agent（FA）是一个 macOS 桌面工作台。你可以在一个窗口里收取工作消息、把需求交给不同的 Agent，跟踪进度，再回到原会话查看结果或补充文件。

## 先试一次

在「设置 → 模型档位」配置 OpenAI 兼容服务。使用硅基流动时，服务地址填写 `https://api.siliconflow.cn/v1`，主 Router 可选 `deepseek-ai/DeepSeek-V4.1-Flash`。在「设置 → 路由试算」输入一句虚构的需求。

> 首页推荐位在切换城市后仍显示上一座城市的内容，帮我查下缓存刷新逻辑。

试算会同时做三件事。

| 分支 | 看什么 |
| --- | --- |
| 判断任务 | 配置的大模型判断是否需要处理、是否缺少信息、有没有明确的续聊或新开要求 |
| 查找会话 | 本机检索返回最多五段候选，可展开查看 Agent、命中片段、时间和会话 ID |
| 模型路由 | 优先沿用固定档位，自动模式下用本机 OpenSquilla 估算。缺少模型资产时显示规则估算 |

试算只给建议，不派发任务。模型只收到本次输入和判断说明。FA 在本机用输入里的主题与候选片段做核对。明确要求续聊、只有一段符合时，才建议继续那段。出现歧义时请你确认。正式工作台的派发仍沿用现有流程。

## 在 macOS 上运行

使用 Xcode Command Line Tools 和 Python 3.13 验证。先构建一个不下载 Pi 的桌面版本。

```sh
git clone https://github.com/chenyu-dev25/final-agent.git
cd final-agent
FA_SKIP_BUNDLED_PI=1 /bin/sh prototype/openwork-preview/build.sh
open "prototype/openwork-preview/dist/Final Agent Preview.app"
```

在设置里检查本机可用的执行器。要实际执行任务，请配置相应的 Agent 和模型访问权限。需要内置 Pi 时，去掉构建命令里的 `FA_SKIP_BUNDLED_PI=1`，构建脚本会下载并校验指定版本。可选的飞书、钉钉机器人依赖列在 [requirements-bots.txt](backend/requirements-bots.txt)。公开版保留通用消息源，未接入公司内部的消息读取和代理服务。

## 查看任务进度

点击发送后，对话里会立即显示发送状态和计时。FA 确认收到后，会显示调度或接续状态。执行时，当前阶段会高亮。完成后，在回复和任务详情中都能看到本轮耗时。

| 阶段 | 计时范围 |
| --- | --- |
| FA 调度 | 从收到本轮最后一条消息，到开始准备执行。包含路由、等待确认和排队 |
| 进程启动 | 从开始准备执行，到创建执行器进程 |
| Agent 处理 | 从进程创建，到执行器返回结果 |
| 结果回传 | 从执行器返回，到 FA 发出交付 |

合计包含调度和执行，不含前端轮询与渲染时间。旧记录缺少可靠的接收时间时，只显示执行合计。执行器未报告的阶段不显示。

## 会话与模型

- 未建索引时会尝试直接搜索本机会话文件。安装了适配的 [Memex](https://github.com/nicosuave/memex/tree/v0.42.0) 后，可手动首次建立索引。当前匹配 macOS arm64 版 0.42.0，构建程序会校验二进制文件。
- 索引读取受支持的 Codex、Claude Code、Pi 和 DSH 本地未压缩会话。原句和提取的关键词并行查询，按 Agent 与会话 ID 去重。当前不会自动更新已有索引。
- 如已准备好兼容的 [OpenSquilla](https://github.com/TokenRhythm/opensquilla) 资产，可使用 `FA_SQUILLA_MODEL_ROOT` 指定目录，默认路径为 `~/.fa/models/squilla-router/assets`。仓库不含模型权重，运行需要相应的 ONNX Runtime、LightGBM、NumPy、scikit-learn、joblib 和 tokenizers 环境。

```sh
python3 backend/preview_index.py --build --memex /path/to/memex
```

索引目录位于 `~/Library/Application Support/Final Agent/memex`。其中的本地映射含过滤后的对话片段，压缩存储，未加密。请将其视为私人数据。不要将索引、密钥、运行日志、任务文件或聊天记录提交到仓库。

## 测试和使用边界

[验证报告](docs/verification.md) · [图片、附件与会话续接](docs/image-sessions.md) · [第三方来源与许可](THIRD_PARTY.md) · [补充许可](licenses/)

路由试算会将你键入的内容发送到配置的模型服务。正式对话、执行任务、使用消息源时，实际发送的内容取决于选择的服务和执行器。请先用测试项目验证权限。运行本机服务时保持回环地址，勿将端口暴露给其他网络。
