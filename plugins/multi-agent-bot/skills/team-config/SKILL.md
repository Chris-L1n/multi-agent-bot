---
name: team-config
description: Show or change the Multi-Agent Bot's worker and reviewer — company (Anthropic/Claude or OpenAI/Codex), exact model and thinking effort — globally or for this project, and list the models available. Use for "/team-config", "换模型", "执行换成…", "评审用…", "有哪些模型".
---

# Team configuration

Reply in the user's language.

- **Show**: `team_status` → present worker and reviewer as a small table (company, model, effort, and
  whether the setting is the built-in default, global, or project-only).
- **List models**: `team_models`. OpenAI models come from the user's real Codex catalog, with the
  efforts each supports. Anthropic models are the documented list for the installed Claude Code
  (Claude Code cannot list models itself) — say so in one line.
- **Change**: `team_configure` with `member` (worker / reviewer), `provider` (claude = Anthropic,
  codex = OpenAI), `model`, `effort`, and `scope`:
  - `global` = default for every project (use this unless the user says "only this project");
  - `project` = only this project.
  When the company changes, a model is required.
- **Verify a model** only when the user asks: `team_verify_model` makes one tiny real call (uses a
  little quota) and reports which model actually answered.
- The lead is always the model the user is talking to now; it cannot be configured here.
- Advice when asked: worker and reviewer from **different** companies catch more mistakes.
