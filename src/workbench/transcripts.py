"""One verbatim message format for every source: workbench team threads and native Claude Code / Codex
sessions. Nothing here summarises; messages keep their original text, speaker, company and model.

Message: {"time", "speaker": user|lead|worker|reviewer|assistant|system, "name", "company", "model",
          "kind": message|tool|plan|result|event, "text"}
"""
import json

from . import roles

NAMES = {"user": "你", "lead": "主持", "worker": "执行", "reviewer": "评审", "system": "工作台"}
_ROLE_OF_LABEL = {"作者": "worker", "独立评审": "reviewer", "独立复核": "reviewer", "主持": "lead"}
TOOL_LIMIT = 4000


def _company(provider):
    return roles.COMPANIES.get(provider, provider or "")


def message(speaker, text, *, time=None, provider=None, model=None, kind="message", name=None):
    return {"time": time, "speaker": speaker, "name": name or NAMES.get(speaker, speaker),
            "company": _company(provider), "model": model or "", "kind": kind, "text": text}


def native(desc, turns):
    """A Claude Code or Codex session's visible messages, in order, at full length."""
    client = desc.get("client") or roles.CLIENTS.get(desc["provider"], desc["provider"])
    out = []
    for turn in turns:
        if turn.get("role") == "system":
            out.append(message("system", turn["text"], time=turn.get("time"), kind="event"))
        elif turn.get("role") == "user":
            out.append(message("user", turn["text"], time=turn.get("time"), provider=desc["provider"]))
        else:
            out.append(message("assistant", turn["text"], time=turn.get("time"), provider=desc["provider"], name=client))
    return out


def _parse(body):
    if isinstance(body, str) and body[:1] in "{[":
        try:
            return json.loads(body)
        except ValueError:
            return body
    return body


def _role(title):
    label = str(title or "").split(" · ")[0]
    return _ROLE_OF_LABEL.get(label)


def _review_text(data):
    lines = []
    for row in data.get("coverage") or []:
        if isinstance(row, dict):
            lines.append(f"标准 {row.get('criterion')}：{row.get('status')} — {row.get('reason', '')}")
    for row in data.get("findings") or []:
        if isinstance(row, dict):
            parts = [row.get("issue", ""), row.get("path", ""), row.get("expected", ""), row.get("impact", "")]
            lines.append("意见：" + " ｜ ".join(str(p) for p in parts if p))
    return "\n".join(lines) or "评审没有提出意见。"


def task_messages(run, timeline):
    """Worker and reviewer activity of one development task, from its recorded timeline, verbatim."""
    team = run.get("team") or {}
    out = []
    for item in timeline:
        speaker = _role(item.get("title"))
        kind, sender, body = item.get("kind"), item.get("sender"), _parse(item.get("body"))
        member = team.get(speaker) if speaker else None
        provider = (member or {}).get("provider") or (sender if sender in roles.CLIENTS else None)
        model = (member or {}).get("model")
        if kind == "message" and speaker and sender in ("codex", "claude"):
            out.append(message(speaker, body if isinstance(body, str) else json.dumps(body, ensure_ascii=False),
                               time=item.get("time"), provider=provider, model=model))
        elif kind in ("tool_request", "tool_result") and speaker:
            data = body if isinstance(body, dict) else {}
            text = (data.get("tool", "") + "　" + data.get("detail", "")).strip() if data.get("tool") else \
                ("运行　" + data["command"] if data.get("command") else
                 "修改　" + "、".join(c.get("path", "") for c in data.get("changes") or []) if data.get("changes") else
                 str(data.get("type") or body))
            if kind == "tool_result" and data.get("output"):
                text += "\n" + str(data["output"])[:TOOL_LIMIT]
            out.append(message(speaker, text, time=item.get("time"), provider=provider, model=model, kind="tool"))
        elif kind == "response" and speaker in ("worker", "reviewer") and isinstance(body, dict):
            text = body.get("summary") if speaker == "worker" else _review_text(body)
            if text:
                out.append(message(speaker, text, time=item.get("time"), provider=provider, model=model, kind="result"))
        elif kind == "error" and speaker:
            out.append(message("system", f"{NAMES[speaker]}出错：{body}", time=item.get("time"), kind="event"))
    return out


def thread_messages(thread, tasks):
    """A team thread with its tasks interleaved by time: [(run, timeline), ...] for each task."""
    team = thread.get("team") or {}
    out = []
    for turn in thread.get("turns") or []:
        speaker = turn.get("speaker") or ("user" if turn.get("role") == "user" else "lead")
        provider = turn.get("provider") or ((team.get("lead") or {}).get("provider") if speaker == "lead" else None)
        kind = "plan" if turn.get("plan") else "event" if speaker == "system" else "message"
        text = turn.get("text") or ""
        if turn.get("plan"):
            plan = turn["plan"]
            text += "\n\n计划：" + plan["title"] + "\n" + "\n".join(f"{i}. {s}" for i, s in enumerate(plan["steps"], 1))
            if plan.get("criteria"):
                text += "\n验收：" + "；".join(plan["criteria"])
        out.append(message(speaker, text, time=turn.get("time"), provider=provider, model=turn.get("model"), kind=kind))
    for run, timeline in tasks:
        out.extend(task_messages(run, timeline))
    return sorted(out, key=lambda m: m.get("time") or "")
