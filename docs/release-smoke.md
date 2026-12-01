# 发布验证

发布验证使用临时项目。真实宿主测试从团队进程之外启动官方 CLI，以单次运行的 MCP 参数连接待测 exe。无需安装插件或修改用户配置。

## 验证层级

1. `tests`：合成项目、合成会话；覆盖精确绑定、丢失绑定不回退、跨进程互斥、启动失败、取消、旧任务、范围和大小限制。0.4.0 新增两种指令投递时机、硬额度接替、评审副本和验收证据交接的回归。真实浏览器使用临时配置和合成网页。
2. `tools/release_smoke.py synthetic`：两个客户端适配器各测试 success / failure / cancel / steer。MCP 工具分派、runner、CLI 管道、进程停止和续接都是实际运行的代码；CLI 是独立 Python 合成进程。发现客户端及登录检查被替换，不调用真实模型，也不证明官方客户端版本兼容性。8 个案例不等于 8 次真实宿主测试。
3. 构建后的 exe：`--version`、`--build-info`、`--verify-source` 和 stdio MCP initialize。只验证发行包入口与内嵌指纹；没有冒充宿主工作流验收。
4. 用两个真实宿主各自发起并验收成功、失败、取消。发布工具用宿主原生 MCP 工具事件作为证据，对照磁盘上的文件和附件。合成进程结果与宿主结果分别记录。

## 本地自动检查

```powershell
$env:PYTHONDONTWRITEBYTECODE='1'
$env:PYTHONIOENCODING='utf-8'
$testDir = Join-Path $env:TEMP ("at-release-" + [guid]::NewGuid().ToString("N").Substring(0,8))
python -m pytest tests -q -p no:cacheprovider --basetemp $testDir
python tools/release_smoke.py synthetic --output "$env:TEMP/agent-team-process-results.json"
python tools/build_plugin.py
plugins/multi-agent-bot/bin/multi-agent-bot.exe --version
plugins/multi-agent-bot/bin/multi-agent-bot.exe --build-info
plugins/multi-agent-bot/bin/multi-agent-bot.exe --verify-source .
```

`--verify-source` 不调用 Git，无 Git 的源码 ZIP 也可核对。源码指纹按文本内容计算，可跨 Git 工作区的 LF/CRLF 换行核对。exe 哈希另按原始二进制计算。指纹覆盖源码、测试、构建/冒烟工具、技能、manifest、README、AGENTS 和本指南；不含 exe 自身、测试报告及许可证。exe 内嵌逐文件 SHA-256，旁边的 `build-info.json` 另记录 exe SHA-256；对照 `Get-FileHash ... -Algorithm SHA256`。这是可复核构建身份，不是数字签名或可重现二进制构建保证。修改纳入指纹的文件后必须重建。

打 ZIP 前核对拟发布文件。打包器递归收集工作目录并排除指定目录、后缀，无需文件已被 Git 跟踪；未提交的新文件也可能进入 ZIP。确认本次新增均为发布所需。使用与第三方声明一致、已装 PyInstaller 的 Python 运行打包，才能扫描 exe 内解压后的资源。脚本会核对 exe 和源码指纹，并拒绝含本机身份字符串的文件。

```powershell
git status --short --untracked-files=all
python tools/package_release.py
python -m zipfile -t dist/multi-agent-bot-0.4.0.zip
```

## 从两个真实宿主发起任务
在团队进程外，先确认两个官方客户端均已登录，然后运行以下命令。每次使用一个全新的临时项目目录。每个案例使用一个单独的官方宿主进程，从发起一直运行到终局。取消案例由主持先观察写入再发送取消。各案例的执行员使用已登录的 Codex。调用会消耗模型额度。终局记录、证据与文件变化必须一致，才能计为通过。

