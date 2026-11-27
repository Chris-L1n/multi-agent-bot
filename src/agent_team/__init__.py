"""Multi-Agent Bot: a Claude Code / Codex plugin backend.

The model the user is talking to (in Claude Code or Codex) is the lead. This package runs the worker and
the reviewer through the official CLIs as background jobs, keeps project snapshots so changes can be
undone, and hands conversation history over verbatim (thinking dropped, images kept, tool calls condensed).
"""
VERSION = "0.3.0"
