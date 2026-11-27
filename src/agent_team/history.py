"""Verbatim history hand-over between companies.

Policy (agreed with the user):
- user messages: verbatim, including the images they sent (saved as files);
- assistant replies: verbatim;
- tool calls: one condensed line each (what was read/run/edited, exit status, first words of the result);
- thinking / reasoning: dropped (stored encrypted by both clients, and the conclusions are in the replies).

The newest messages that fit a character budget go to the worker or reviewer as they are; older ones are
listed in an index and the full conversation is archived under .workbench/transcripts/ for reading on demand.
"""
import base64
import binascii
import hashlib
import json
import re
from pathlib import Path

from workbench import memory, owned
from workbench import project_context as pc
from workbench.claude_cli import tool_summary

BUDGET = 60_000
MAX_IMAGES = 4
TOOL_RESULT_HEAD = 160
IMAGE_DIR = Path(memory.DIR) / memory.TRANSCRIPTS / "images"
_BLOCK = re.compile(r"<(system-reminder|environment_context|permissions instructions|subagent_notification|"
                    r"local-command[\w-]*|command-name|command-message|command-args|task-notification|"
                    r"user_instructions|INSTRUCTIONS|external_codex_apps[\w-]*)\b[^>]*>.*?</\1>", re.S | re.I)
# Claude sessions imported into Codex carry tool calls as plain text.
_IMPORTED_TOOL = re.compile(r"^\[external_agent_tool_(call|result)\]?(?::\s*([^\]]+))?\]?\s*(.*?)(?:\[/external_agent_tool_\w+\])?\s*$", re.S)
_SKIP_USER = re.compile(r"^\s*(# AGENTS\.md instructions|<environment_context|<user_instructions|<permissions)", re.I)
_EXT = {"image/png": "png", "image/jpeg": "jpg", "image/jpg": "jpg", "image/webp": "webp", "image/gif": "gif"}


def _text(raw):
    if not isinstance(raw, str):
        return ""
    return pc._clean(_BLOCK.sub("", raw)).strip()


def _save_image(project, media_type, data):
    """Write one base64 image under .workbench/transcripts/images/ and return its project-relative path."""
    if not isinstance(data, str) or media_type not in _EXT:
        return None
    try:
        raw = base64.b64decode(data, validate=False)
    except (binascii.Error, ValueError):
        return None
    if not raw:
        return None
    name = hashlib.sha256(raw).hexdigest()[:20] + "." + _EXT[media_type]
    target = Path(project) / IMAGE_DIR / name
    if not target.exists():
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_bytes(raw)
    return (IMAGE_DIR / name).as_posix()


def _data_url(project, url):
    match = re.match(r"data:(image/[\w.+-]+);base64,(.*)", url or "", re.S)
    return _save_image(project, match.group(1), match.group(2)) if match else None


def _tool_line(name, detail):
    detail = " ".join(str(detail or "").split())
    return f"{name}: {detail[:300]}" if detail else name


def _result_line(text, error=False):
    text = " ".join(_text(text).split())
    head = text[:TOOL_RESULT_HEAD] + ("…" if len(text) > TOOL_RESULT_HEAD else "")
    return ("✗ " if error else "→ ") + (head or "(no output)")


class _Builder:
    """Collects messages; consecutive tool lines are merged into one 'tool' message unless merge=False
    (the job timeline keeps each line's own time and merges after sorting the three sessions together)."""

    def __init__(self, project, assistant_name, merge=True):
        self.project, self.assistant_name, self.items, self.merge = project, assistant_name, [], merge

    def add(self, speaker, text="", time=None, images=()):
        text = text.strip() if isinstance(text, str) else ""
        images = [i for i in images if i]
        if not text and not images:
            return
        item = {"speaker": speaker, "name": {"user": "user", "assistant": self.assistant_name}.get(speaker, "tools"),
                "text": text}
        if images:
            item["images"] = images
        if isinstance(time, str):
            item["time"] = time
        last = self.items[-1] if self.items else None
        if self.merge and speaker == "tool" and last and last["speaker"] == "tool":
            last["text"] += "\n" + text
            return
        if last and last["speaker"] == speaker and last["text"] == text and last.get("images") == item.get("images"):
            return
        self.items.append(item)