```powershell
python tools/host_result_smoke.py --host codex  --exe plugins/multi-agent-bot/bin/multi-agent-bot.exe --exercise "$env:TEMP/at-codex-<唯一后缀>"  --output "$env:TEMP/at-codex-results.json"
python tools/host_result_smoke.py --host claude --exe plugins/multi-agent-bot/bin/multi-agent-bot.exe --exercise "$env:TEMP/at-claude-<唯一后缀>" --output "$env:TEMP/at-claude-results.json"
```

两个命令结束时会自动删除本次的临时项目，以及它们在 Codex、Claude Code 里留下的会话和 Codex 信任记录（结果写进报告的 `cleanup` 字段）；要保留现场排查时加 `--keep`，查完再执行 `python tools/cleanup_test_hosts.py <目录> --apply`。手工做的真实宿主测试也只放在系统临时目录、以 `at-` 或 `agent-team-` 开头，结束后先运行 `python tools/cleanup_test_hosts.py --all` 核对清单，再加 `--apply` 删除。

已有任务可用 `--cases cases.json` 替换 `--exercise <目录>` 单独验证宿主回读。案例表含三行，各含 `case`（success、failure、cancel）、`project`（临时项目绝对路径）、`job_id`、`paths`（预期改动的相对路径列表）。回读与宿主从头发起的结果分开记录。可逐步检查的步骤如下。

## 逐步验证宿主操作

为每个案例新建系统临时项目，写入 `note.txt`（内容 `red`）和 `index.html`（一个按钮即可）。不要打开已有项目或旧聊天。记录宿主/CLI 版本、exe 哈希、实际命令、开始/结束时间以及返回 JSON。不要复制账号文件或历史日志。

Codex：在外层 PowerShell 用一次性命令行 MCP 配置启动交互会话，路径换成该开发副本 exe 的绝对路径（TOML 字符串使用正斜杠）。

```powershell
codex -C '<合成项目>' -c 'mcp_servers.release_team.command="C:/<开发副本>/plugins/multi-agent-bot/bin/multi-agent-bot.exe"' -c 'mcp_servers.release_team.args=["mcp","--wait-max","50"]' -c 'mcp_servers.release_team.tool_timeout_sec=120'
```

Claude Code：在合成项目写一个临时 `release-mcp.json`（仅此项目），内容为 `{"mcpServers":{"release_team":{"command":"C:/<开发副本>/plugins/multi-agent-bot/bin/multi-agent-bot.exe","args":["mcp","--wait-max","50"]}}}`，然后在该目录启动：

```powershell
claude --strict-mcp-config --mcp-config .\release-mcp.json
```

这两种方式均不安装插件、不覆盖缓存、不修改全局配置。只调用 `release_team` 下的工具。将仓库 team 技能作为操作说明；不要修改它要求的审批/沙箱策略。若客户端命令行版本不支持这些临时参数，报告实际错误，不改配置来绕过。

分别在 Codex 和 Claude Code 完成下表；给 worker/reviewer 的模型必须是用户已授权且可用的模型（通过每次 start 的 `team` 参数指定，不调用 configure）。

| 案例 | 操作 | 必须观察 |
|---|---|---|
| success | 批准任务：把 `note.txt` 改成 `green`，用本地命令验证；调用 start，必要时传当前真实 `lead:{provider,id}`，再 wait | awaiting_lead；changes 为 measured 且有 note.txt 前后哈希；handoff 为精确 ID 或明确 unavailable，绝不猜最近聊天 |
| failure | 新项目用一次性不可用模型名启动任务，然后正常 wait | failed，错误可见；仍返回 changes 与持久 evidence。零改动必须有 measured 基线；不能省略结果 |
| cancel | 让 worker 先写 `note.txt` 再执行有上限的 30 秒等待；文件更改后调用 cancel，再 wait | cancelled；已写文件出现在 changes；可打开 evidence；随后新任务可成功启动 |
| steer | 让 worker 写 red 并等待；活跃时说“改成 blue”，主持调用 team_steer；继续 wait | queued 先返回，随后 delivered；round 仍为 1、角色会话 ID 不变；最终 note.txt=blue。不能只凭 delivered 声称采纳 |
| binding | 记录 start 的 lead 与 handoff，再开启另一个合成聊天；revise 原任务 | 原 lead ID 不变；原记录不可读时 unavailable，不能选新聊天 |
| contention | 同项目同时两次 start，再以已终止旧任务 revise 与新 start 竞争 | 同时最多一个成功，另一个明确 busy；失败/取消后可重试 |
| evidence | reviewer 打开合成页面，截图、结束浏览器；finish 后调用 team_evidence | JPEG、result.json、changes.json、changes.diff 链接仍能打开；只能指向该 job 的 evidence 目录 |

