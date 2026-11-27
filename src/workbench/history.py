"""Run-scoped communication journal and evidence-preserving transcript import."""
from datetime import datetime, timezone
from functools import lru_cache
import json
import os
from pathlib import Path
import re
import shlex
import uuid

from .roles import STAGES, CLIENTS


def now():
    return datetime.now(timezone.utc).isoformat(timespec="microseconds")


_PRIVATE = re.compile(r"^(?:lease|authorization|proxy.authorization|(?:api|account)[_-]?key|access[_-]?token|refresh[_-]?token|token|password|secret|signature|thinking|redacted_thinking|reasoning_content)$", re.I)
_BEARER = re.compile(r"\b(?:Bearer|Basic)\s+[\w.~/+=-]+|\b(?:sk-(?:ant-)?|gh[pousr]_)[A-Za-z0-9_-]{12,}", re.I)
_ASSIGNMENT = re.compile(r"""(?i)(["']?(?:api[_-]?key|access[_-]?token|refresh[_-]?token|lease|password|authorization|secret|token)["']?\s*[:=]\s*)(?:"(?:\\.|[^"\\])*"|'(?:\\.|[^'\\])*'|[^\s"',;}]+)""")
_PEM_KEY = re.compile(r"-----BEGIN ([A-Z0-9 ]*PRIVATE KEY)-----.*?(?:-----END \1-----|\Z)", re.S)


def _clean(value):
    if isinstance(value, dict):
        return {key: _clean(item) for key, item in value.items() if not _PRIVATE.fullmatch(key)}
    if isinstance(value, list):
        return [_clean(item) for item in value]
    if isinstance(value, str):
        value = _PEM_KEY.sub("[已隐藏]", value)
        return _ASSIGNMENT.sub(r"\1[已隐藏]", _BEARER.sub("[已隐藏]", value))
    return value


def display(value):
    value = _clean(value)
    return value if isinstance(value, str) else json.dumps(value, ensure_ascii=False, indent=2)


def _limited_output(value):
    text = display(value)
    if len(text) <= 16000:
        return text
    return f"{text[:16000]}\n…（已截断，共 {len(text)} 字符）"


def _project_path(run, value):
    if not isinstance(value, str) or not value.strip():
        return None
    try:
        root = Path(run["project"]).resolve()
        path = (root / value).resolve()
        return path if path.is_relative_to(root) else None
    except (ValueError, OSError, RuntimeError):
        return None


def _approved_file(run, value):
    path = _project_path(run, value)
    if path is None:
        return False
    relative = path.relative_to(Path(run["project"]).resolve())
    private = {".claude", ".codex", ".ssh", ".git", ".aws", "credentials.json", "auth.json", "id_rsa"}
    if any(part.lower() in private or part.lower().startswith(".env") for part in relative.parts):
        return False
    return any(_project_path(run, name) == path for name in [*(run.get("paths") or []), *(run.get("sources") or [])])


def _public_command(run, command):
    if not isinstance(command, str):
        return False
    # The CLI often renders a simple invocation with an outer PowerShell process.
    if re.search(r"[;&|<>`$()\r\n]", command):
        return False
    shell = r'(?:"[a-z]:[\\/][^"]*[\\/](?:powershell|pwsh)\.exe"|(?:[a-z]:[\\/][^\s"]*[\\/])?(?:powershell|pwsh)(?:\.exe)?)'
    wrapper = re.fullmatch(shell + r"\s+(?:-NoProfile\s+)?-Command\s+(.+)", command, re.I)
    script = (wrapper.group(1).strip().strip('"') if wrapper else command.strip())
    if re.fullmatch(r"(?:python(?:3|\.exe)?\s+(?:-B\s+)?-m\s+(?:pytest|unittest)|pytest)(?:\s+(?:-q|-v|-x|--quiet|discover))*",
                    script, re.I):
        return True
    try:
        args = [arg.strip('"\'') for arg in shlex.split(script, posix=False)]
    except ValueError:
        return False
    if not args:
        return False
    if args[0].casefold() in ("cat", "type", "get-content"):
        files = [arg for arg in args[1:] if arg.casefold() not in ("-raw", "-literalpath", "-path")]
        return bool(files) and all(_approved_file(run, name) for name in files)
    return False