def _claude_messages(project, path, key, merge=True):
    out = _Builder(project, "Claude Code", merge)
    with Path(path).open("rb") as stream:
        for line in stream:
            try:
                row = json.loads(line)
            except (ValueError, UnicodeError, RecursionError):
                continue
            if not isinstance(row, dict) or row.get("type") not in ("user", "assistant"):
                continue
            if (row.get("isSidechain") or row.get("isMeta") or row.get("isCompactSummary")
                    or row.get("isVisibleInTranscriptOnly") or not pc._inside(row.get("cwd"), key)):
                continue
            if row["type"] == "user" and row.get("turnOrigin") not in pc.CLAUDE_HUMAN_ORIGINS:
                continue  # task notifications, synthetic host turns, peer messages
            message = row.get("message") if isinstance(row.get("message"), dict) else {}
            content, when = message.get("content"), row.get("timestamp")
            if isinstance(content, str):
                content = [{"type": "text", "text": content}]
            if not isinstance(content, list):
                continue
            texts, images = [], []
            for block in content:
                if not isinstance(block, dict):
                    continue
                kind = block.get("type")
                if kind == "text":
                    texts.append(_text(block.get("text")))
                elif kind == "image" and row["type"] == "user":
                    source = block.get("source") or {}
                    if source.get("type") == "base64":
                        images.append(_save_image(project, source.get("media_type"), source.get("data")))
                elif kind == "tool_use":
                    summary = tool_summary(block.get("name") or "tool", block.get("input"))
                    out.add("tool", _tool_line(summary["tool"], summary["detail"]), when)
                elif kind == "tool_result":
                    body = block.get("content")
                    if isinstance(body, list):
                        body = "\n".join(b.get("text", "") for b in body if isinstance(b, dict) and b.get("type") == "text")
                    out.add("tool", _result_line(body, bool(block.get("is_error"))), when)
            text = "\n\n".join(t for t in texts if t)
            out.add("user" if row["type"] == "user" else "assistant", text, when, images)
    return out.items


def _codex_call(payload):
    name = payload.get("name") or payload.get("type") or "tool"
    raw = payload.get("arguments") if "arguments" in payload else payload.get("input")
    detail = raw
    if isinstance(raw, str):
        try:
            parsed = json.loads(raw)
        except ValueError:
            parsed = None
        if isinstance(parsed, dict):
            command = parsed.get("command") or parsed.get("cmd")
            detail = " ".join(command) if isinstance(command, list) else command or parsed.get("path") or raw
        elif name == "apply_patch":
            files = re.findall(r"^\*\*\* (?:Add|Update|Delete) File: (.+)$", raw, re.M)
            detail = "edit " + ", ".join(files) if files else raw.splitlines()[0] if raw else ""
    if payload.get("type") == "local_shell_call":
        command = ((payload.get("action") or {}).get("command"))
        detail = " ".join(command) if isinstance(command, list) else command
    if payload.get("type") == "web_search_call":
        name, detail = "web_search", (payload.get("action") or {}).get("query")
    return _tool_line(name, detail if isinstance(detail, str) else json.dumps(detail, ensure_ascii=False)[:300])


def _codex_output(payload):
    raw = payload.get("output")
    error = False
    if isinstance(raw, str):
        try:
            parsed = json.loads(raw)
        except ValueError:
            parsed = None
        if isinstance(parsed, dict):
            code = (parsed.get("metadata") or {}).get("exit_code")
            error = isinstance(code, int) and code != 0
            raw = parsed.get("output", raw)
    elif isinstance(raw, list):
        raw = "\n".join(c.get("text", "") for c in raw if isinstance(c, dict))
    return _result_line(raw if isinstance(raw, str) else "", error)


