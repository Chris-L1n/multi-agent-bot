---
name: team-history
description: List and read, verbatim, this project's past conversations from Claude Code, Codex and Multi-Agent Bot jobs (user messages with images, replies, condensed tool calls). Use for "/team-history", "历史对话", "之前在 Codex 里聊了什么", "评审原话是什么".
---

# Verbatim history

Reply in the user's language.

1. `team_history` without `key` lists conversations (client, title, last update). Show them as a list.
2. `team_history` with `key` returns the messages verbatim, paged (`offset`, `next_offset`).
   - Quote messages as they are. Do **not** summarize unless the user asks for a summary.
   - Images appear as file paths under `.workbench/transcripts/images/`; open them if you need to see them.
   - Thinking/reasoning is not included (both clients store it encrypted); tool calls are one line each.
3. Team jobs (`team-…` keys) are one time-ordered record: the user and lead messages during the job, the
   worker's and reviewer's own steps (each row has `role`, `round`, `provider`, `model`), the worker
   reports, the reviewer verdicts with findings, and the final outcome. A readable copy is the `.md` file
   next to it (`team_finish` returns its path).