def codex_tool(run, item, result):
    """Only capture public execution fields. Arbitrary commands can read unrelated files or environment."""
    out = {key: item[key] for key in ("type", "id", "status", "exit_code") if key in item}
    tool = item["type"]
    project_mode = run.get("scope") == "project"
    if tool == "command_execution" and isinstance(item.get("command"), str) and (
            project_mode or _public_command(run, item.get("command"))):
        # Project-mode authors work in the user's own folder; the user follows what they run.
        out["command"] = item["command"][:600] if project_mode else item["command"]
        if result and "aggregated_output" in item:
            out["output"] = _limited_output(item["aggregated_output"])[:4000 if project_mode else None]
    elif tool == "file_change":
        out["changes"] = [{"path": change["path"], "kind": change.get("kind")} for change in item.get("changes") or []
                          if isinstance(change, dict) and (project_mode and isinstance(change.get("path"), str)
                                                           or _approved_file(run, change.get("path")))]
    elif tool == "web_search" and isinstance(item.get("query"), str):
        out["query"] = item["query"]
    else:
        if tool == "mcp_tool_call":
            for key in ("server", "tool"):
                if isinstance(item.get(key), str) and re.fullmatch(r"[\w.-]{1,100}", item[key]):
                    out[key] = item[key]
        out["说明"] = "仅保留调用元数据，未收录无法绑定到本任务的参数或输出。"
    return out


def initialize(db):
    db.execute("""CREATE TABLE IF NOT EXISTS communication_events
        (run_id TEXT NOT NULL, event_id TEXT NOT NULL, sort_time TEXT NOT NULL, entry TEXT NOT NULL,
         PRIMARY KEY (run_id, event_id))""")


def _sort_time(timestamp):
    try:
        return datetime.fromisoformat(timestamp).astimezone(timezone.utc).isoformat(timespec="microseconds")
    except (ValueError, TypeError, OverflowError):
        return ""


def record(db, run, sender, recipient, kind, title, body, *, source="live", key=None,
           time=None, hint=None, round=None, revision=None):
    if source == "live":
        time = time or now()
        round = run.get("round") if round is None else round
        revision = revision or run.get("revision")
    entry = dict(id=key or uuid.uuid4().hex, time=time, sender=sender, recipient=recipient,
                 kind=kind, title=title, body=display(body), round=round, revision=revision, source=source)
    db.execute("INSERT OR IGNORE INTO communication_events VALUES (?, ?, ?, ?)",
               (run["id"], entry["id"], _sort_time(time or hint), json.dumps(entry, ensure_ascii=True)))


def task_input(run):
    return {key: run.get(key) for key in ("task", "criteria", "paths", "sources", "model", "effort", "checks")}


def recorded_assignment(item):
    """Use the provider recorded at dispatch; older records used fixed GPT/Opus roles."""
    stage = item.get("stage")
    if stage not in STAGES:
        if item.get("role") in ("Opus", "reviewer"):
            stage = "review"
        else:
            stage = "revise" if (item.get("round") or 0) > 0 else "draft"
    provider = item.get("provider")
    if provider not in CLIENTS:
        provider = "claude" if stage == "review" else "codex"
    return provider, stage


