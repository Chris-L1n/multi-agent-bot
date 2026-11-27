"""Session ids the workbench itself created in Claude Code or Codex.

Team roles keep native sessions so a role can resume its own exact context. Those sessions are already
recorded verbatim by the workbench, so history discovery skips them instead of importing them twice.
"""
import json
import os
from pathlib import Path
import threading

_LOCK = threading.Lock()
LIMIT = 5000


def path():
    override = os.environ.get("AGENT_REVIEW_OWNED_SESSIONS")
    return Path(override) if override else Path.home() / ".agent-review-workbench" / "own-sessions.json"


def ids():
    try:
        data = json.loads(path().read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return set()
    return {i for i in data if isinstance(i, str)} if isinstance(data, list) else set()


def add(session_id):
    if not isinstance(session_id, str) or not session_id.strip():
        return
    with _LOCK:
        known = [i for i in ids() if i != session_id][-(LIMIT - 1):] + [session_id]
        target = path()
        target.parent.mkdir(parents=True, exist_ok=True)
        staging = target.with_name(target.name + ".tmp")
        staging.write_text(json.dumps(known), encoding="utf-8")
        os.replace(staging, target)


def is_owned(file_path, known=None):
    """Claude names a session file <id>.jsonl; Codex embeds the thread id in its rollout file name."""
    name = Path(file_path).stem
    known = ids() if known is None else known
    return any(session_id in name for session_id in known)
