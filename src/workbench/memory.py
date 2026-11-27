"""Project memory: one unified, program-written record of what happened in a project.

Every event, whether it came from the workbench, from Claude Code or from Codex, becomes one JSON line in
<project>/.workbench/journal.jsonl with the same fields. From that journal the program renders a readable
进度记录.md and a managed summary block inside AGENTS.md (and CLAUDE.md when present), which both tools load
on their own at the start of every session. Native chat logs are inputs only: they are converted into the
unified format by sync_native(), which the workbench and the tools' Stop hooks both call.
"""
from contextlib import contextmanager
from datetime import datetime, timezone
import json
import os
from pathlib import Path
import time

DIR = ".workbench"
JOURNAL = "journal.jsonl"
READABLE = "进度记录.md"
STATE = "memory-state.json"
TRANSCRIPTS = "transcripts"
START = "<!-- workbench-memory:start -->"
END = "<!-- workbench-memory:end -->"
BLOCK_LIMIT = 6000
PROMPT_LIMIT = 8000
SOURCES = {"workbench": "工作台", "claude": "Claude Code", "codex": "Codex"}
RECORDED = {"passed", "accepted", "unverified", "undone", "cancelled", "failed"}
_STATUS = {"passed": "评审通过", "accepted": "用户接受", "unverified": "等用户决定", "undone": "已撤销",
           "cancelled": "已取消", "failed": "出错", "ready": "已回复"}
_PROVIDER = {"codex": "Codex", "claude": "Claude"}


def now():
    return datetime.now(timezone.utc).isoformat(timespec="seconds")


def folder(project):
    return Path(project) / DIR


def enabled(project):
    return (folder(project) / JOURNAL).is_file()


@contextmanager
def _locked(project, wait=10.0):
    """A cross-process lock so the app and a hook never rewrite the journal at the same moment."""
    lock = folder(project) / ".lock"
    deadline = time.monotonic() + wait
    while True:
        try:
            handle = os.open(lock, os.O_CREAT | os.O_EXCL | os.O_WRONLY)
            break
        except FileExistsError:
            try:
                if time.time() - lock.stat().st_mtime > 120:  # Left behind by a killed process.
                    lock.unlink(missing_ok=True)
                    continue
            except OSError:
                pass
            if time.monotonic() > deadline:
                raise TimeoutError("项目记忆正被另一个进程更新。")
            time.sleep(.1)
    try:
        yield
    finally:
        os.close(handle)
        lock.unlink(missing_ok=True)


def _write(path, text):
    path.parent.mkdir(parents=True, exist_ok=True)
    staging = path.with_name(path.name + ".tmp")
    staging.write_text(text, encoding="utf-8", newline="\n")
    os.replace(staging, path)


def load(project):
    path = folder(project) / JOURNAL
    entries = []
    try:
        lines = path.read_text(encoding="utf-8").splitlines()
    except OSError:
        return entries
    for line in lines:
        try:
            item = json.loads(line)
        except ValueError:
            continue
        if isinstance(item, dict) and isinstance(item.get("id"), str):
            entries.append(item)
    return sorted(entries, key=lambda e: e.get("time") or "")


def _save_entries(project, entries):
    text = "".join(json.dumps(e, ensure_ascii=False) + "\n" for e in sorted(entries, key=lambda e: e.get("time") or ""))
    _write(folder(project) / JOURNAL, text)


def _clip(text, limit):
    text = " ".join(str(text or "").split()) if limit < 400 else str(text or "").strip()
    return text if len(text) <= limit else text[:limit].rstrip() + "…"


# ---- Unified entries ------------------------------------------------------------------------------