def backfill(db, run):
    """Recover only stored facts, while keeping original timestamps and unknowns distinct."""
    def archived(*fields, **metadata):
        record(db, run, *fields, source="archive", **metadata)
    archived("user", "workbench", "task", "原始任务与验收要求", task_input(run),
             key="task", time=run["created"])
    versions = {}
    for revision, round_no, summary, timestamp, files in db.execute(
            "SELECT revision,round,summary,time,files FROM versions WHERE run_id=? ORDER BY rowid", (run["id"],)):
        versions[revision] = timestamp
        if round_no >= 0:
            saved = json.loads(files)
            archived("workbench", "user", "draft", "已保存的稿件版本",
                     {"summary": summary, "files": {path: saved.get(path) for path in run["paths"]}},
                     key=f"version:{revision}", time=timestamp, round=round_no, revision=revision)
    for attempt in run.get("attempts", []):
        source = db.execute("SELECT files FROM versions WHERE run_id=? AND revision=?",
                            (run["id"], attempt.get("revision"))).fetchone()
        inputs = {"attempt": attempt, **task_input(run)}
        if source:
            inputs["baseline"] = json.loads(source[0])
        provider, stage = recorded_assignment(attempt)
        archived("workbench", provider, "attempt", f"{CLIENTS[provider]} {STAGES[stage]}调用与输入材料", inputs, key=f"attempt:{attempt['id']}",
                 time=attempt.get("started"), round=attempt.get("round"), revision=attempt.get("revision"))
    review_times = iter(item.get("time") for item in run.get("history", [])
                        if item.get("message") == "已接收对应版本的桌面评审，完成逐项裁决。")
    for i, receipt in enumerate(run.get("receipts", [])):
        meta = dict(round=receipt.get("round"), revision=receipt.get("revision"),
                    hint=versions.get(receipt.get("revision"), run["updated"]))
        provider, stage = recorded_assignment(receipt)
        if stage != "review":
            archived(provider, "workbench", "receipt", f"{CLIENTS[provider]} {STAGES[stage]}回执", receipt, key=f"receipt:{i}", **meta)
        else:
            # A lifecycle timestamp can position a receipt without claiming it was its send time.
            meta["hint"] = next(review_times, None) or run["updated"]
            report = {k: receipt[k] for k in ("coverage", "findings") if k in receipt}
            archived(provider, "workbench", "review", f"已保存的 {CLIENTS[provider]} 评审报告", report, key=f"receipt:{i}", **meta)
            if receipt.get("evaluation"):
                archived("workbench", "user", "decision", "宿主逐项裁决", receipt["evaluation"],
                         key=f"decision:{i}", **meta)
    op = run.get("operation") or {}
    if isinstance(op.get("response"), dict):
        provider, _ = recorded_assignment(op)
        archived(provider, "workbench", "proposal", "保存的作者提案", op["response"], key="last-proposal",
                 hint=versions.get(run["revision"], run["updated"]), round=run["round"], revision=run["revision"])
    if run.get("pending_review"):
        provider = (run.get("stage_role") or {}).get("provider", "claude")
        archived(provider, "workbench", "review", "已收到待裁决报告", run["pending_review"], key="pending-review",
                 hint=run["updated"], round=run["round"], revision=run.get("pending_revision"))


def valid_session(sid):
    try:
        return isinstance(sid, str) and str(uuid.UUID(sid)) == sid.lower()
    except ValueError:
        return False


def _project_directory(project):
    root = Path(os.environ.get("CLAUDE_CONFIG_DIR") or (Path.home() / ".claude")) / "projects"
    return root / re.sub(r"[^A-Za-z0-9]", "-", str(project))


def _ordinary(path):
    try:
        return path.is_file() and path.resolve(strict=True) == path.absolute() and path.stat().st_nlink == 1
    except (OSError, RuntimeError):
        return False


def claude_transcript(project, session_id):
    if valid_session(session_id):
        path = _project_directory(project) / f"{session_id}.jsonl"
        if _ordinary(path):
            return path
    return None


def _command(content):
    if isinstance(content, list):
        content = "\n".join(b.get("text", "") for b in content if isinstance(b, dict) and b.get("type") == "text")
    if not isinstance(content, str):
        return None
    direct = re.fullmatch(r"\s*/review:(?:run|author)\s+([\w-]+)\s*", content)
    tagged = re.search(r"<command-name>/review:(?:run|author)</command-name>\s*<command-args>\s*([\w-]+)\s*</command-args>", content)
    match = direct or (tagged if content.startswith("<command-") else None)
    return match.group(1) if match else None


CLAIM = "mcp__plugin_review_workbench__claim_review"
SUBMIT = "mcp__plugin_review_workbench__submit_review"
CLAIM_AUTHOR = "mcp__plugin_review_workbench__claim_author"
SUBMIT_AUTHOR = "mcp__plugin_review_workbench__submit_author"
BOUND_TOOLS = {CLAIM, SUBMIT, CLAIM_AUTHOR, SUBMIT_AUTHOR}
CHILD_ROLES = {"review:reviewer": "reviewer", "review:writer": "writer"}


def _blocks(row):
    content = row.get("message", {}).get("content", [])
    return [b for b in content if isinstance(b, dict)] if isinstance(content, list) else []


