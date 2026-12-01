"""One merged record per finished job: the lead's conversation, the worker's and the reviewer's own sessions
and the team's steps, in time order.

Same policy as the hand-over: text verbatim, images as files, tool calls one line each, thinking dropped.
The material the team sends a role each round (task, history, diff) is not repeated; the role's report and
the reviewer's findings appear once, as the team recorded them.
"""
import json
import re
from datetime import datetime, timedelta, timezone
from pathlib import Path

from workbench import memory
from workbench import project_context as pc

from . import history, jobs, review_workspace, store

ROLE = {"worker": "执行", "reviewer": "评审"}
COMPANY = {"claude": "Claude", "codex": "Codex"}
_REPORT_KEYS = ({"summary", "verification"}, {"verdict", "findings"})


def _when(text):
    try:
        moment = datetime.fromisoformat(str(text).replace("Z", "+00:00"))
    except ValueError:
        return None
    return moment if moment.tzinfo else moment.replace(tzinfo=timezone.utc)


def _row(time, speaker, text, **extra):
    row = {"time": time, "speaker": speaker, "text": text}
    row.update({k: v for k, v in extra.items() if v not in (None, "", [])})
    return row


def session_file(provider, session_id, cwd):
    """Accept one safe client file whose native session ID and starting cwd both match."""
    if (provider not in COMPANY or not isinstance(session_id, str)
            or not re.fullmatch(r"[A-Za-z0-9_-]{1,128}", session_id)):
        return None
    claude, codex = pc._history_bases()
    paths = (pc._claude_paths(claude, cwd, session_id) if provider == "claude"
             else pc._codex_paths(codex, cwd, session_id))
    found = set()
    for path in paths:
        for row in pc._rows(path, 0, pc._HEAD):
            if provider == "claude":
                if row.get("isSidechain") or not row.get("sessionId") or not row.get("cwd"):
                    continue
                native, origin = row["sessionId"], row["cwd"]
            else:
                if row.get("type") != "session_meta":
                    continue
                meta = row.get("payload")
                if not isinstance(meta, dict) or not pc._codex_primary(meta):
                    break
                native, origin = meta.get("id"), meta.get("cwd")
            if native == session_id and pc._key(origin) == pc._key(cwd):
                found.add(path)
            break
    return found.pop() if len(found) == 1 else None


def _is_report(text):
    try:
        data = json.loads(text)
    except (TypeError, ValueError):
        return False
    return isinstance(data, dict) and any(keys <= data.keys() for keys in _REPORT_KEYS)


def _role_rows(project, state, role):
    records = state.get("role_sessions", {}).get(role)
    legacy = records is None
    if legacy:
        saved = state.get("sessions", {}).get(role)
        if not saved:
            return []
        records = [{**saved, "model": state["team"][role]["model"], "cwd": str(project), "round": 1}]
    allowed = {pc._key(project)}
    if role == "reviewer":
        allowed.add(pc._key(jobs.job_dir(project, state["id"]) / "review-workspace"))
        if not legacy:
            allowed.add(pc._key(review_workspace.checkout_path(project, state["id"])))
    sessions = {}
    for record in records:
        cwd = pc._key(record.get("cwd"))
        if cwd in allowed and cwd:
            key = (record.get("provider"), record.get("id"), cwd)
            sessions.setdefault(key, {})[record["round"]] = record
    starts = {r["round"]: _when(r.get("started")) for r in state["rounds"]}
    out = []
    for (provider, identity, cwd), rounds in sessions.items():
        try:
            path = session_file(provider, identity, Path(cwd))
            if path:
                parse = history._codex_messages if provider == "codex" else history._claude_messages
                messages = parse(project, path, cwd, merge=False)
                out.extend(_session_rows(messages, role, rounds, starts, legacy))
        except OSError:
            continue  # The host may have archived or removed a session since the job ran.
    return out


def _session_rows(messages, role, rounds, starts, legacy):
    rows, rnd, skip = [], 0, False
    current = rounds[min(rounds)]
    for message in messages:
        moment = _when(message.get("time"))
        if not legacy and moment:
            for n in sorted(rounds):
                if starts.get(n) and starts[n] <= moment:
                    current = rounds[n]
        if message["speaker"] == "user":
            if legacy:
                rnd += 1  # Older jobs only stored a single session pointer.
            continue
        common = dict(role=role, provider=current["provider"], model=current["model"],
                      round=(rnd or 1) if legacy else current["round"])
        if message["speaker"] == "tool":
            text = message["text"]
            if text.startswith("StructuredOutput"):
                skip = True  # Claude's report call and its acknowledgement; the report is a team row.
                continue
            if skip and text.startswith(("→", "✗")):
                skip = False
                continue
            skip = False
            rows.append(_row(message.get("time"), role, text, kind="tools", **common))
        elif not _is_report(message["text"]):
            rows.append(_row(message.get("time"), role, message["text"], kind="message", **common))
    return rows


