"""Read a bounded, project-scoped handover from existing files and local AI transcripts."""

import codecs
from collections import deque
from datetime import datetime, timezone
from functools import lru_cache
import hashlib
import json
import os
from pathlib import Path
import re
import sqlite3
import stat


_SKIP_DIRS = {"node_modules", "vendor", "site-packages", "__pycache__", "build", "dist", "venv",
              "target", "coverage", "release", "bin", "obj", "out", "__pypackages__"}
_NOTE_STEMS = ("readme", "handoff", "handover", "todo", "progress", "roadmap", "development",
               "changelog", "claude", "agents", "开发记录", "项目说明", "交接", "开发进度", "待办")
_CODE = {".py", ".ts", ".tsx", ".js", ".jsx", ".vue", ".go", ".rs", ".c", ".cpp", ".h",
         ".cs", ".m", ".ino", ".java", ".kt", ".swift", ".rb", ".sh", ".toml", ".yaml", ".yml"}
_SENSITIVE_NAME = re.compile(r"(credential|secret|private[-_]?key|api[-_]?key|password|token|"
                             r"(^|[._-])(auth|oauth|cookies?|keyring)([._-]|$))", re.I)
_SENSITIVE_LINE = re.compile(
    r"""(?ix)(?:\b(?:[\w.-]*[_-])?(?:api[_-]?key|auth[_-]?token|access[_-]?token|
       refresh[_-]?token|client[_-]?secret|password|passwd|authorization|secret|token)\b["']?
       \s*[:=]\s*\S+|\b(?:bearer|basic)\s+[A-Za-z0-9+/=_.-]{8,}|://[^/\s:@]+:[^/\s@]+@|
       \b(?:sk-(?:ant-)?[\w-]{10,}|gh[pousr]_[\w]{12,}|github_pat_[\w]{12,}|AKIA[A-Z0-9]{16}|
       eyJ[\w-]{8,}\.[\w-]+\.[\w-]+))""")
_WRAPPER = re.compile(r"</?(?:system-reminder|environment_context|permissions instructions|"
                      r"external_codex_apps[^ >]*|subagent_notification|INSTRUCTIONS|local-command[^ >]*|"
                      r"command-name|task-notification)\b", re.I)
_HEAD = 512 * 1024
_TAIL = 8 * 1024 * 1024
_MAX_SESSIONS = 96


def _plain_path(path):
    value = os.fspath(path)
    if value.startswith("\\\\?\\UNC\\"):
        return "\\\\" + value[8:]
    return value.removeprefix("\\\\?\\")


def _key(path):
    if not isinstance(path, (str, os.PathLike)):
        return ""
    raw = _plain_path(path)
    return os.path.normcase(os.path.normpath(raw)) if os.path.isabs(raw) else ""


def _inside(cwd, root_key):
    key = _key(cwd)
    return bool(key) and (key == root_key or key.startswith(root_key.rstrip(os.sep) + os.sep))


def _eligible_scope(folder, root):
    return not any(part.startswith(".") or part.casefold() in _SKIP_DIRS or _SENSITIVE_NAME.search(part)
                   for part in folder.relative_to(root).parts)


def _safe_file(base, path):
    """Accept only a regular, non-linked local file under the trusted source directory."""
    try:
        base = Path(_plain_path(base)).absolute()
        path = Path(_plain_path(path)).absolute()
        parts = path.relative_to(base).parts
        if not parts or ".." in parts:
            return False
        for parent in (base, *[base.joinpath(*parts[:i]) for i in range(1, len(parts) + 1)]):
            info = parent.lstat()
            if stat.S_ISLNK(info.st_mode) or getattr(info, "st_file_attributes", 0) & stat.FILE_ATTRIBUTE_REPARSE_POINT:
                return False
        return stat.S_ISREG(info.st_mode) and info.st_nlink == 1
    except (OSError, ValueError):
        return False