def _rows(path, sid, project, needle=None):
    """Don't load unrelated sessions or API request blobs into history."""
    with path.open("rb") as stream:
        for i, line in enumerate(stream):
            if (needle and needle not in line) or b'"cwd"' not in line:
                continue
            try:
                row = json.loads(line)
            except (ValueError, UnicodeError, RecursionError):
                continue
            if (isinstance(row, dict) and row.get("type") in ("user", "assistant")
                    and row.get("sessionId") == sid and isinstance(row.get("cwd"), str)
                    and os.path.normcase(os.path.normpath(row["cwd"])) == os.path.normcase(os.path.normpath(project))
                    and isinstance(row.get("message"), dict)):
                row["_index"] = i
                yield row


def _links(row, rid):
    if row["type"] == "user":
        return not row.get("isMeta") and _command(row["message"].get("content")) == rid
    return any(b.get("type") == "tool_use" and b.get("name") in BOUND_TOOLS
               and isinstance(b.get("input"), dict) and b["input"].get("run_id") == rid for b in _blocks(row))


@lru_cache(maxsize=256)
def _matched(path, mtime, size, project, rid):
    return any(_links(row, rid) for row in _rows(path, path.stem, project, rid.encode("utf8")))


def session_ids(run):
    directory = _project_directory(run["project"])
    found = []
    try:
        # A desktop may reopen an old run in a different Code session, including the same project.
        for path in directory.glob("*.jsonl"):
            if not valid_session(path.stem) or not _ordinary(path):
                continue
            stat = path.stat()
            if path.stem in (run.get("claude_session_ids") or []) or _matched(
                    path, stat.st_mtime_ns, stat.st_size, run["project"], run["id"]):
                found.append(path.stem)
    except (OSError, RuntimeError):
        pass
    return sorted(found)


def _public_row(row):
    # Retain attribution/usage for the monitor, and only typed visible blocks for communication.
    keys = ("type", "uuid", "timestamp", "sessionId", "agentId", "effort", "perTurnEffort", "entrypoint", "_index")
    out = {k: row[k] for k in keys if k in row}
    message = row["message"]
    out["message"] = {k: message[k] for k in ("id", "role", "model", "usage", "stop_reason") if k in message}
    content = message.get("content")
    out["message"]["content"] = (
        [{k: b[k] for k in ("type", "text", "id", "name", "input", "tool_use_id", "content") if k in b}
         for b in _blocks(row) if b.get("type") in ("text", "tool_use", "tool_result")]
        if isinstance(content, list) else content)
    return out


@lru_cache(maxsize=32)
def _scoped(path, mtime, size, sid, project, rid, child_prompt):
    active = False
    rows, agents, delegated, owned = [], {}, {}, set()
    for row in _rows(path, sid, project):
        if row.get("isMeta"):
            continue
        content = row["message"].get("content")
        blocks = _blocks(row)
        if row["type"] == "user" and not any(b.get("type") == "tool_result" for b in blocks):
            # The start of another human turn ends this scope even in the same project and session.
            active = (_command(content) == rid or (child_prompt is not None and not rows and
                      isinstance(content, str) and (content == child_prompt or rid in content)))
        if row["type"] == "assistant":
            calls = [b for b in blocks if b.get("type") == "tool_use" and b.get("name") in BOUND_TOOLS]
            matching = []
            if calls:
                matching = [b for b in calls if isinstance(b.get("input"), dict) and b["input"].get("run_id") == rid]
                previously_active = active
                active = bool(matching) and len(matching) == len(calls)
                if not active:
                    row["message"].pop("usage", None)
                if not previously_active or not active:
                    # Parallel calls concerning different runs do not establish a single conversational scope.
                    blocks = matching
                    row["message"]["content"] = blocks
            for block in blocks:
                if block.get("type") == "tool_use" and isinstance(block.get("id"), str) and (active or block in matching):
                    owned.add(block.get("id"))
                if active and block.get("type") == "tool_use" and block.get("name") == "Agent":
                    arg = block.get("input")
                    role = CHILD_ROLES.get(str(arg.get("subagent_type", "")).lower()) if isinstance(arg, dict) else None
                    if role:
                        delegated[block.get("id")] = (role, arg.get("prompt", ""))
        elif any(b.get("type") == "tool_result" for b in blocks):
            blocks = [b for b in blocks if b.get("type") == "tool_result" and b.get("tool_use_id") in owned]
            row["message"]["content"] = blocks
        if not active and not (blocks and any(b.get("id") in owned or b.get("tool_use_id") in owned for b in blocks)):
            continue
        for b in blocks:
            if b.get("type") == "tool_result" and b.get("tool_use_id") in delegated:
                result = row.get("toolUseResult")
                agent = result.get("agentId") if isinstance(result, dict) else None
                if isinstance(agent, str) and re.fullmatch(r"[A-Za-z0-9_-]{1,128}", agent):
                    agents[agent] = delegated[b["tool_use_id"]]
        rows.append(_public_row(row))
    return rows, agents