def _lead_rows(project, state):
    lead = state.get("lead") or {}
    path = Path(lead.get("path") or "")
    if not lead.get("path") or not path.is_file():
        return []
    bound = history.bound_session(project, lead)
    if not bound or bound[1] != path:
        return []
    key = pc._key(bound[0]["project"])
    parse = history._codex_messages if lead.get("provider") == "codex" else history._claude_messages
    try:
        messages = parse(project, path, key, merge=False)
    except OSError:
        return []
    start = _when(lead.get("from")) or _when(state.get("created"))
    end = _when((state.get("finished") or {}).get("time"))
    end = end + timedelta(seconds=60) if end else None  # The team_finish call and its reply, not later work.
    rows = []
    for message in messages:
        moment = _when(message.get("time"))
        if (start and moment and moment < start) or (end and moment and moment > end):
            continue
        speaker = "user" if message["speaker"] == "user" else "lead"
        rows.append(_row(message.get("time"), speaker, message["text"], provider=lead.get("provider"),
                         kind="tools" if message["speaker"] == "tool" else "message", images=message.get("images")))
    return rows


def _event_time(events, who, prefix, nth):
    seen = [e for e in events if e.get("who") == who and e.get("kind") == "status" and e.get("text", "").startswith(prefix)]
    return seen[nth]["time"] if len(seen) > nth else None


def _team_rows(project, state):
    events, _ = store.read_jsonl(jobs.job_dir(project, state["id"]) / "events.jsonl")
    team, task = state["team"], state["task"]
    names = {r: f"{COMPANY.get(team[r]['provider'], team[r]['provider'])} {team[r]['model']}" for r in ROLE}
    text = "任务开始：" + task["instructions"]
    if task.get("criteria"):
        text += "\n验收标准：\n- " + "\n- ".join(task["criteria"])
    text += f"\n执行：{names['worker']}；评审：{names['reviewer']}"
    rows = [_row(state["created"], "team", text, kind="event")]
    for i, rnd in enumerate(state["rounds"]):
        n = rnd["round"]
        line = f"第 {n} 轮开始" + (f"，主持的修改要求：{rnd['instructions']}" if rnd.get("instructions") else "")
        rows.append(_row(rnd.get("started"), "team", line, kind="event", round=n))
        for handoff in rnd.get("quota_handoffs", []):
            previous, alternate = handoff["from"], handoff["to"]
            role = handoff["role"]
            text = (f"{ROLE[role]}额度耗尽，{previous['provider']} {previous['model']} → "
                    f"{alternate['provider']} {alternate['model']}。{handoff.get('reason', '')}")
            rows.append(_row(handoff["time"], "team", text, kind="quota_handoff", role=role,
                             provider=alternate["provider"], model=alternate["model"], round=n))
        if rnd.get("worker"):
            w = rnd["worker"]
            body = f"{w.get('summary', '')}\n\n验证：{w.get('verification', '')}"
            if w.get("open_issues"):
                body += "\n未完成：\n- " + "\n- ".join(w["open_issues"])
            for rebuttal in w.get("rebuttals") or []:
                body += f"\n反驳第 {rebuttal.get('finding')} 条：{rebuttal.get('reason', '')}"
            if rnd.get("changes"):
                body += "\n改动文件：" + "，".join(f"{c['change']} {c['path']}" for c in rnd["changes"])
            rows.append(_row(_event_time(events, "worker", "finished round", i) or rnd.get("started"), "worker", body,
                             kind="report", role="worker", provider=w.get("provider"), model=w.get("model"), round=n))
        if rnd.get("review"):
            r = rnd["review"]
            lines = [f"[{f.get('severity')}] {f.get('file')}：{f.get('issue')}\n  证据：{f.get('evidence')}\n  建议：{f.get('suggestion')}"
                     for f in r.get("findings") or []]
            body = f"结论：{r.get('verdict')}。{r.get('summary', '')}" + ("\n" + "\n".join(lines) if lines else "")
            mark = {"met": "达成", "partly": "部分", "not_met": "未达成", "not_checked": "未检查"}
            if r.get("rubric"):
                body += "\n评分表：" + "".join(
                    f"\n- [{mark.get(i.get('result'), i.get('result'))}] {i.get('criterion')}（{i.get('source')}）"
                    f"\n  怎么查的：{i.get('check')}\n  证据：{i.get('evidence')}" for i in r["rubric"])
            if r.get("out_of_scope"):
                body += "\n不评判：" + "；".join(r["out_of_scope"])
            reverted = r.get("reviewer_changes_reverted")
            if reverted:
                body += "\n评审改动过的文件已还原：" + "，".join(reverted.get("restored") or [])
            rows.append(_row(_event_time(events, "reviewer", "verdict:", i) or rnd.get("started"), "reviewer", body,
                             kind="review", role="reviewer", provider=r.get("provider"), model=r.get("model"), round=n))
    for event in events:
        if event.get("who") == "team" and event.get("kind") == "status" and event.get("text", "").startswith(("failed", "cancelled")):
            rows.append(_row(event["time"], "team", "任务中断：" + event["text"], kind="event"))
    finished = state.get("finished")
    if finished:
        outcome = {"accepted": "已接受", "rejected": "未采用", "undone": "已撤销"}.get(finished["outcome"], finished["outcome"])
        rows.append(_row(finished["time"], "team", f"任务结束：{outcome}" + (f"。{finished['note']}" if finished.get("note") else ""),
                         kind="event", outcome=finished["outcome"]))
    return rows


