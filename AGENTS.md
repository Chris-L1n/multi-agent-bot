# Multi-Agent Bot — instructions for AI assistants

You are an AI assistant (Codex, Claude Code, or similar) and a user asked you to install, use, configure,
update, troubleshoot or remove **Multi-Agent Bot** from this folder or its GitHub repository. This file tells you
exactly how. Reply to the user in their language; keep these instructions in English internally.

## 1. What Multi-Agent Bot is

A plugin for **Claude Code** and **Codex** that turns the user's normal chat into a three-role team:

- **Lead** = the session the user is talking to (Claude Code or Codex). It plans with the user, waits for
  approval, starts the team, judges the review and reports.
- **Worker** = a background Claude Code or Codex session that edits the project, runs commands, uses the
  network and the user's own MCP tools without stopping to ask.
- **Reviewer** = a background Claude Code or Codex session that drafts a rubric (or uses the user's), verifies
  every item with evidence, may run commands and tests web pages in a real headless browser (Edge/Chrome).
  Each attempt uses a disposable private copy of the same candidate.

Worker and reviewer can each be from Anthropic (Claude) or OpenAI (Codex), any model the user's account has.
The plugin calls the user's own installed and logged-in `claude` / `codex` clients. It never reads, stores or
sends credentials.

Folder layout:

```
.claude-plugin/marketplace.json     Claude Code marketplace (this folder is the marketplace root)
.agents/plugins/marketplace.json    Codex marketplace
plugins/multi-agent-bot/                 the plugin itself
  .claude-plugin/plugin.json, .mcp.json        Claude Code manifest and MCP server
  .codex-plugin/plugin.json, codex.mcp.json    Codex manifest and MCP server
  skills/team, skills/team-config, skills/team-history
  bin/multi-agent-bot.exe + bin/_internal/   prebuilt Windows x64 program (MCP server, job runner, browser driver);
                                         the exe needs its _internal/ folder next to it
  LICENSE, THIRD_PARTY_NOTICES.md, third_party/   licenses that travel with installed copies
src/agent_team/, src/workbench/     Python source of bin/multi-agent-bot.exe
tests/                              pytest suite
tools/build_plugin.py               rebuilds bin/multi-agent-bot.exe and codex.mcp.json
```

## 2. Rules for you

- **Ask before installing.** Installing adds a marketplace and a plugin to the user's Claude Code / Codex
  configuration. Say what will change and get a clear yes. Same for uninstalling and for editing their config.
- **Never** use or suggest `--dangerously-bypass-approvals-and-sandbox`, `--dangerously-bypass-hook-trust`,
  `--dangerously-skip-permissions` or similar flags to make anything work.
- **Never** open, copy or print credential files (`~/.codex/auth.json`, `~/.claude/.credentials.json`) or the
  user's chat histories. Nothing in this guide needs them.
- Do not start a team job on a project unless the user asked for it in that project.
- Report what really happened: show command output when something fails; never claim a check passed if
  you did not run it.
- **Clean up after real-host tests.** Every test that runs the real Codex or Claude Code leaves
  conversations (and Codex trust entries) that keep the temporary project in the user's sidebar even after
  the folder is gone. Put such projects directly in the system temp folder with a name starting with
  `at-` + `codex-`/`claude-`/`release-`/`smoke-`/`r-`, or `agent-team-`, and remove them when done with
  `python tools/cleanup_test_hosts.py <folder> --apply` (`tools/host_result_smoke.py` does this itself
  unless `--keep`). Never create disposable projects anywhere else. `--all` lists every stale one; it
  only deletes with `--apply`.
- **Share only the release zip** (`python tools/package_release.py`), or the files tracked by git. Never
  copy this folder directly: `.workbench/` holds job records and conversation archives and `__pycache__/`
  holds local paths.

## 3. Requirements (check them; do not install missing software without asking)

| Need | How to check | Notes |
|---|---|---|
| Windows 10/11, 64-bit | `[Environment]::Is64BitOperatingSystem` | The bundled exe is Windows-only. macOS/Linux are **not supported yet**; say so. |
| Codex, logged in (if Codex is the host or a team member) | `codex --version`, `codex login status` | The Codex desktop app ships its CLI at `%LOCALAPPDATA%\OpenAI\Codex\bin\<id>\codex.exe`, which may not be on PATH. Tested with 0.167. |
| Claude Code CLI, logged in (if Claude is the host or a team member) | `claude --version`, then `claude -p "say ok"` | Tested with 2.1.317. A subscription login is expected. |
| Microsoft Edge or Google Chrome | Edge is preinstalled on Windows | Optional: without it the reviewer cannot test pages in a browser. |
| Python | not needed | Only for rebuilding from source (section 10). |

## 4. Install

`<SOURCE>` is the GitHub repository `Chris-L1n/multi-agent-bot` (https://github.com/Chris-L1n/multi-agent-bot),
or the absolute path of a local copy of it (e.g. `C:\path\to\multi-agent-bot`), or another `owner/repo` that
contains this folder **as its root**. The marketplace name is `multi-agent-bot`; keep it.

### Codex

```
codex plugin marketplace add <SOURCE>
codex plugin add multi-agent-bot@multi-agent-bot
```

Verify:

```
codex plugin list      -> multi-agent-bot@multi-agent-bot  installed, enabled
codex mcp list         -> a server named "team", enabled
```

Important: Codex 0.167 on Windows does not expand `${PLUGIN_ROOT}` in plugin MCP settings, so
`codex.mcp.json` starts the program from the fixed default install location
`%USERPROFILE%\.codex\plugins\cache\multi-agent-bot\multi-agent-bot\<version>\bin\multi-agent-bot.exe` through `cmd.exe`.
Therefore:
- if the user set `CODEX_HOME` to another folder, the team tools will not load (tell them);
- the marketplace must be named `multi-agent-bot` and the plugin `multi-agent-bot` (do not rename).

### Claude Code

```
claude plugin marketplace add <SOURCE>
claude plugin install multi-agent-bot@multi-agent-bot
```

Verify with `claude plugin list`. To try it for one session without installing:
`claude --plugin-dir <this folder>\plugins\multi-agent-bot`.

### After installing

Tell the user to **start a new session**; sessions opened before the install do not load the plugin.

Smoke test (cheap, read-only): in a new session in any folder, ask "show the agent team configuration".
The lead should call `team_status` and show the worker and reviewer. In Codex, read-only team tools run
without approval.

## 5. Using it (explain this to the user)

- Ask in plain words, e.g. "用团队完成：……" / "use the agent team to …". To force it: in Codex type `$` and
  pick the team skill (or `/skills`); in Claude Code use `/multi-agent-bot:team`.
- The lead reads the project, proposes a plan (goal, steps, acceptance criteria, files, models, anything
  that reaches outside the project, how it will be judged) and **waits for approval**.
- After approval the worker works, then the reviewer reviews. While they work:
  - the client shows a live progress line sent by the plugin (role, model, round, minutes, latest step);
    it costs no tokens. Where the Codex desktop app displays it may vary by version;
  - the worker and reviewer mark each finished stage or interim conclusion with a `【阶段】` line (and
    `【需要决定】` for a question only the user can settle). The lead relays each one to the user in one
    short line — stages, not timers. Stages less than 60 s apart are merged; at most 8 per round; each
    relay costs one lead request. `updates: "end"` on `team_start` turns relays off.
  Then the lead reports: changed files, real test results, the rubric item by item, its ruling on each
  finding. Up to 3 rounds per job.
- If the task needs full acceptance, assign one owner to run it after integration. Run focused checks
  during edits. The reviewer matches original evidence to the inputs, scope and environment, directly
  verifies high-risk or uncertain items and follows any explicit request for a separate full run.
- The user then accepts (`team_finish`) or undoes (`team_undo` restores all text files the job changed).
- Give a rubric (评分表) in the chat or as a file in the project to have the work judged by it; otherwise
  the reviewer drafts one from the goal.
- In Codex the tools that change things (start, revise, undo, configure) ask for approval the first time;
  choosing "always allow" stops the prompts.
- Other skills: change models ("执行换成 Claude Opus 5.5"), list models, read past conversations verbatim.

## 6. Configure the team

Precedence: per-job override (`team_start` → `team`) > project file > global file > built-in default.

- Global: `%USERPROFILE%\.agent-team\team.json`
- One project: `<project>\.workbench\team.json`
- Built-in default: worker `codex` / `gpt-6-astra`, reviewer `claude` / `claude-sonnet-5-5`, effort `default`.

```json
{
  "worker":   {"provider": "codex",  "model": "gpt-6-astra",     "effort": "high"},
  "reviewer": {"provider": "claude", "model": "claude-opus-5-5", "effort": "high"}
}
```

- `provider`: `claude` (Anthropic) or `codex` (OpenAI). Only list the member you change.
- `effort`: `default`, `low`, `medium`, `high`, `xhigh`, `max` (`ultra` only for Codex). With `default` the
  worker follows the user's own client default (it loads their config), which may be a very high effort.
- Prefer letting the lead do it (`team_configure`); `team_models` lists OpenAI models from the user's real
  Codex catalog and a documented list for Claude; `team_verify_model` makes one tiny paid call.
- The lead's own model is whatever the user picked in their client; it is not configured here.
- The default `team_start.quota_fallback` is true. An explicit hard quota exhaustion can switch the
  affected role to the other provider once per round, within the remaining time. Prefer that provider's
  configured team member if present, otherwise use its built-in default. The handoff starts a fresh
  provider session and carries the task and available evidence. It uses the other client's account and
  quota. Set `quota_fallback: false` for a provider-specific task. Report the actual model and handoff.

## 7. What the worker and reviewer may do

| Role | Capabilities | Approvals |
|---|---|---|
| Claude worker | The user's Claude Code as they have it: settings, CLAUDE.md, MCP servers, skills, plugins, hooks, all built-in tools, network | `--permission-mode auto` (Claude Code's own classifier) |
| Codex worker | The user's Codex config: MCP, plugins, skills, rules, trusted hooks; workspace-write sandbox with network | requests go to Codex automatic review (`approvals_reviewer="auto_review"`) |
| Claude reviewer | Read, search, Bash/PowerShell, real browser; not the user's settings, plugins or MCP (project CLAUDE.md is read) | only these tools, never prompts |
| Codex reviewer | read-only sandbox, commands, real browser; not the user's config | browser tools pre-approved |

The worker never sees the team's own tools: the plugin's server hides them when it runs below a team job, so
teams cannot nest. Undo covers text files in the project only, not effects outside it (installed packages,
messages sent, pushes); the lead must list such effects in the plan.

The reviewer runs project commands from a private copy. For Git projects this includes tracked working-tree
contents and non-ignored new files. Pass required ignored assets, build outputs or dependencies as
project-relative `team_start.review_inputs`. Keep that list specific: selected directories are copied
recursively. The snapshot records a content SHA-256 and identifies omitted links or special files. A
replacement reviewer receives a fresh copy of the same inputs. Include missing dependencies or evidence in
the coverage report if they prevented a check.

## 8. Files it creates

- `%USERPROFILE%\.agent-team\` — `team.json`, a 24 h cache of the Codex model list, `runners\` (PIDs of
  running jobs, used to stop nested teams).
- `<project>\.workbench\` — `jobs\` (state, snapshots for undo, progress) and `transcripts\` (hand-over
  archive and one merged time-ordered record per finished job, `.jsonl` + readable `.md`). A
  `.workbench\.gitignore` keeps both out of git. Records may contain the first characters of command output.
- `%USERPROFILE%\.agent-review-workbench\own-sessions.json` — IDs of worker/reviewer sessions, so they are
  never mistaken for the lead's conversation.
- The worker's and reviewer's sessions also appear in the user's own Claude Code / Codex history.
- Temporary browser profiles and screenshots under `%TEMP%\agent-team-browser-*`, `agent-team-shots-*`
  (removed on close; leftovers older than 6 h are swept).

## 9. Troubleshooting

| Symptom | Check / fix |
|---|---|
| Team tools missing in Codex | New session? `codex mcp list` shows `team` enabled? `CODEX_HOME` not set to another folder? Re-run `codex plugin add multi-agent-bot@multi-agent-bot`. |
| Team tools missing in Claude Code | New session? `claude plugin list`; `claude plugin details multi-agent-bot@multi-agent-bot` lists its skills and MCP server. |
| Codex: "requires approval, but approval policy is never" | Happens only in non-interactive `codex exec` for tools that change things. Use an interactive session and approve. Do not bypass. |
| `team_wait` ended with a timeout error | Harmless: the job keeps running; call `team_wait` again. |
| Reviewer says browser tools are missing | Install Edge or Chrome, or set `AGENT_TEAM_BROWSER` to the browser exe. |
| Job failed | `team_status` / `team_wait` show the error; details in `<project>\.workbench\jobs\<id>\runner.log`. |
| Antivirus / SmartScreen blocks `multi-agent-bot.exe` | It is an unsigned PyInstaller build. Either allow it, or rebuild it yourself from `src/` (section 10). |

## 10. Rebuild from source / develop

Requires Windows and Python 3.11+ (3.12 tested).

```
python -m venv .venv
.venv\Scripts\python -m pip install pytest pyinstaller
.venv\Scripts\python -m pytest tests -q
.venv\Scripts\python tools\build_plugin.py
```

License: MIT ([LICENSE](LICENSE)); third-party components bundled in the exe are listed in
[THIRD_PARTY_NOTICES.md](THIRD_PARTY_NOTICES.md) and, for installed copies, in
`plugins/multi-agent-bot/THIRD_PARTY_NOTICES.md` with full texts in `plugins/multi-agent-bot/third_party/`. If you rebuild
with a different Python or PyInstaller version, update the versions in both notice files and copy the new
license texts (Python's `LICENSE.txt` next to `python.exe`; PyInstaller's `COPYING.txt` in its `dist-info`).

`tools/build_plugin.py` checks that the version in `src/agent_team/__init__.py` matches both
`plugins/multi-agent-bot/.claude-plugin/plugin.json` and `.codex-plugin/plugin.json`, writes `codex.mcp.json` and
builds `plugins/multi-agent-bot/bin/multi-agent-bot.exe`. Bump all three versions together when releasing; users
then run `codex plugin add multi-agent-bot@multi-agent-bot` / `claude plugin update` (or reinstall) to get it. Two tests
start a real headless Edge/Chrome and are skipped when none is installed.

To share a release: `python tools/package_release.py` writes `dist/multi-agent-bot-<version>.zip`. It refuses
when the exe was not built from the current sources or when any file (the exe decompressed, if PyInstaller
is installed) contains this computer's user name, home folder or computer name; `--forbid "<text>"` adds
more strings. After real-host tests run `python tools/cleanup_test_hosts.py --all` and, after checking the
list, the same with `--apply` (see section 2).

## 11. Update and uninstall

Update: pull or replace this folder, then reinstall the plugin (`codex plugin add multi-agent-bot@multi-agent-bot`;
`claude plugin install multi-agent-bot@multi-agent-bot` or `claude plugin update multi-agent-bot@multi-agent-bot`). Start a new
session.

Uninstall (ask first):

```
codex plugin remove multi-agent-bot@multi-agent-bot
codex plugin marketplace remove multi-agent-bot
claude plugin uninstall multi-agent-bot@multi-agent-bot
claude plugin marketplace remove multi-agent-bot
```

Optional cleanup: `%USERPROFILE%\.agent-team\` and `<project>\.workbench\` in projects where it ran.

## 12. Known limitations

- Windows only for now.
- One team job per project at a time.
- The lead is the model the user is talking to; to switch the lead, switch model or client.
- Each job costs more quota than a single chat: worker and reviewer each run full sessions, and every
  request re-sends its context (most of it hits the prompt cache).
- Codex cannot be listed in OpenAI's plugin directory (local MCP servers are limited to approved partners);
  distribute through GitHub as described above.

## 13. Reliable lifecycle and live instructions (0.2.0)

- Bind the exact current host session using `team_start.lead:{provider,id}` when known; otherwise
  inspect the binding result for this tool call. The Claude skill supplies the current chat ID. A cached
  process environment is insufficient to identify a Claude chat after it changes. Missing/ambiguous identity means no handoff, with a
  reason. Never substitute the newest chat. Binding stays fixed through revisions.
- When the user corrects active work, call `team_steer`. Its default `delivery: "immediate"` interrupts
  the current CLI once the session is known. Check partial writes and command effects before retrying.
  Use `delivery: "after_call"` to let work in progress finish. After a costly batch completes and its
  evidence is saved, the role can check the queued-instruction metadata and voluntarily finish its CLI
  invocation before starting another batch. Delivery waits for a subsequent check or natural completion
  if that opportunity is missed. Pending instructions are delivered together on continuation in the same
  round. Check the delivery receipt and verify the final result against the instruction.
- start/revise share an OS-held project transaction lock. Success, failure and cancellation (including
  early failures) return changes and evidence through normal wait. Report partial/unknown honestly;
  legacy jobs may have no baseline.
- Link `team_evidence` artifacts. Recognized test receipts, screenshots, result JSON and diffs in the job evidence folder survive
  browser close and finish. History is not test evidence. Evidence has size/count and project limits.
- Query the release with `multi-agent-bot.exe --build-info`; `--verify-source <source folder>` requires no
  Git. The sidecar build-info.json also records the exe SHA-256. Rebuild after source changes and
  preserve `CREATE_NEW_PROCESS_GROUP | CREATE_NO_WINDOW`.
- Follow [docs/release-smoke.md](docs/release-smoke.md) for synthetic and two-host release gates.
  Distinguish mocks, real synthetic CLI processes, real browsers and real hosts. Never call nested teams.