def entry_from_run(run):
    """A workbench development task or conversation as a unified entry; None when not worth recording."""
    kind = run.get("kind", "review")
    if kind == "conversation":
        turns = run.get("turns") or []
        if run["status"] not in ("ready", "cancelled") or not turns:
            return None
        question = next((t["text"] for t in reversed(turns) if t.get("role") == "user"), run.get("task", ""))
        answer = next((t["text"] for t in reversed(turns) if t.get("role") == "assistant"), "")
        return {"id": "workbench:" + run["id"], "source": "workbench", "type": "discussion",
                "transcript": transcript_path("workbench-" + run["id"]),
                "time": run.get("updated") or now(), "title": _clip(run.get("task"), 120),
                "by": _PROVIDER.get((run.get("roles") or {}).get("draft"), ""),
                "request": _clip(question, 600), "result": _clip(answer, 1200), "files": [], "open": [],
                "status": _STATUS.get(run["status"], run["status"])}
    if run["status"] not in RECORDED:
        return None
    from .projects import feed_entry
    feed = feed_entry(run)
    outcome = feed["outcome"]
    roles = run.get("roles") or {}
    verdict = {"pass": "评审通过", "revise": "评审要求修改", "unverified": "评审后仍有待决定事项"}.get(outcome.get("action"), "")
    return {"id": "workbench:" + run["id"], "source": "workbench", "type": "development",
            "transcript": transcript_path("workbench-" + (run.get("team_parent") or run["id"])),
            "time": run.get("updated") or now(), "title": _clip(run.get("task"), 120),
            "by": _PROVIDER.get(roles.get("draft"), "") + " 写 / " + _PROVIDER.get(roles.get("review"), "") + " 审",
            "request": _clip(run.get("task"), 600), "result": _clip(run.get("summary"), 1500),
            "files": [c["label"] + " " + c["path"] for c in feed["changes"]][:30],
            "review": verdict, "open": [i["text"] for i in outcome.get("open", [])][:8],
            "status": _STATUS.get(run["status"], run["status"])}


def entry_from_session(desc, turns):
    """A native Claude Code or Codex session as a unified entry."""
    users = [t["text"] for t in turns if t.get("role") == "user"]
    answers = [t["text"] for t in turns if t.get("role") == "assistant"]
    if not users and not answers:
        return None
    where = desc.get("relative_project") or "."
    return {"id": "session:" + desc["id"], "source": desc["provider"], "type": "session",
            "time": desc.get("updated_at") or now(), "title": _clip(desc.get("title") or (users or answers)[0], 120),
            "by": desc.get("client") or SOURCES.get(desc["provider"], desc["provider"]),
            "where": "" if where == "." else where,
            "request": _clip(users[-1] if users else "", 600), "result": _clip(answers[-1] if answers else "", 1200),
            "files": [], "open": [], "status": ""}


def upsert(project, entry):
    """Insert or replace one entry; returns True when the journal changed."""
    if not entry or not enabled(project):
        return False
    with _locked(project):
        entries = load(project)
        old = next((e for e in entries if e["id"] == entry["id"]), None)
        if old == entry:
            return False
        entries = [e for e in entries if e["id"] != entry["id"]] + [entry]
        _save_entries(project, entries)
        refresh_outputs(project, entries)
    return True


# ---- Rendering ------------------------------------------------------------------------------------

def _line(entry, detail=True, size=500):
    when = (entry.get("time") or "")[:16].replace("T", " ")
    head = f"- **{when} · {SOURCES.get(entry.get('source'), entry.get('source'))}"
    if entry.get("by") and entry["by"] != SOURCES.get(entry.get("source")):
        head += f"（{entry['by']}）"
    head += f"**：{entry.get('title') or ''}"
    if entry.get("where"):
        head += f"  〔子目录 {entry['where']}〕"
    if entry.get("status"):
        head += f"  [{entry['status']}]"
    parts = [head]
    if detail:
        if entry.get("request") and entry.get("request") != entry.get("title"):
            parts.append("  - 请求：" + _clip(entry["request"], min(300, size)))
        if entry.get("result"):
            parts.append("  - 结果：" + _clip(entry["result"], size))
        if entry.get("files"):
            parts.append("  - 文件：" + "、".join(entry["files"][:12]))
        if entry.get("review"):
            parts.append("  - 评审：" + entry["review"])
        for item in entry.get("open", [])[:5]:
            parts.append("  - 待解决：" + _clip(item, 240))
        if entry.get("transcript"):
            parts.append("  - 原文：" + entry["transcript"])
    return "\n".join(parts)


def _current_state(entries):
    developments = [e for e in entries if e.get("type") == "development"]
    lines = []
    if developments:
        last = developments[-1]
        lines.append(f"- 最近一次工作台开发：{last.get('title')}（{last.get('status')}）")
        for item in last.get("open", [])[:5]:
            lines.append("  - 待解决：" + _clip(item, 240))
    if entries:
        last = entries[-1]
        lines.append(f"- 最近一次活动：{(last.get('time') or '')[:16].replace('T', ' ')} · "
                     f"{SOURCES.get(last.get('source'), last.get('source'))} · {last.get('title')}")
    return "\n".join(lines) or "- 还没有记录。"