def _codex_messages(project, path, key, merge=True):
    out = _Builder(project, "Codex", merge)
    active = False
    with Path(path).open("rb") as stream:
        for line in stream:
            try:
                row = json.loads(line)
            except (ValueError, UnicodeError, RecursionError):
                continue
            payload = row.get("payload") if isinstance(row, dict) else None
            if not isinstance(payload, dict):
                continue
            kind, when = row.get("type"), row.get("timestamp")
            if kind == "session_meta":
                active = pc._codex_primary(payload) and pc._inside(payload.get("cwd"), key)
            elif kind == "turn_context" and "cwd" in payload:
                active = pc._inside(payload["cwd"], key)
            if not active or kind != "response_item":
                continue
            ptype = payload.get("type")
            if ptype == "message" and payload.get("role") in ("user", "assistant"):
                texts, images = [], []
                for part in payload.get("content") or []:
                    if not isinstance(part, dict):
                        continue
                    if part.get("type") in ("input_text", "output_text", "text"):
                        raw = part.get("text")
                        if payload["role"] == "user" and isinstance(raw, str) and _SKIP_USER.match(raw):
                            continue
                        imported = _IMPORTED_TOOL.match(raw) if isinstance(raw, str) else None
                        if imported and raw.startswith("[external_agent_tool_"):
                            kind_, name, body = imported.groups()
                            out.add("tool", _tool_line(name or "tool", body) if kind_ == "call"
                                    else _result_line(body), when)
                            continue
                        texts.append(_text(raw))
                    elif part.get("type") == "input_image" and payload["role"] == "user":
                        images.append(_data_url(project, part.get("image_url")))
                out.add(payload["role"], "\n\n".join(t for t in texts if t), when, images)
            elif ptype in ("function_call", "custom_tool_call", "local_shell_call", "web_search_call"):
                out.add("tool", _codex_call(payload), when)
            elif ptype in ("function_call_output", "custom_tool_call_output"):
                out.add("tool", _codex_output(payload), when)
    return out.items


def session_messages(project, desc, path):
    key = pc._key(desc["project"])
    if desc["provider"] == "codex":
        return _codex_messages(project, path, key)
    return _claude_messages(project, path, key)


def _native_id(path, provider, root_key):
    native = set()
    for row in pc._rows(path, 0, pc._HEAD):
        if provider == 'codex' and row.get('type') == 'session_meta':
            meta = row.get('payload') or {}
            if pc._codex_primary(meta) and pc._inside(meta.get('cwd'), root_key) and meta.get('id'):
                native.add(meta['id'])
        elif provider == 'claude' and pc._inside(row.get('cwd'), root_key):
            if row.get('sessionId') and not row.get('isSidechain'):
                native.add(row['sessionId'])
    return next(iter(native)) if len(native) == 1 else None


def sessions(project):
    """Enumerate the history catalog only when a caller explicitly requests discovery."""
    root = pc._project(project)
    return [({**desc, 'native_id': _native_id(path, desc['provider'], pc._key(root))}, path)
            for desc, path in pc._catalog(root)]


def bound_session(project, lead):
    """Look up an exact native ID without opening neighboring conversations."""
    if not lead or lead.get('provider') not in ('codex', 'claude') or not isinstance(lead.get('id'), str):
        return None
    provider, key = lead['provider'], lead['id']
    root = pc._project(project)
    if re.fullmatch(r'(?:claude|codex):[a-f0-9]{24}', key):
        # Pre-0.2 job archives may contain only the old catalog key.
        matches = [(d, p) for d, p in sessions(project) if d['provider'] == provider and d['id'] == key]
    elif re.fullmatch(r'[A-Za-z0-9_-]{1,128}', key):
        claude, codex = pc._history_bases()
        paths = pc._codex_paths(codex, root, key) if provider == 'codex' else pc._claude_paths(claude, root, key)
        matches = []
        root_key = pc._key(root)
        if key in owned.ids():
            return None
        for path in paths:
            try:
                if _native_id(path, provider, root_key) != key:
                    continue
                info = path.stat()
                for desc in pc._descriptors(path, provider, root_key, info.st_mtime_ns, info.st_size):
                    folder = Path(desc['project'])
                    if pc._eligible_scope(folder, root) and folder.resolve(strict=False) == folder:
                        matches.append(({**desc, 'native_id': key}, path))
            except (OSError, ValueError):
                continue
    else:
        return None
    return matches[0] if len(matches) == 1 else None


