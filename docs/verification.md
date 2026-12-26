# 能力验证

## 试算能说明什么

同一条输入同时启动任务判断、会话检索和模型路由。试算以约 4.8 秒为等待上限，超时会保留已完成的结果并提示确认，不会把模型超时算成成功判断。等待上限无法保证每次获得完整结果。

一次本机实测中，12 条合成输入的任务分类都符合预期，端到端耗时中位数约 0.95 秒，最慢 2.47 秒。开发过程中也出现过模型超时。这个小样本用于验证功能，无法估计真实工作的原会话首选准确率。

## 分项检查

| 检查 | 实际运行 | 验证范围 |
| --- | --- | --- |
| 硅基流动 | 13 项通过 | 四档文本模型、三种视觉模型、工具调用、流式汇报、简报、问候、新任务和追问。工具调用只记录意图 |
| 原生客户端 | 24 组双轮测试通过 | Pi、Claude Code、Codex、DSH、Gemini CLI、OpenCode 分别覆盖纯文字和带图的四种组合。用本机模拟端点检查图片、上下文与原生续接 |
| Memex | 四种来源的合成会话 | 在临时目录首次构建并搜索，验证助手回复也能命中、重复候选合并及无索引回退 |

这几组检查分别验证模型能力和客户端协议。未向真实群聊发消息，未用各客户端的真实账号逐一执行生产任务。

## 复验

以下命令在仓库根目录执行。界面测试还需要 Playwright 和 Chromium。部分原生测试需要额外的可执行文件，默认跳过。

```sh
python3 -B -m unittest discover -s backend
python3 -B -m unittest discover -s tests
FA_TEST_MEMEX_BIN=/path/to/memex python3 -B -m unittest discover -s backend -p test_preview_search.py
python3 scripts/check_image_sessions.py --mode all --jobs 2 --native
```

以下两项需要已启用的硅基流动配置或环境变量 `SILICONFLOW_API_KEY`，会产生模型用量。只发送脚本中的固定合成问题和测试色块。第二项还会只读检索本机会话，输出耗时、数量和决策，不打印本机会话正文或 ID。

```sh
python3 scripts/check_siliconflow.py --live
python3 scripts/check_routing.py --live --local-search
```

[Inter 字体许可](../licenses/Inter-OFL.txt)和 [highlight.js 许可](../licenses/highlight-js.txt)随源码提供。OpenSquilla 相关实现保留其 [Apache 2.0 许可](../backend/squilla_local/LICENSE)。Memex 由使用者另行提供。