def _scoped_sources(run):
    for sid in session_ids(run):
        path = claude_transcript(run["project"], sid)
        if path is None:
            continue
        try:
            stat = path.stat()
            rows, agents = _scoped(path, stat.st_mtime_ns, stat.st_size, sid, run["project"], run["id"], None)
            yield "session", (str(path), stat.st_mtime_ns, stat.st_size), rows
            for agent, (role, prompt) in agents.items():
                child = path.with_suffix("") / "subagents" / f"agent-{agent}.jsonl"
                if _ordinary(child):
                    stat = child.stat()
                    child_rows, _ = _scoped(child, stat.st_mtime_ns, stat.st_size, sid, run["project"], run["id"], prompt)
                    yield role, (str(child), stat.st_mtime_ns, stat.st_size), child_rows
        except (OSError, RuntimeError):
            continue


def claude_rows(run):
    """Only explicit run segments and workbench subagents delegated in those segments."""
    for role, _, rows in _scoped_sources(run):
        for row in rows:
            yield role, row


def _tool_text(content):
    if isinstance(content, list):
        parts = []
        for block in content:
            if isinstance(block, dict) and block.get("type") == "text":
                parts.append(str(block.get("text", "")))
            elif isinstance(block, dict) and block.get("type") == "tool_reference" and isinstance(block.get("tool_name"), str):
                parts.append(block["tool_name"])
        content = "\n".join(parts)
    if isinstance(content, str):
        try:
            return json.loads(content)
        except (ValueError, RecursionError):
            return content
    return ""


FILE_TOOLS = {"Read", "Grep", "Glob"}


def _file_args(run, name, args):
    if not isinstance(args, dict):
        return None
    if name == "Read":
        if not _approved_file(run, args.get("file_path")):
            return None
        keys = ("file_path", "offset", "limit", "pages")
    else:
        scope = _project_path(run, args.get("path") or ".")
        selected = [_project_path(run, path) for path in [*(run.get("paths") or []), *(run.get("sources") or [])]]
        if scope is None or not any(path and path.is_relative_to(scope) for path in selected):
            return None
        keys = ("path", "pattern", "glob", "type", "output_mode", "head_limit", "offset")
    return {key: args[key] for key in keys if key in args}


def _file_result(run, name, args, content):
    raw = _tool_text(content)
    if name == "Read" or _approved_file(run, args.get("path")):
        return _limited_output(raw)
    # A directory search can match unrelated files. Keep only lines attributable to selected files.
    text = raw if isinstance(raw, str) else ""
    if text.strip().casefold() in ("no files found", "no matches found"):
        return text
    spellings = set()
    for relative in [*(run.get("paths") or []), *(run.get("sources") or [])]:
        if _approved_file(run, relative):
            absolute = _project_path(run, relative)
            for spelling in (relative, "./" + relative, str(absolute)):
                spellings.add(os.path.normcase(spelling).replace("\\", "/"))
    lines = []
    for line in text.splitlines():
        value = os.path.normcase(line).replace("\\", "/")
        if value in spellings or (name == "Grep" and any(value.startswith(path + ":") or
                                                          value.startswith(path + "-") for path in spellings)):
            lines.append(line)
    return _limited_output("\n".join(lines)) if lines else "没有可归属于本任务选定文件的结果。"