def compact(entries, limit=BLOCK_LIMIT, exclude=None, size=220):
    """Current state plus the most recent entries that fit within the limit, newest first."""
    entries = [e for e in entries if e.get("id") != exclude]
    text = "## 当前状态\n" + _current_state(entries) + "\n\n## 最近记录（新的在前）\n"
    used = len(text)
    lines = []
    for entry in reversed(entries):
        line = _line(entry, size=size)
        if used + len(line) + 1 > limit:
            line = _line(entry, detail=False)
            if used + len(line) + 1 > limit:
                break
        lines.append(line)
        used += len(line) + 1
    omitted = len(entries) - len(lines)
    tail = f"\n（另有 {omitted} 条更早的记录，见 {DIR}/{READABLE}）" if omitted > 0 else ""
    return text + "\n".join(lines) + tail


def render_full(entries):
    return ("# 项目进度记录\n\n本文件由双模型评审工作台根据 " + f"{DIR}/{JOURNAL} 自动生成，请勿手动编辑；"
            "工作台、Claude Code 和 Codex 中完成的工作都会记在这里。\n\n"
            + "## 当前状态\n" + _current_state(entries) + "\n\n## 全部记录（新的在前）\n"
            + "\n".join(_line(e) for e in reversed(entries)) + "\n")


def _block(entries):
    return (START + "\n## 项目进度（双模型评审工作台自动维护，请勿手动修改此段）\n\n"
            "开始工作前先阅读下面的进度，延续已有决定，避免重复已完成的工作；与当前文件冲突时以文件为准。"
            f"完整记录见 `{DIR}/{READABLE}`。\n\n" + compact(entries) + "\n" + END)


def _replace_block(text, block):
    if START in text and END in text and text.index(START) < text.index(END):
        before, rest = text.split(START, 1)
        after = rest.split(END, 1)[1]
        return before + block + after
    return (text.rstrip("\n") + "\n\n" if text.strip() else "") + block + "\n"


def refresh_outputs(project, entries=None):
    """Regenerate 进度记录.md and the managed blocks that both tools load at session start."""
    entries = load(project) if entries is None else entries
    root = Path(project)
    _write(folder(project) / READABLE, render_full(entries))
    block = _block(entries)
    targets = [root / "AGENTS.md"] + [p for p in (root / "CLAUDE.md", root / ".claude" / "CLAUDE.md") if p.is_file()]
    for path in targets:
        try:
            raw = path.read_bytes() if path.is_file() else b""
            text = raw.decode("utf-8-sig")
        except (OSError, UnicodeError):
            continue  # Never rewrite an instruction file we cannot read exactly.
        crlf = "\r\n" in text
        updated = _replace_block(text.replace("\r\n", "\n"), block)
        if crlf:
            updated = updated.replace("\n", "\r\n")
        if raw.startswith(b"\xef\xbb\xbf"):
            updated = "﻿" + updated
        if updated != text and updated.encode("utf-8") != raw:
            staging = path.with_name(path.name + ".workbench.tmp")
            staging.write_bytes(updated.encode("utf-8"))
            os.replace(staging, path)


def prompt_text(entries, exclude=None):
    if not [e for e in entries if e.get("id") != exclude]:
        return ""
    return compact(entries, limit=PROMPT_LIMIT, exclude=exclude, size=600)


# ---- Verbatim transcripts -------------------------------------------------------------------------

def transcript_path(key):
    return f"{DIR}/{TRANSCRIPTS}/{key}.jsonl"


def write_transcript(project, key, meta, messages):
    """The full original messages of one session in the unified format, one JSON object per line."""
    lines = [json.dumps({"meta": meta}, ensure_ascii=False)]
    lines += [json.dumps(m, ensure_ascii=False) for m in messages]
    _write(Path(project) / transcript_path(key), "\n".join(lines) + "\n")


def native_key(desc, path):
    return desc["provider"] + "-" + Path(path).stem


# ---- Native session sync --------------------------------------------------------------------------

