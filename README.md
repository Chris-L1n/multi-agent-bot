# Multi-Agent Bot：Claude Code / Codex 多智能体团队插件

> **给 AI 助手**：安装、使用、排错、卸载的完整步骤在 [AGENTS.md](AGENTS.md)。把这个文件夹（或 GitHub 仓库地址）交给你的 Claude Code 或 Codex，说「帮我安装这个插件」，它读完 AGENTS.md 就知道怎么做。

在 Claude Code 或 Codex 里正常对话。启用插件后，你正在对话的模型就是**主持**，另外两个角色在后台工作：

- **执行**：在项目里改文件、跑命令、联网、使用你自己的 MCP 工具，可以是 Claude 或 Codex 的任意模型。
- **评审**在项目副本里逐项核对评分表和原始证据，独立复验高风险行为。网页交互可以用系统上的 Edge 或 Chrome 实测。

流程：主持看项目、出计划 → **你批准** → 执行动手 → 评审按评分表验证 → 主持裁决（成立的意见让执行再改，最多 3 轮）→ 主持汇报 → 你接受或撤销。每个任务结束后生成一份三方按时间排序的完整记录。

## 需要什么

- Windows 10/11 64 位（目前只支持 Windows）。
- 已安装并登录 Codex 和/或 Claude Code（团队里用到哪家就需要哪家）。插件只调用你自己登录好的官方客户端，不读取、不保存任何账号凭证。
- 系统自带的 Microsoft Edge（或 Chrome），评审测网页用；没有也能用，只是网页只能读代码判断。
- 不需要 Python：`plugins/multi-agent-bot/bin/multi-agent-bot.exe` 已打包好。

## 安装

