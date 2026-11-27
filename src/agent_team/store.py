"""Small file helpers shared by the plugin backend."""
import json
import os
from datetime import datetime, timezone
from pathlib import Path


def home():
    """Per-user data folder (team defaults, model cache)."""
    override = os.environ.get("AGENT_TEAM_HOME")
    return Path(override) if override else Path.home() / ".agent-team"


def now():
    return datetime.now(timezone.utc).isoformat(timespec="seconds")


def read_json(path, default=None):
    try:
        data = json.loads(Path(path).read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return default
    return data


def write_json(path, data):
    """Atomic write so a reader never sees half a file."""
    path = Path(path)
    path.parent.mkdir(parents=True, exist_ok=True)
    staging = path.with_name(f"{path.name}.{os.getpid()}.tmp")
    staging.write_text(json.dumps(data, ensure_ascii=False, indent=1), encoding="utf-8")
    for attempt in range(20):
        try:
            os.replace(staging, path)
            return
        except PermissionError:  # Windows: a reader has the file open for a moment.
            import time
            time.sleep(.05 * (attempt + 1))
    os.replace(staging, path)


def append_jsonl(path, item):
    path = Path(path)
    path.parent.mkdir(parents=True, exist_ok=True)
    with path.open("a", encoding="utf-8") as stream:
        stream.write(json.dumps(item, ensure_ascii=False) + "\n")


def read_jsonl(path, start=0):
    """Items from line `start` onwards and the next start index."""
    try:
        lines = Path(path).read_text(encoding="utf-8").splitlines()
    except OSError:
        return [], start
    items = []
    for line in lines[start:]:
        try:
            items.append(json.loads(line))
        except ValueError:
            continue
    return items, len(lines)