def _clean(text):
    if not isinstance(text, str):
        return ""
    # Drop whole PEM material, including an unterminated block at the excerpt boundary.
    text = re.sub(r"-----BEGIN [^-\n]*PRIVATE KEY-----.*?(?:-----END [^-\n]*PRIVATE KEY-----|\Z)",
                  "[已隐藏凭据]", text, flags=re.S)
    text = "\n".join("[已隐藏凭据]" if _SENSITIVE_LINE.search(line) else line for line in text.splitlines())
    return "".join(c for c in text if c in "\t\n" or (ord(c) >= 32 and not 0xd800 <= ord(c) <= 0xdfff)).strip()


def _limited(text, limit):
    if len(text) <= limit:
        return text
    return text[:limit // 2].rstrip() + "\n…\n" + text[-(limit // 2 - 3):].lstrip()


def _note(name):
    path = Path(name)
    return path.suffix.lower() in {".md", ".txt", ".rst"} and any(
        path.stem.lower().startswith(prefix) for prefix in _NOTE_STEMS)


def _focus_tokens(focus):
    tokens = list(dict.fromkeys(re.findall(r"[a-z0-9]{2,}", focus.casefold())))[:64]
    for term in re.findall(r"[\u3400-\u9fff]{2,}", focus):
        if len(tokens) >= 96:
            break
        tokens.append(term)
        tokens.extend(term[i:i + 2] for i in range(min(len(term) - 1, 96 - len(tokens))))
    return frozenset(tokens)


def _symbols(focus):
    identifiers = re.findall(r"\b[A-Za-z_]\w{2,64}(?=\s*\()", focus)
    for word in re.findall(r"\b[A-Za-z_]\w{3,64}\b", focus):
        if "_" in word or re.search(r"[a-z][A-Z]", word):
            identifiers.append(word)
    return list(dict.fromkeys(w.casefold() for w in identifiers))[:10]


def _relevance(name, tokens):
    path = Path(name)
    stem = path.stem.casefold()
    name = name.casefold()
    return sum(3 if word in stem else 1 for word in tokens if word in name)


def _explicit_files(root, focus, allowed=None):
    # Resolve named files even when they fell outside the directory preview's depth/count limits.
    quoted = re.findall(r'''["'\x60]([^"'\x60\r\n]{1,450})["'\x60]''', focus)
    unquoted = re.findall(r"[\w./\\-]+\.[A-Za-z][A-Za-z0-9]{0,7}(?=\W|$)", focus)
    result = []
    for name in (quoted + unquoted)[:40]:
        path = Path(name.replace("\\", "/"))
        if path.is_absolute():
            try:
                path = path.relative_to(root)
            except ValueError:
                continue
        if (not path.parts or any(part.startswith(".") or part.casefold() in _SKIP_DIRS
                                  or _SENSITIVE_NAME.search(part) or ":" in part for part in path.parts)
                or not _text_candidate(path.as_posix())):
            continue
        target = root / path
        if allowed is not None and not any(target.is_relative_to(folder) for folder in allowed):
            continue
        if _safe_file(root, target) and path.as_posix() not in result:
            result.append(path.as_posix())
    return result[:12]


def _text_candidate(name):
    path = Path(name)
    return (path.suffix.lower() in _CODE | {".md", ".txt", ".rst", ".csv"}
            or path.name in {"package.json", "tsconfig.json"})


def _spread(names):
    # Give distinct areas a place in the preview even if one contains hundreds of labelled assets.
    groups = {}
    for name in names:
        parts = Path(name).parts
        key = "." if len(parts) == 1 else "/".join(parts[:2]) if parts[0] == "packages" else parts[0]
        groups.setdefault(key, deque()).append(name)
    while groups:
        for key, group in list(groups.items()):
            yield group.popleft()
            if not group:
                del groups[key]


def _inventory(root, focus=""):
    tokens = _focus_tokens(focus)
    explicit = _explicit_files(root, focus)
    queue = deque([(root, 0)])
    files = []
    has_files = truncated = False
    seen_entries = 0
    while queue and seen_entries < 6500:
        directory, depth = queue.popleft()
        children = []
        try:
            with os.scandir(directory) as items:
                for local_count, item in enumerate(items):
                    seen_entries += 1
                    if seen_entries > 6500 or (depth and local_count > 320):
                        truncated = True
                        break
                    if (item.name.startswith(".") or item.name.lower() in _SKIP_DIRS
                            or _SENSITIVE_NAME.search(item.name)):
                        continue
                    info = item.stat(follow_symlinks=False)
                    if stat.S_ISLNK(info.st_mode) or getattr(info, "st_file_attributes", 0) & stat.FILE_ATTRIBUTE_REPARSE_POINT:
                        continue
                    p = Path(item.path)
                    if stat.S_ISDIR(info.st_mode):
                        if depth < 4:
                            children.append(p)
                        else:
                            truncated = True
                        continue
                    if not stat.S_ISREG(info.st_mode):
                        continue
                    has_files = True
                    if (len(item.name) > 160 or _SENSITIVE_NAME.search(item.name) or info.st_nlink > 1
                            or p.suffix.lower() in {".pem", ".key", ".pfx", ".p12", ".kdbx", ".sqlite", ".jsonl"}):
                        continue
                    files.append(p.relative_to(root).as_posix())
        except OSError:
            continue
        children.sort(key=lambda p: (-_relevance(p.name, tokens), p.name.casefold()))
        queue.extend((p, depth + 1) for p in children)
    def rank(name):
        path = Path(name)
        priority = 0 if _note(name) else 1 if path.suffix.lower() in _CODE else 2
        return -_relevance(name, tokens), priority, len(path.parts), name.casefold()
    files.sort(key=rank)
    relevant = [s for s in files if _relevance(s, tokens)]
    important = [s for s in files if _note(s) or Path(s).suffix.lower() in _CODE]
    prioritized = list(dict.fromkeys([*explicit, *list(_spread(relevant))[:35],
                                     *list(_spread(important))[:65], *_spread(files)]))
    return has_files or bool(explicit), prioritized[:100], truncated or len(prioritized) > 100 or bool(queue)


def _read_excerpt(root, name, limit, symbols=()):
    path = root / name
    if not _safe_file(root, path):
        return None
    try:
        with path.open("rb") as stream:
            data = stream.read((64 if symbols else 24) * 1024)
        if b"\0" in data:
            return None
        # A bounded prefix may cut a UTF-8 character midway.
        text = codecs.getincrementaldecoder("utf-8-sig")().decode(data, final=False)
        text = _clean(text)
        if text:
            snippet = _limited(text, limit)
            folded = text.casefold()
            hits = [index for symbol in symbols if (index := folded.find(symbol)) >= 0]
            if hits and len(text) > limit:
                start = max(0, min(min(hits) - limit // 5, len(text) - limit))
                snippet = ("…\n" if start else "") + text[start:start + limit]
                if start + limit < len(text):
                    snippet += "\n…"
            return {"path": name, "text": snippet,
                    "truncated": len(text) > limit or len(data) < path.stat().st_size}
    except (OSError, UnicodeError):
        return None


def _rows(path, start, size):
    # Reading only finite windows avoids materializing a 700 MB Desktop transcript or giant JSONL line.
    with path.open("rb") as stream:
        stream.seek(start)
        data = stream.read(size)
        at_end = not stream.read(1)
    if start:
        first = data.find(b"\n")
        if first == -1:
            return
        data = data[first + 1:]
    if not at_end:
        last = data.rfind(b"\n")
        if last == -1:
            return
        data = data[:last]
    for line in data.splitlines():
        if len(line) > 512 * 1024:
            continue
        try:
            obj = json.loads(line)
            if isinstance(obj, dict):
                yield obj
        except (ValueError, RecursionError, UnicodeError):
            continue


def _blobs(content, kinds):
    if isinstance(content, str):
        return content
    if isinstance(content, list):
        return "\n".join(c["text"] for c in content if isinstance(c, dict)
                         and c.get("type") in kinds and isinstance(c.get("text"), str))
    return ""


# Claude Code marks a user's prompt to the print CLI or desktop/SDK host as "sdk".
CLAUDE_HUMAN_ORIGINS = (None, "human", "user", "sdk")


def _claude_turn(row, key):
    role = row.get("type")
    if (_key(row.get("cwd")) != key or role not in ("user", "assistant") or row.get("isSidechain")
            or row.get("isMeta") or row.get("isCompactSummary") or row.get("isVisibleInTranscriptOnly")):
        return None
    message = row.get("message")
    if not isinstance(message, dict) or message.get("role") != role:
        return None
    if role == "user" and row.get("turnOrigin") not in CLAUDE_HUMAN_ORIGINS:
        return None
    content = message.get("content")
    if role == "user" and isinstance(content, list) and any(
            isinstance(block, dict) and block.get("type") == "tool_result" for block in content):
        return None
    return role, _blobs(content, {"text"}), row.get("timestamp")


def _codex_primary(meta):
    source = meta.get("source")
    return (not isinstance(source, dict) and meta.get("thread_source") in (None, "user")
            and not meta.get("parent_thread_id") and not meta.get("agent_nickname")
            and meta.get("agent_path") in (None, "/root") and not meta.get("forked_from_id"))


def _codex_turns(rows, key, active):
    # Use user-visible UI events when they exist. Older CLI rollouts use user_message/agent_message.
    standard, fallback = [], []
    for row in rows:
        kind, value = row.get("type"), row.get("payload")
        if not isinstance(value, dict):
            continue
        if kind == "turn_context" and "cwd" in value:
            active = _key(value["cwd"]) == key
        if kind == "session_meta":
            active = _key(value.get("cwd")) == key and _codex_primary(value)
        if not active:
            continue
        if kind == "event_msg":
            subtype = value.get("type")
            if subtype in ("user_message", "agent_message"):
                standard.append(("user" if subtype == "user_message" else "assistant",
                                 value.get("message"), row.get("timestamp")))
            elif subtype == "item_completed":
                item = value.get("item")
                if isinstance(item, dict) and item.get("type") in ("UserMessage", "AgentMessage"):
                    standard.append(("user" if item["type"] == "UserMessage" else "assistant",
                                     _blobs(item.get("content"), {"text", "Text"}), row.get("timestamp")))
        elif (kind == "response_item" and value.get("type") == "message"
              and value.get("role") in ("user", "assistant") and value.get("recipient") in (None, "all")
              and value.get("channel") in (None, "final", "commentary")):
            fallback.append((value["role"], _blobs(value.get("content"), {"input_text", "output_text"}),
                             row.get("timestamp")))
    return standard or fallback


def _visible(turn, limit=1500):
    if not turn:
        return None
    role, raw, timestamp = turn
    if not isinstance(raw, str) or _WRAPPER.search(raw):
        return None
    text = _clean(raw)
    if text and text != "[已隐藏凭据]":
        result = {"role": role, "text": _limited(text, limit)}
        if len(text) > limit:
            result["truncated"] = True
        if isinstance(timestamp, str) and re.fullmatch(r"\d{4}-\d{2}-\d{2}T[0-9:.+Z-]{8,30}", timestamp):
            result["time"] = timestamp
        return result


def _window_turns(path, provider, key, start, size, limit=1500):
    rows = _rows(path, start, size)
    if provider == "codex":
        candidates = _codex_turns(rows, key, active=False)
    else:
        candidates = (_claude_turn(row, key) for row in rows)
    result = []
    for candidate in candidates:
        turn = _visible(candidate, limit)
        if turn and (not result or (result[-1]["role"], result[-1]["text"]) != (turn["role"],turn["text"])):
            result.append(turn)
    return result


FULL_TEXT = 200_000


def full_turns(path, provider, key):
    """Every visible message of one session at full length, in order (very large logs keep head and tail)."""
    size = path.stat().st_size
    windows = _windows(size, for_import=True)
    turns = []
    for index, (start, length) in enumerate(windows):
        if index and windows[index - 1][0] + windows[index - 1][1] < start:
            turns.append({"role": "system", "text": "（这段会话过长，中间部分未读取）", "gap": True})
        turns.extend(_window_turns(path, provider, key, start, length, FULL_TEXT))
    return turns


def find_session(root, session_id):
    """The descriptor and log path of one discovered session of this project, or (None, None)."""
    for desc, path in _catalog(_project(root)):
        if desc["id"] == session_id:
            return desc, path
    return None, None


def _history_bases():
    claude = Path(os.environ.get("CLAUDE_CONFIG_DIR") or Path.home() / ".claude")
    codex = Path(os.environ.get("CODEX_HOME") or Path.home() / ".codex")
    return claude / "projects", codex


def _claude_paths(store, root, session_id=None):
    # Claude's bucket name is lossy, especially for Chinese names, and can stay under the parent
    # after cwd changes. Bucket names only locate candidates; every accepted turn must prove cwd.
    def slug(path):
        return re.sub(r"[^a-z0-9-]", "-", str(path).casefold(), flags=re.ASCII)
    root_slug = slug(root)
    ancestors = {slug(parent) for parent in (root, *root.parents)}
    try:
        for directory in store.iterdir():
            name = directory.name.casefold()
            if not (name in ancestors or name.startswith(root_slug + "-") or
                    (len(root_slug) > 180 and name.startswith(root_slug[:180]))):
                continue
            for file in directory.glob(f"{session_id}.jsonl" if session_id else "*.jsonl"):
                if not file.name.lower().startswith("agent-") and _safe_file(store, file):
                    yield file
    except OSError:
        return


def _codex_paths(home, root, session_id=None):
    bases = (home / "sessions", home / "archived_sessions")
    def allowed(p):
        return p.suffix == ".jsonl" and any(_safe_file(b, p) for b in bases)
    # The local CLI index narrows discovery to the chosen cwd before opening any rollouts.
    try:
        dbs = sorted(home.glob("state_*.sqlite"), key=lambda p: p.stat().st_mtime, reverse=True)
        for db in dbs[:1]:
            if not _safe_file(home, db):
                continue
            connection = sqlite3.connect(db.as_uri() + "?mode=ro", uri=True, timeout=.3)
            try:
                root_key = _key(root)
                connection.create_function("in_project", 1, lambda cwd: _inside(cwd, root_key))
                columns = {r[1] for r in connection.execute("PRAGMA table_info(threads)")}
                filters = ["in_project(cwd)"]
                if session_id:
                    filters.append("id=?")
                if "thread_source" in columns:
                    filters.append("(thread_source IS NULL OR thread_source='user')")
                if "agent_path" in columns:
                    filters.append("(agent_path IS NULL OR agent_path='/root')")
                stmt = "SELECT rollout_path FROM threads WHERE " + " AND ".join(filters)
                if "updated_at" in columns:
                    stmt += " ORDER BY updated_at DESC"
                found = False
                for (raw,) in connection.execute(stmt + " LIMIT 300", (session_id,) if session_id else ()):
                    if isinstance(raw, str) and allowed(path := Path(_plain_path(raw))):
                        found = True
                        yield path
                if found or not session_id:
                    return
            finally:
                connection.close()
    except (OSError, sqlite3.Error, ValueError):
        pass
    # Older CLI versions had no state database. Only inspect metadata headers, never entire histories.
    seen = 0
    for base in bases:
        for folder, dirs, names in os.walk(base, followlinks=False):
            dirs[:] = sorted((d for d in dirs if not os.path.islink(os.path.join(folder, d))
                             and not os.path.isjunction(os.path.join(folder, d))), reverse=True)
            for name in sorted(names, reverse=True):
                if not name.startswith("rollout-") or not name.endswith(".jsonl"):
                    continue
                if session_id and not name.endswith(f"-{session_id}.jsonl"):
                    continue
                if seen >= 2048:
                    return
                seen += 1
                if allowed(p := Path(folder) / name):
                    yield p


def _windows(size, *, for_import=False):
    """Nonoverlapping first, middle and recent windows; cap bytes even on very large log files."""
    tail = _TAIL if for_import else _HEAD
    if size <= tail + 3 * _HEAD:
        return [(0, size)]
    first_to_tail = size - tail
    return [(0, _HEAD), (first_to_tail // 3, _HEAD),
            (2 * first_to_tail // 3, _HEAD), (first_to_tail, tail)]


@lru_cache(maxsize=384)
def _descriptors(path, provider, root_key, mtime_ns, size):
    groups = {}
    for start, length in _windows(size):
        rows = _rows(path, start, length)
        if provider == "codex":
            if start == 0:
                header = list(rows)
                meta = next((row.get("payload") for row in header if row.get("type") == "session_meta"), None)
                if not isinstance(meta, dict) or not _codex_primary(meta) or not _inside(meta.get("cwd"),root_key):
                    return []
                cwd = os.path.normpath(_plain_path(meta["cwd"]))
                key = _key(cwd)
                groups[key] = {"cwd":cwd, "client":"Codex", "title":"", "recent":None}
                rows = iter(header)
            candidates = ((key, _visible(turn)) for turn in _codex_turns(rows, key, active=False))
        else:
            def scoped_claude(records):
                for row in records:
                    raw_cwd = row.get("cwd")
                    if not _inside(raw_cwd, root_key):
                        continue
                    key = _key(raw_cwd)
                    turn = _visible(_claude_turn(row,key))
                    if turn is None:
                        continue
                    group = groups.setdefault(key, {"cwd":os.path.normpath(_plain_path(raw_cwd)),
                                                    "client":"Claude Code", "title":"", "recent":None})
                    if row.get("entrypoint") == "claude-desktop":
                        group["client"] = "Claude Desktop · Code"
                    yield key, turn
            candidates = scoped_claude(rows)
        for key, turn in candidates:
            if turn is None:
                continue
            group = groups[key]
            if not group["title"] and turn["role"] == "user":
                group["title"] = " ".join(turn["text"].split())[:85]
            group["recent"] = turn

    descriptors = []
    for key, group in groups.items():
        recent = group["recent"]
        if not recent:
            continue
        title = group["title"] or " ".join(recent.get("text", "").split())[:85] or "Codex 项目对话"
        digest = hashlib.sha256((provider + "\0" + key + "\0" + path.name).encode()).hexdigest()[:24]
        updated = recent.get("time") or datetime.fromtimestamp(mtime_ns / 1e9, timezone.utc).isoformat(timespec="seconds")
        descriptors.append({"id":provider + ":" + digest, "provider":provider, "title":title,
                            "project":group["cwd"], "relative_project":Path(group["cwd"]).relative_to(root_key).as_posix(),
                            "client":group["client"], "updated_at":updated})
    return descriptors


def _catalog(root):
    from . import owned
    claude, codex = _history_bases()
    key = _key(root)
    results = {}
    mine = owned.ids()
    for provider, paths in (("claude", _claude_paths(claude, root)), ("codex", _codex_paths(codex, root))):
        for path in paths:
            if mine and owned.is_owned(path, mine):
                continue  # A team role's own saved session; the workbench already keeps it verbatim.
            try:
                info = path.stat()
                for desc in _descriptors(path, provider, key, info.st_mtime_ns, info.st_size):
                    folder = Path(desc["project"])
                    if not _eligible_scope(folder,root) or folder.resolve(strict=False) != folder:
                        continue
                    results[desc["id"]] = (desc, path)
            except (OSError, RuntimeError, ValueError):
                continue
    return sorted(results.values(), key=lambda d: d[0]["updated_at"], reverse=True)


def _project(root):
    if not isinstance(root, (str, os.PathLike)) or not os.fspath(root):
        raise ValueError("请选择项目文件夹。")
    project = Path(root).resolve(strict=True)
    if not project.is_dir():
        raise ValueError("请选择项目文件夹。")
    return project


def discover_project(root):
    project = _project(root)
    has_files, files, truncated = _inventory(project)
    catalog = _catalog(project)
    truncated |= len(catalog) > _MAX_SESSIONS
    notices = ["仅列出近期会话及部分项目文件。"] if truncated else []
    return {"project": str(project), "has_files": has_files, "files": files,
            "notes": [n for n in files if _note(n)][:4],
            "sessions": [dict(desc) for desc, _ in catalog[:_MAX_SESSIONS]],
            "truncated": truncated, "notices": notices}


def _selected_turns(path, provider, key, focus):
    size = path.stat().st_size
    # A cwd found in the narrow catalogue samples must also be included in the larger import.
    windows = []
    for start, length in sorted(_windows(size) + _windows(size,for_import=True)):
        end = start + length
        if windows and start <= windows[-1][1]:
            windows[-1] = (windows[-1][0], max(end,windows[-1][1]))
        else:
            windows.append((start,end))
    turns = []
    for start, end in windows:
        turns.extend(_window_turns(path,provider,key,start,end-start))
    if not turns:
        return [], bool(len(windows) > 1)
    selected = {0, *range(max(0,len(turns) - 7), len(turns))}
    tokens = _focus_tokens(focus)
    def relevance(i):
        text = turns[i]["text"].casefold()
        return (sum(3 for token in tokens if token in text)
                + any(word in text for word in ("已完成","已验证","下一步","待完成","决定","implemented","verified","next step")))
    for i in sorted(range(1,len(turns)), key=lambda i:(relevance(i),i), reverse=True):
        if i in selected:
            continue
        # Include the question that led to a retrieved decision (or its answer) where available.
        neighbors = {i}
        if turns[i]["role"]=="assistant" and turns[i-1]["role"]=="user":
            neighbors.add(i-1)
        if turns[i]["role"]=="user" and i+1<len(turns) and turns[i+1]["role"]=="assistant":
            neighbors.add(i+1)
        if len(selected | neighbors) <= 16:
            selected.update(neighbors)
        if len(selected) == 16:
            break
    # Keep a minimum share for every selected message before distributing unused space.
    result = []
    budget = 10000
    ordered = sorted(selected)
    truncated = len(windows)>1 or len(selected)<len(turns)
    for offset, i in enumerate(ordered):
        limit = budget // (len(ordered)-offset)
        turn = turns[i]
        body = _limited(turn["text"],limit)
        clipped = len(body)<len(turn["text"])
        truncated |= clipped or bool(turn.get("truncated"))
        item = {**turn, "text":body}
        if clipped:
            item["truncated"] = True
        result.append(item)
        budget -= len(body)
    return result, truncated


def prepare_context(root, session_ids, *, focus=""):
    project = _project(root)
    if (not isinstance(session_ids, (list, tuple)) or len(session_ids) > 4
            or any(not isinstance(i, str) or len(i) > 80 for i in session_ids)
            or len(set(session_ids)) != len(session_ids)):
        raise ValueError("请选择最多 4 条本项目的历史对话。")
    sessions = []
    if session_ids:
        catalog = {desc["id"]: (desc, path) for desc, path in _catalog(project)}
        for session_id in session_ids:
            if session_id not in catalog:
                raise ValueError("所选历史对话已变化或不属于此项目，请重新检测。")
            desc, path = catalog[session_id]
            turns, cut = _selected_turns(path, desc["provider"], _key(desc["project"]), focus)
            if not turns:
                raise ValueError("所选会话中没有可导入的本项目对话，请重新选择。")
            sessions.append({**desc, "turns": turns, "truncated": cut})
    return refresh_project_files(project, {"sessions": sessions}, focus)


def evidence_roots(root, context):
    """Directories usable as evidence for this selection, including legacy exact-root snapshots."""
    project = _project(root)
    sessions = context.get("sessions") or []
    folders = []
    if not sessions:
        return [project]
    for session in sessions:
        scope = session.get("project") or str(project / (session.get("relative_project") or "."))
        if not _inside(scope, _key(project)):
            raise ValueError("历史会话的目录不属于当前工作区。")
        folder = Path(_plain_path(scope))
        try:
            if (folder not in folders and _eligible_scope(folder,project)
                    and folder.is_dir() and folder.resolve(strict=True) == folder):
                folders.append(folder)
        except (OSError, RuntimeError):
            continue
    return [project] if project in folders else folders


def _selected_inventory(project, folders, focus):
    """Prefix nested files relative to the user's workspace; exclude unrelated sibling projects."""
    if project in folders:
        return _inventory(project, focus)
    scoped_files = []
    truncated = has_files = False
    for folder in folders:
        prefix = folder.relative_to(project)
        present, names, cut = _inventory(folder, focus)
        has_files |= present
        truncated |= cut
        scoped_files.append(deque((prefix / name).as_posix() for name in names))
    ordered = _explicit_files(project, focus, folders)
    while any(scoped_files):
        ordered.extend(group.popleft() for group in scoped_files if group)
    ordered = list(dict.fromkeys(ordered))
    return has_files or bool(ordered), ordered[:100], truncated or len(ordered)>100


def refresh_project_files(root, current_context, focus=""):
    """Refresh live read-only evidence; the originally selected chat snapshot stays frozen."""
    project = _project(root)
    if current_context.get("project") and _key(current_context["project"]) != _key(project):
        raise ValueError("不能把其他项目的历史导入当前项目。")
    focus = focus[:6000] if isinstance(focus, str) else ""
    roots = evidence_roots(project,current_context)
    has_files, files, truncated = _selected_inventory(project, roots, focus)
    tokens = _focus_tokens(focus)
    symbols = _symbols(focus)
    explicit = _explicit_files(project, focus, roots)
    notes = [f for f in files if _note(f)]
    sources = [f for f in files if not _note(f) and _text_candidate(f)]
    # Exact user references first, followed by relevant areas and a sampling across the project.
    def select(names, count, limit):
        named = [n for n in explicit if n in names]
        ranked = sorted(names, key=lambda n: -_relevance(n, tokens))
        related = list(_spread(n for n in ranked if _relevance(n, tokens)))
        cached = {}
        with_symbol = []
        if symbols:
            for n in ranked[:32]:
                item = _read_excerpt(project, n, limit, symbols)
                cached[n] = item
                if item and any(s in item["text"].casefold() for s in symbols):
                    with_symbol.append(n)
        order = dict.fromkeys([*named, *list(_spread(with_symbol))[:3], *related[:3], *_spread(ranked)])
        excerpts = []
        for name in order:
            item = cached[name] if name in cached else _read_excerpt(project, name, limit, symbols)
            if item:
                excerpts.append(item)
                if len(excerpts) == count:
                    break
        return excerpts
    return {**current_context, "project": str(project), "has_files": has_files, "files": files,
            "notes": select(notes, 4, 1300), "file_excerpts": select(sources, 6, 1000),
            "truncated": truncated, "notices": ["项目文件列表按深度和数量限制展示。"] if truncated else []}