直接从 GitHub 安装（仓库：[Chris-L1n/multi-agent-bot](https://github.com/Chris-L1n/multi-agent-bot)）。如果已经下载到本地，把 `Chris-L1n/multi-agent-bot` 换成这个文件夹的完整路径即可。

Codex：

```powershell
codex plugin marketplace add Chris-L1n/multi-agent-bot
```
```powershell
codex plugin add multi-agent-bot@multi-agent-bot
```

Claude Code：

```powershell
claude plugin marketplace add Chris-L1n/multi-agent-bot
```
```powershell
claude plugin install multi-agent-bot@multi-agent-bot
```

装好后**新开一个会话**。

## 使用

- 直接说「用团队完成：……」。Codex 里也可以输入 `$` 选团队技能；Claude Code 里用 `/multi-agent-bot:team`。
- 换模型：「执行换成 Claude Opus 5.5」「评审用 gpt-6.2-astra，思考强度 high」；说「只在这个项目」就只改当前项目。
- 给评分表：在对话里贴出来，或者告诉主持项目里哪个文件是评分表。
- 看历史：「看看这个项目的历史对话」「评审原话是什么」。
- Codex 里，开始任务、再改一轮、撤销、改配置这几类工具第一次会请你批准，选「总是允许」后不再询问。

团队配置文件：全局 `%USERPROFILE%\.agent-team\team.json`，单个项目 `<项目>\.workbench\team.json`。格式和可选值见 [AGENTS.md](AGENTS.md) 第 6 节。

## 卸载

```powershell
codex plugin remove multi-agent-bot@multi-agent-bot
```
```powershell
codex plugin marketplace remove multi-agent-bot
```
```powershell
claude plugin uninstall multi-agent-bot@multi-agent-bot
```
```powershell
claude plugin marketplace remove multi-agent-bot
```

## 已知限制

- 只支持 Windows。
- Codex 版从默认位置 `%USERPROFILE%\.codex\plugins\cache\` 启动插件程序；如果你设置了 `CODEX_HOME` 把 Codex 目录挪到别处，团队工具会加载不出来。
- 同一个项目同时只能运行一个团队任务。
- 执行不会停下来问你：它能做的事以你自己客户端的权限为准；撤销只覆盖项目里的文本文件。
- 执行和评审各使用一次或多次模型调用，耗用相应客户端的额度。
- `multi-agent-bot.exe` 没有数字签名，杀毒软件可能提示；也可以按 AGENTS.md 第 10 节从源码自己打包。

## 目录

| 路径 | 内容 |
|---|---|
| `plugins/multi-agent-bot/` | 插件本体：技能、MCP 配置、`bin/multi-agent-bot.exe` |
| `.claude-plugin/`、`.agents/plugins/` | Claude Code 和 Codex 的插件市场文件（本文件夹就是插件市场） |
| `src/` | `multi-agent-bot.exe` 的 Python 源码 |
| `tests/` | 测试 |
| `tools/build_plugin.py` | 从源码重新打包 |
| `AGENTS.md` / `CLAUDE.md` | 给 AI 助手的完整说明（CLAUDE.md 只是引用 AGENTS.md） |
| `LICENSE`、`THIRD_PARTY_NOTICES.md` | 许可证与第三方声明 |

## 许可证

本项目以 [MIT 许可证](LICENSE) 开源。`multi-agent-bot.exe` 里打包的 Python 运行时、PyInstaller 启动程序等第三方组件各自遵循其许可证，见 [THIRD_PARTY_NOTICES.md](THIRD_PARTY_NOTICES.md)。

## 0.2.0：可靠交接、中途纠偏与证据

- `team_start.lead` 可显式指定当前真实会话的 provider/id；Codex 可从本次工具调用识别聊天，Claude Code 的团队技能会提供当前聊天 ID。无法核实时返回 unavailable 和原因，后续轮沿用已绑定会话。任务正文应包含必要上下文。
- start/revise 共享跨进程项目锁。成功、失败、取消均用 `team_wait` 返回实测文件改动；旧任务缺基线或遇到限制时明确标记 unknown/partial。
- 工作中补充一句话：主持调用 `team_steer`，结束当前 CLI 调用，再在同轮续接该角色的原会话，不消耗返工次数。正在执行的命令可能只完成了一部分，续接时先检查文件与操作结果。queued 表示待投递，delivered 表示运行时已接收。评审与后续返工沿用已送达的补充要求，采纳情况可从最终文件和测试核对。
- `team_evidence` 返回可打开的测试回执、结果、差异和截图路径，退出浏览器和 finish 后仍可打开。聊天历史不作为测试证据。
- `multi-agent-bot.exe --build-info` 查询源码指纹；`multi-agent-bot.exe --verify-source <源码目录>` 在无 Git 环境核对。

构建、合成进程冒烟和两个真实宿主的发布门槛见 [发布验证](docs/release-smoke.md)。

## 0.3.0：过程可见、自动清理、干净发布

- **实时进度**：主持等待期间，插件持续发送一行进度（角色、模型、第几轮、已用时、最新一步），不消耗模型 token；Codex 桌面端在哪里显示这一行，取决于客户端版本。
- **按阶段播报**：执行和评审每完成一个阶段或得出阶段性结论，会写一行 `【阶段】`（需要你决定的事写 `【需要决定】`）；主持随即用一句话转告你，然后继续等。60 秒内的多个阶段合并成一次，每轮最多 8 次；不想被打扰时让主持只在结束时汇报（`team_start` 的 `updates: "end"`）。
- **测试不再留下临时项目**：真实宿主测试结束后自动删除临时项目，以及它们在 Codex、Claude Code 里的会话和信任记录；`python tools/cleanup_test_hosts.py --all` 可列出并清理残留。
- **干净发布**：`python tools/package_release.py` 生成 `dist/multi-agent-bot-<版本>.zip`，只含发布文件（不含 `.workbench`、`__pycache__`），exe 与源码不一致或发现本机用户名、用户目录、计算机名时拒绝生成。不要直接复制文件夹分享。

## 0.4.0 的任务执行与验收

- **验收分工。** 改动期间先检查受影响的行为和约定的屏宽。需要全量验收时，主持指定负责人，在集成后的版本运行。评审员核对原始记录对应的版本、环境和覆盖范围，亲自检查高风险或证据不足的项目。你要求独立再跑一遍的项目仍按要求执行。
- **中途补充。** 需要立刻纠正方向时，主持可打断当前 CLI 并续接原会话。想让当前测试跑完再处理补充，可以用 `team_steer.delivery: "after_call"`。角色在一批耗时操作结束、证据保存后可查看待办，主动结束本次 CLI 调用，插件随即续接原会话。若跳过检查或补充来得较晚，则等下一个检查点或调用自然结束。这个模式不会打断在跑的命令。
- **额度接替。** 当某个角色遇到客户端明确报告的硬额度耗尽，默认可在该轮换到另一家客户端一次，沿用任务和已有证据，使用剩余时间。两家客户端都需能运行并有可用额度。普通 HTTP 429 不触发切换。如限定服务商，启动时使用 `quota_fallback: false`。任务报告记录实际完成该角色的模型。
- **评审副本。** 评审读取包含当前未提交改动的独立副本，报告记录内容 SHA-256。Git 项目默认复制受跟踪文件和未忽略的新文件。验收需要被忽略的构建、依赖或测试数据时，通过 `team_start.review_inputs` 指定所需项目相对路径；链接和特殊文件会列为缺项。评审在副本中产生的改动随副本清理。