def archive(project, desc, path, messages):
    key = memory.native_key(desc, path)
    memory.write_transcript(project, key, {"source": desc["provider"], "title": desc.get("title"),
                                           "client": desc.get("client"), "session": desc["id"],
                                           "policy": "verbatim text and images; tool calls condensed; thinking dropped"},
                            messages)
    return memory.transcript_path(key)


def handoff(project, budget=BUDGET, lead=None):
    """The lead's current conversation for a worker or reviewer: recent messages verbatim, older ones indexed.
    `lead` is the session recorded at the job's first hand-over; later hand-overs of the job stay on it."""
    found = bound_session(project, lead)
    if not found:
        return None
    desc, path = found
    messages = session_messages(project, desc, path)
    if not messages:
        return None
    where = archive(project, desc, path, messages)
    recent, used = [], 0
    for message in reversed(messages):
        size = len(message["text"]) + 80
        if recent and used + size > budget:
            break
        recent.append(message)
        used += size
    recent.reverse()
    earlier = messages[:len(messages) - len(recent)]
    index = [f"[{m.get('time', '')[:16]}] {m['speaker']}: {' '.join(m['text'].split())[:100]}"
             for m in earlier if m["speaker"] == "user"][-80:]
    images = [i for m in recent for i in m.get("images", [])][-MAX_IMAGES:]
    return {"session": {"provider": desc["provider"], "title": desc.get("title"), "id": lead["id"],
                        "updated": desc.get("updated_at"), "path": str(path), "from": recent[0].get("time")},
            "archive": where, "messages": recent, "earlier_index": index, "earlier_count": len(earlier),
            "images": images}


def bind(project, lead=None):
    """Only this call can identify its caller; a stdio server can span several chats."""
    if lead is None:
        return None, {'status': 'unavailable', 'reason': 'No current host identity on this tool call. '
                      'Pass the current host session as lead provider/id.'}
    if (not isinstance(lead, dict) or lead.get('provider') not in ('codex', 'claude')
            or not isinstance(lead.get('id'), str) or not lead['id'].strip()):
        raise ValueError('lead must contain provider (codex/claude) and id')
    identity = {'provider': lead['provider'], 'id': lead['id']}
    found = bound_session(project, identity)
    if not found:
        return identity, {'status': 'unavailable', 'reason': 'Bound session is missing, ambiguous or outside project.',
                          'source': 'tool call'}
    desc, _ = found
    identity['id'] = desc.get('native_id') or identity['id']
    return identity, {'status': 'bound', 'source': 'tool call', **identity}


def render(handoff_data):
    """Plain text of a hand-over for a prompt."""
    if not handoff_data:
        return ""
    lines = [f"Conversation between the user and the lead ({handoff_data['session']['provider']}), verbatim. "
             "Thinking is omitted; tool calls are condensed to one line each."]
    if handoff_data["earlier_count"]:
        lines.append(f"{handoff_data['earlier_count']} earlier messages are not included. Full text: "
                     f"{handoff_data['archive']}. Earlier user requests:")
        lines += ["  " + line for line in handoff_data["earlier_index"]]
        lines.append("--- recent messages ---")
    for m in handoff_data["messages"]:
        head = f"[{m.get('time', '')[:16]}] {m['name']}:"
        lines.append(head + "\n" + m["text"])
        for image in m.get("images", []):
            lines.append(f"[image: {image}]")
    return "\n".join(lines)