def _import_transcript(db, run, rows):
    tools = {}
    visible_tools = BOUND_TOOLS | {"Agent", "SubagentHandback", "mcp__ccd_turn__wrap_up",
                     "mcp__ccd_turn__update_plan", "ToolSearch"}
    for role, row in rows:
        context = (row.get("sessionId"), role, row.get("agentId"))
        content = row["message"].get("content")
        blocks = [{"type": "text", "text": content}] if isinstance(content, str) else _blocks(row)
        for i, block in enumerate(blocks):
            kind = block.get("type")
            sender, recipient = "claude", "user"
            if kind == "text" and row["type"] == "user":
                sender, recipient = ("user", "claude") if role == "session" else ("claude", "claude")
                title = {"session":"Claude 会话指令", "reviewer":"独立审稿任务", "writer":"Claude 写作任务"}[role]
                body = block.get("text")
            elif kind == "text":
                title = {"session":"Claude 桌面回复", "reviewer":"独立审稿回复", "writer":"Claude 写作回复"}[role]
                body = block.get("text")
                if role != "session":
                    recipient = "claude"
            elif kind == "tool_use" and block.get("name") in visible_tools | FILE_TOOLS:
                name = block["name"]
                args = block.get("input")
                if name in FILE_TOOLS:
                    args = _file_args(run, name, args)
                    if args is None:
                        continue
                tools[(*context, block.get("id"))] = (name, args)
                title, body = f"Claude 调用 {name}", args
                recipient = "workbench" if name in BOUND_TOOLS else "claude"
            elif kind == "tool_result":
                tool = tools.get((*context, block.get("tool_use_id")))
                if tool is None:
                    continue
                name, args = tool
                sender, recipient = ("workbench", "claude") if name in BOUND_TOOLS else ("claude", "claude")
                title = f"{name} 返回"
                body = (_file_result(run, name, args, block.get("content")) if name in FILE_TOOLS
                        else _tool_text(block.get("content")))
            else:
                continue
            if body in (None, ""):
                continue
            row_id = row.get("uuid") or row["_index"]
            key = f"claude:{row['sessionId']}:{role}:{row.get('agentId', '')}:{row_id}:{i}"
            data = body if isinstance(body, dict) else {}
            record(db, run, sender, recipient, kind, title, body, key=key, source="transcript",
                   time=row.get("timestamp"), hint=run["updated"], round=data.get("round"), revision=data.get("revision"))


def refresh(db, run, cache=None):
    sources = list(_scoped_sources(run))
    signature = tuple(stamp for _, stamp, _ in sources)
    if cache is None or cache.get(run["id"]) != signature:
        rows = ((role, row) for role, _, items in sources for row in items)
        with db:
            _import_transcript(db, run, rows)
        if cache is not None:
            cache[run["id"]] = signature


def view(db, run, cache=None, *, sync_desktop=True):
    if sync_desktop:
        refresh(db, run, cache)
    entries = [(sort, json.loads(entry)) for sort, entry in db.execute(
        "SELECT sort_time,entry FROM communication_events WHERE run_id=? ORDER BY rowid", (run["id"],))]
    legacy_count = run.get("legacy_status_count", len(run.get("history", [])) if run.get("legacy_history") else 0)
    for i, item in enumerate(run.get("history", [])):
        entries.append((_sort_time(item.get("time")), {
            "id": f"status:{i}", "time": item.get("time"), "sender": "workbench", "recipient": "user",
            "kind": "status", "title": "运行状态", "body": display(item.get("message", "")), "round": None,
            "revision": None, "source": "archive" if i < legacy_count else "live"}))
    entries.sort(key=lambda pair: pair[0])
    messages = [event for _, event in entries]
    notes = []
    if run.get("legacy_history"):
        notes.append("旧版未保存 Codex 原始提示词和完整消息流。已按留存的调用、提案、版本及回执回填，缺失时间保留为空。")
    if run.get("claude_transport") != "cli" and any(e["sender"] == "claude" and e["kind"] in ("review", "receipt", "proposal") for e in messages) and not any(e["source"] == "transcript" for e in messages):
        notes.append("未找到与本任务明确关联的 Claude 会话原文，现有交接与评审记录已列出。")
    return {"timeline": messages, "timeline_notes": notes}