把每个宿主的实际结果写入发布记录；任一真实宿主未测或失败即保留发布门槛未完成。对 early failure 与修改后的 failure 的区别要注明；合成进程已覆盖后者，真实宿主 failure 案例通常是前者。

## 状态和边界

- `team_steer` 面向当前活跃角色，每条最多 8,000 字符，每个任务最多 100 条。默认 `delivery: "immediate"` 在确认会话后打断当前 CLI，续接时先核对部分完成的命令或写入。`after_call` 等本次 CLI 自然结束后合批续接。两种投递都保留本轮和总时间限额。收尾竞争会明确拒绝。
- `queued` 是落盘待投递；`delivered` 是带指示的调用出现运行时活动，表示已送入执行，不保证模型遵守。取消前未送达的条目标记 cancelled，其余失败标记 undelivered；最终文件和测试才证明采纳。
- 改动结果是任务开始至终局的普通项目文件 SHA-256 差异，不是责任归因。排除目录列表随结果返回；链接不跟随、不可读/变动中/超限文件标记 partial/unknown。上限：单文件 16 MiB、总读取 256 MiB、20,000 文件。旧任务无基线时明确 unknown。
- evidence 保存团队生成的结果、差异、浏览器截图，以及可识别的直接测试命令回执。每角色每轮最多保留 64 条测试回执；工具给出的退出码和可解析的 pytest/unittest 计数会随回执保存。不会把完整终端输出和命令参数复制为测试回执。单文件最多 8 MiB，目录总计 32 MiB、100 个文件。其中为终局三份报告预留 17 MiB 和 3 个文件名额。截图不能归档时，评审员仍能看到图像；返回的 persisted、temporary_path 和 evidence_error 区分可交付附件与临时截图。工作台记录在 finish 后保留。历史记录另有专用目录，不作为测试证据。
- 项目锁由操作系统持有，进程退出自动释放；状态预留跨 start/revise/cancel 串行化。launcher 存活但未成功启动时不会擅自抢占。

## 0.4.0 专项验证

| 项目 | 核对内容 |
|---|---|
| 硬额度与接替 | 用合成客户端发送明确的窗口耗尽事件，检查实际服务商、接替记录及任务剩余时限。通用 429、网络错误、关闭 `quota_fallback`、第二家也耗尽分别验证。 |
| 不打断长测试的补充 | 在受控命令运行期间发送 `after_call`，确认原命令完成。模拟角色在批次结束后检查只读待办文件，排除已经随本次调用收到的条目，主动结束调用，然后在同一会话接收新要求。另测跳过检查后自然结束、紧急中断与取消。 |
| 独立评审副本 | 固定包含未提交内容的候选版本，在评审副本修改或删除测试文件，再验证主项目和下一次评审读取的内容。核对内容 SHA-256、忽略文件、显式 `review_inputs` 和链接缺项。 |
| 完整验收分工 | 将执行员的 `verification_runs` 与最终版本、环境、范围、原始日志对照。核实评分项的 `verification_source` 能区分亲自操作、查阅既有证据、两者兼有和未验证。 |

合成测试可验证任务控制和报告传递。正式客户端能否在对应版本识别限额、恢复会话并完成验收，按实际完成的宿主案例单列。