def _state(project):
    try:
        return json.loads((folder(project) / STATE).read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return {}


def sync_native(project):
    """Convert new or changed Claude Code / Codex sessions of this project into unified entries."""
    from . import project_context as pc
    if not enabled(project):
        return 0
    root = pc._project(project)
    seen = _state(project).get("sessions", {})
    found = []
    for desc, path in pc._catalog(root):
        if seen.get(desc["id"]) == desc["updated_at"]:
            continue
        try:
            turns = pc.full_turns(path, desc["provider"], pc._key(desc["project"]))
        except (OSError, ValueError, RuntimeError):
            continue
        entry = entry_from_session(desc, turns)
        if entry:
            from . import transcripts
            key = native_key(desc, path)
            write_transcript(project, key, {"source": desc["provider"], "title": desc.get("title"),
                                            "client": desc.get("client"), "where": desc.get("relative_project")},
                             transcripts.native(desc, turns))
            entry["transcript"] = transcript_path(key)
            found.append(entry)
        seen[desc["id"]] = desc["updated_at"]
    with _locked(project):
        entries = load(project)
        ids = {e["id"] for e in found}
        entries = [e for e in entries if e["id"] not in ids] + found
        if found:
            _save_entries(project, entries)
        refresh_outputs(project, entries)
        state = _state(project)
        state.update(sessions=seen, synced_at=now())
        _write(folder(project) / STATE, json.dumps(state, ensure_ascii=False, indent=1))
    return len(found)


# ---- Enabling and hooks ---------------------------------------------------------------------------

def enable(project, entries, hook):
    """Create the journal from existing workbench entries, import native sessions, install hooks."""
    root = Path(project)
    folder(root).mkdir(exist_ok=True)
    with _locked(root):
        existing = {e["id"]: e for e in load(root)}
        for entry in entries:
            if entry:
                existing[entry["id"]] = entry
        _save_entries(root, list(existing.values()))
        (folder(root) / ".gitignore").write_text(".lock\n*.tmp\n", encoding="utf-8")
    imported = sync_native(root)
    hooks = install_hooks(root, hook)
    return {"imported": imported, "hooks": hooks}


def _json_file(path):
    if not path.is_file():
        return {}
    data = json.loads(path.read_text(encoding="utf-8-sig"))
    if not isinstance(data, dict):
        raise ValueError(f"{path} 不是 JSON 对象。")
    return data


def _ours(entry):
    return "--sync-memory" in json.dumps(entry, ensure_ascii=False)


def install_hooks(project, hook):
    """hook = {"command": exe, "args": [...]}; adds one Stop hook per tool, replacing earlier copies of ours."""
    root = Path(project)
    report = {}
    quoted = " ".join(f'"{part}"' for part in [hook["command"], *hook["args"]])
    targets = {
        "claude": (root / ".claude" / "settings.local.json",
                   {"type": "command", "command": hook["command"], "args": hook["args"], "timeout": 120}),
        "codex": (root / ".codex" / "hooks.json", {"type": "command", "command": quoted, "timeout": 120}),
    }
    for name, (path, command) in targets.items():
        try:
            data = _json_file(path)
            hooks = data.setdefault("hooks", {})
            if not isinstance(hooks, dict):
                raise ValueError("hooks 字段格式不对。")
            groups = [g for g in hooks.get("Stop", []) if not _ours(g)]
            groups.append({"hooks": [command]})
            hooks["Stop"] = groups
            _write(path, json.dumps(data, ensure_ascii=False, indent=2) + "\n")
            report[name] = "installed"
        except (OSError, ValueError) as error:
            report[name] = "failed: " + str(error)[:200]
    return report


def status(project):
    root = Path(project)
    if not enabled(root):
        return {"enabled": False}
    state = _state(root)
    def has_hook(path):
        try:
            return any(_ours(g) for g in _json_file(path).get("hooks", {}).get("Stop", []))
        except (OSError, ValueError, AttributeError):
            return False
    return {"enabled": True, "entries": len(load(root)), "synced_at": state.get("synced_at"),
            "file": str(folder(root) / READABLE),
            "claude_hook": has_hook(root / ".claude" / "settings.local.json"),
            "codex_hook": has_hook(root / ".codex" / "hooks.json")}