def build(project, state):
    """All rows of the job's merged record, oldest first."""
    rows = _team_rows(project, state) + _lead_rows(project, state)
    for role in ROLE:
        rows += _role_rows(project, state, role)
    floor = datetime.min.replace(tzinfo=timezone.utc)
    order = {"team": 0, "user": 1, "lead": 2, "worker": 3, "reviewer": 4}
    keyed, last = [], floor
    for index, row in enumerate(rows):
        moment = _when(row.get("time")) or last
        last = moment
        keyed.append((moment, index, row))
    keyed.sort(key=lambda item: (item[0], order.get(item[2]["speaker"], 9) if item[2].get("kind") == "event" else 5, item[1]))
    merged = []
    for _, _, row in keyed:  # Tool lines read best as one block until someone else speaks.
        last = merged[-1] if merged else None
        if (last and row.get("kind") == "tools" and last.get("kind") == "tools"
                and all(last.get(k) == row.get(k) for k in ("speaker", "round", "provider", "model"))):
            last["text"] += "\n" + row["text"]
            continue
        merged.append(dict(row))
    return merged


def _label(row, lead_client):
    speaker = row["speaker"]
    if speaker == "user":
        return "用户"
    if speaker == "team":
        return "团队"
    if speaker == "lead":
        return f"主持（{lead_client}）" + ("·工具" if row.get("kind") == "tools" else "")
    who = ROLE[speaker] + f"·第{row.get('round', 1)}轮（{COMPANY.get(row.get('provider'), row.get('provider'))} {row.get('model', '')}）"
    return who + {"tools": "·工具", "report": "·报告", "review": "·结论"}.get(row.get("kind"), "")


def markdown(state, rows):
    lead_client = {"claude": "Claude Code", "codex": "Codex"}.get((state.get("lead") or {}).get("provider"), "主持")
    out = [f"# 团队任务 {state['id']}", "", state["task"]["instructions"], ""]
    for row in rows:
        stamp = _when(row.get("time"))
        clock = stamp.astimezone().strftime("%m-%d %H:%M:%S") if stamp else "--"
        out.append(f"## [{clock}] {_label(row, lead_client)}")
        out.append("")
        out.append(row["text"])
        base = Path(memory.DIR) / memory.TRANSCRIPTS  # The .md sits in that folder; images are under it.
        for image in row.get("images") or []:
            image = Path(image)
            shown = image.relative_to(base) if image.is_relative_to(base) else image
            out.append(f"\n![图片]({shown.as_posix()})")
        out.append("")
    return "\n".join(out)


def write(project, state):
    """Write .workbench/transcripts/team-<id>.jsonl and .md; return their project-relative paths."""
    rows = build(project, state)
    key = "team-" + state["id"]
    meta = {"source": "agent-team", "job": state["id"], "lead": state.get("lead"), "sessions": state.get("sessions"),
            "policy": "verbatim text and images; tool calls condensed; thinking dropped; team inputs not repeated"}
    if state.get("role_sessions"):
        meta["role_sessions"] = state["role_sessions"]
    memory.write_transcript(project, key, meta, rows)
    md = Path(memory.transcript_path(key)).with_suffix(".md")
    (Path(project) / md).write_text(markdown(state, rows), encoding="utf-8")
    return memory.transcript_path(key), md.as_posix()
