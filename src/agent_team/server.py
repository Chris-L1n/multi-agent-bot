"""MCP server (stdio, newline-delimited JSON-RPC) exposing the team tools to the lead.

Every tool call returns within about 50 seconds: long work runs as a background job, and the lead polls
it with team_wait.
"""
import json
import os
import sys
import threading
import time
import traceback
import functools
from datetime import datetime, timezone
from pathlib import Path

from workbench import claude_install, codex, memory, project_changes

from . import VERSION, config, evidence, history, jobs, models, runner, store, timeline

PROTOCOL = "2025-06-18"
WAIT_MAX = 50  # Seconds one team_wait call may block; raised per client with `mcp --wait-max N`.
PING_EVERY = 15  # Progress notifications while waiting (shown by clients; some reset their timeout on them).
HEARTBEAT = 60  # An unchanged progress line is re-sent this often.
MILESTONE_GAP = 60  # Seconds between two stage wake-ups of the lead; stages in between are merged.
MILESTONE_CAP = 8  # Stage wake-ups per round; later stages stay in the progress line and the final report.
UPDATE_NEXT = ("The team reported a stage. Tell the user in one short line, in their language, what was finished "
               "or concluded and what comes next (for a decision item: the question and the assumption taken). "
               "Then call team_wait again right away with `since`. Nothing else.")
WAIT_AGAIN = ("Still running and nothing needs you yet. Call team_wait again right away with `since` (leave "
              "`seconds` out). Do not message the user while waiting unless they asked something.")
_CALL = threading.local()  # The tools/call being served on this thread: its cancel event and progress token.
_OUT_LOCK = threading.Lock()
_OUT = None


def _project(args):
    raw = args.get("project") or os.environ.get("AGENT_TEAM_PROJECT") or os.getcwd()
    path = Path(raw).expanduser()
    if not path.is_dir():
        raise ValueError(f"project folder not found: {raw}")
    return str(path.resolve())


def _brief(state):
    return {"job_id": state["id"], "status": state["status"], "round": state["round"],
            "task": state["task"]["instructions"][:120], "updated": state.get("updated")}


def _serialized(fn):
    @functools.wraps(fn)
    def wrapped(args):
        with jobs.transaction(_project(args)):
            return fn(args)
    return wrapped


def _round_report(state):
    if not state["rounds"]:
        return None
    rnd = state["rounds"][-1]
    return {"round": rnd["round"], "rounds_left": max(0, jobs.MAX_ROUNDS - rnd["round"]),
            "worker": rnd.get("worker"), "changed_files": rnd.get("changes"), "review": rnd.get("review"),
            "quota_handoffs": rnd.get("quota_handoffs", []), "review_snapshot": rnd.get("review_snapshot")}


NEXT_STEP = ("You are the lead. Judge the review yourself: for findings you accept, call team_revise with "
             "precise instructions (at most {left} more round(s)); reject findings you can show are wrong; "
             "ask the user only for real decisions. When done, tell the user the result and call team_finish "
             "(or team_undo if the user does not want the changes).")


# ---- tools -----------------------------------------------------------------------------------------

def team_status(args):
    project = _project(args)
    team, source = config.load(project)
    states = [jobs.check(project, s) for s in jobs.list_jobs(project)[:8]]
    return {"project": project, "team": team, "team_source": source,
            "clients": {"claude": bool(claude_install.find_cli()), "codex": bool(codex.executable(None))},
            "recent_jobs": [_brief(s) for s in states],
            "version": VERSION,
            'source_sha256': __import__('agent_team.build_info', fromlist=['current']).current()['source_sha256']}


def team_configure(args):
    project = _project(args) if args.get("scope") == "project" or args.get("project") else None
    scope = args.get("scope") or "global"
    if args.get("reset"):
        team, source = config.reset(scope, args.get("member"), project)
    else:
        team, source = config.update(scope, args.get("member"),
                                     {k: args.get(k) for k in ("provider", "model", "effort")}, project)
    return {"team": team, "team_source": source, "saved_to": str(config.global_path() if scope == "global"
                                                                  else config.project_path(project))}


def team_models(args):
    """Compact: one line per model, so checking a name costs little context."""
    found = models.list_models(args.get("provider"), bool(args.get("refresh")))
    out = {}
    for provider, data in found.items():
        lines = []
        for m in data.get("models") or []:
            efforts = "/".join(m.get("efforts") or [])
            line = f"{m['id']} | efforts {efforts or '-'}" + (f" (default {m['default_effort']})" if m.get("default_effort") else "")
            if m.get("description"):
                line += f" | {m['description']}"
            lines.append(line)
        out[provider] = {k: v for k, v in data.items() if k != "models"}
        out[provider]["models"] = lines
    return out


RUBRIC_LIMIT = 20_000


def _rubric(project, value):
    """The user's rubric: the text itself, or a file in the project that holds it."""
    if not isinstance(value, str) or not value.strip():
        return ""
    text = value.strip()
    if "\n" not in text and len(text) < 260:
        candidate = Path(text) if Path(text).is_absolute() else Path(project) / text
        try:
            if candidate.is_file() and candidate.resolve().is_relative_to(Path(project).resolve()):
                text = candidate.read_text(encoding="utf-8", errors="replace")
        except OSError:
            pass
    return text[:RUBRIC_LIMIT]


def team_verify_model(args):
    return models.verify(args["provider"], args["model"], args.get("effort"))


@_serialized
def team_start(args):
    project = _project(args)
    mode = args.get("mode") or "work"
    if mode not in ("work", "review"):
        raise ValueError("mode must be 'work' or 'review'.")
    if not isinstance(args.get("task"), str) or not args["task"].strip():
        raise ValueError("task is required: the approved plan, written for the worker.")
    if not isinstance(args.get("quota_fallback", True), bool):
        raise ValueError("quota_fallback must be true or false")
    inputs = args.get("review_inputs", [])
    if not isinstance(inputs, list) or not all(isinstance(p, str) and p for p in inputs):
        raise ValueError("review_inputs must be a list of project-relative paths")
    jobs.assert_idle(project)
    team, _ = config.load(project)
    if isinstance(args.get("team"), dict):
        for member, item in args["team"].items():
            if member in config.MEMBERS and isinstance(item, dict):
                team[member] = config.validate_member({**team[member], **item})
    task = {"instructions": args["task"].strip(), "criteria": args.get("criteria") or [],
            "paths": args.get("paths") or [], "images": args.get("images") or [],
            "review": args.get("review", True) is not False, "time_limit_minutes": args.get("time_limit_minutes") or 60,
            "mode": mode, "rubric": _rubric(project, args.get("rubric")),
            "quota_fallback": args.get("quota_fallback", True), "review_inputs": inputs,
            "updates": "end" if args.get("updates") == "end" else "milestones"}
    lead, handoff = history.bind(project, args.get('lead'))
    state = jobs.create(project, task, team)
    state['lead'], state['handoff'] = lead, handoff
    state["pending"] = {"action": "work" if mode == "work" else "review"}
    jobs.save(project, state)
    jobs.launch(project, state)
    return {"job_id": state["id"], "status": jobs.load(project, state['id'])['status'], "team": team,
            'handoff': state['handoff'],
            "next": "Tell the user in one line that the team is working, then call team_wait with this job_id "
                    "(leave `seconds` out); it returns when the round is done."}


def _updates(project, job_id):
    return store.read_json(jobs.job_dir(project, job_id) / "updates.json", {}) or {}


def _when(text):
    try:
        moment = datetime.fromisoformat(str(text).replace("Z", "+00:00"))
    except ValueError:
        return None
    return moment if moment.tzinfo else moment.replace(tzinfo=timezone.utc)


def _progress_line(state, last):
    """One line for the client's progress display, built from the job's own events; no model involved."""
    zh = any("一" <= ch <= "鿿" for ch in state["task"].get("instructions", ""))
    if state["status"] == "queued":
        head = "排队中" if zh else "queued"
    else:
        role = "reviewer" if state["status"] == "reviewing" else "worker"
        member = state.get("active_members", {}).get(role, state["team"][role])
        started = _when((state["rounds"][-1] if state["rounds"] else {}).get("started"))
        minutes = int((datetime.now(timezone.utc) - started).total_seconds() // 60) if started else 0
        number = state["round"] or 1
        if zh:
            head = f"{'评审' if role == 'reviewer' else '执行'} · {member['provider']} {member['model']} · 第 {number} 轮 · 已 {minutes} 分钟"
        else:
            head = f"{role} · {member['provider']} {member['model']} · round {number} · {minutes} min"
    detail = " ".join(str(last or "").split())
    return head + (" · " + (detail[:117] + "…" if len(detail) > 120 else detail) if detail else "")


def team_wait(args):
    """Block until the round ends, a worker/reviewer reports a stage (when updates are on), or WAIT_MAX passes.
    Waiting is the lead's main cost: every return re-sends its whole conversation, so it returns only for
    things worth telling the user. Live progress goes to the client as progress notifications (no tokens)."""
    project = _project(args)
    job_id = args["job_id"]
    wait = WAIT_MAX if not args.get("seconds") else max(1, min(int(args["seconds"]), WAIT_MAX))
    cursor = int(args.get("since") or 0)
    cancel, token = getattr(_CALL, "cancel", None), getattr(_CALL, "token", None)
    start = time.monotonic()
    path = jobs.job_dir(project, job_id) / "events.jsonl"
    state = jobs.check(project, jobs.load(project, job_id))
    relay = state["task"].get("updates", "milestones") == "milestones"
    seen = max(cursor, int(_updates(project, job_id).get("reported", 0)))
    position, pending, phase, last_activity = cursor, [], None, ""
    sent_line, sent_at = None, 0.0
    while True:
        state = jobs.check(project, jobs.load(project, job_id))
        events, position_after = store.read_jsonl(path, position)
        for offset, event in enumerate(events):
            index = position + offset + 1
            kind, text = event.get("kind"), str(event.get("text", ""))
            if kind == "provider_switch" and index > seen:
                phase = {"kind": kind, "role": event.get("who"), "text": text, "time": event.get("time")}
                last_activity = text
            elif kind in ("milestone", "decision"):
                last_activity = ("【需要决定】" if kind == "decision" else "【阶段】") + text
                if index > seen:
                    pending.append({"kind": kind, "role": event.get("who"), "text": text, "time": event.get("time")})
            elif (kind == "status" and event.get("who") == "reviewer" and "started reviewing" in text
                  and state["task"].get("mode") != "review"):
                if index > seen:
                    phase = {"kind": "phase", "role": "reviewer", "text": text, "time": event.get("time")}
            elif kind != "status" and text:
                last_activity = text
        position = position_after
        now = time.monotonic()
        if state["status"] not in jobs.ACTIVE or now - start >= wait or (cancel and cancel.is_set()):
            break
        if relay and (phase or pending):
            updates = _updates(project, job_id)
            if updates.get("round") != state["round"]:
                updates = {"round": state["round"], "wakes": 0, "last": 0, "reported": updates.get("reported", 0)}
            spaced = time.time() - float(updates.get("last", 0)) >= MILESTONE_GAP
            room = updates.get("wakes", 0) < MILESTONE_CAP
            if phase or (pending and spaced and room):
                updates.update(last=time.time(), reported=position,
                               wakes=updates.get("wakes", 0) + (1 if pending and not phase else 0))
                store.write_json(jobs.job_dir(project, job_id) / "updates.json", updates)
                items = ([phase] if phase else []) + pending
                return {"job_id": job_id, "status": state["status"], "round": state["round"], "since": position,
                        "update": items, "queued_instructions": jobs.queued_any(project, job_id),
                        "next": UPDATE_NEXT}
            if pending and not room:
                pending = []  # Over this round's budget: they stay in the progress line and the final report.
        if token is not None:
            line = _progress_line(state, last_activity)
            if line != sent_line or now - sent_at >= HEARTBEAT:
                sent_line, sent_at = line, now
                _notify({"progressToken": token, "progress": int(now - start), "message": line})
        if cancel:
            cancel.wait(1)
        else:
            time.sleep(1)
    events, cursor = store.read_jsonl(path, cursor)
    lines = [f"[{e['time'][11:19]}] {e['who']}: {e['text']}" for e in events if e.get("kind") not in ("milestone", "decision")]
    reply = {"job_id": job_id, "status": state["status"], "round": state["round"], "since": cursor}
    if state["status"] in jobs.ACTIVE:
        # Only what still needs delivering; the full list (up to 100 long instructions) comes with the result.
        reply.update(waited_seconds=int(time.monotonic() - start), latest=lines[-3:],
                     queued_instructions=jobs.queued_any(project, job_id), next=WAIT_AGAIN)
        return reply
    reply['instructions'] = jobs.instructions(project, job_id)
    reply["progress"] = lines[-5:]  # The round report below carries the substance.
    reply["stages"] = [f"[{e['who']}] {e['text']}" for e in events if e.get("kind") in ("milestone", "decision")][-12:]
    reply.update(result=_round_report(state), changes=state.get('changes') or
                 {'status': 'unknown', 'files': [], 'reason': 'Legacy job has no terminal measurement.'},
                 handoff=state.get('handoff') or {'status': 'unavailable', 'reason': 'Legacy job has no verified binding.'},
                 evidence=state.get('evidence', []), evidence_error=state.get('evidence_error'))
    if state["status"] == "awaiting_lead":
        reply["result"] = _round_report(state)
        reply["next"] = NEXT_STEP.format(left=reply["result"]["rounds_left"] if reply["result"] else 0)
    elif state["status"] == "failed":
        reply["error"] = state.get("error")
        reply["result"] = _round_report(state)
    return reply


@_serialized
def team_revise(args):
    project = _project(args)
    state = jobs.check(project, jobs.load(project, args["job_id"]))
    if state["status"] in jobs.ACTIVE:
        raise ValueError("the job is still running.")
    jobs.assert_idle(project)
    if state["status"] in ("finished",):
        raise ValueError("this job is finished; start a new one.")
    if state["round"] >= jobs.MAX_ROUNDS:
        raise ValueError(f"already {jobs.MAX_ROUNDS} rounds; ask the user how to proceed or start a new job.")
    if not isinstance(args.get("instructions"), str) or not args["instructions"].strip():
        raise ValueError("instructions are required: which findings to fix and how.")
    if state["task"].get("mode") == "review":
        raise ValueError("this was a review-only job; start a work job instead.")
    (jobs.job_dir(project, state["id"]) / "cancel").unlink(missing_ok=True)
    state["pending"] = {"action": "revise", "instructions": args["instructions"].strip(), "images": args.get("images") or []}
    state["status"] = "queued"
    state.update(pid=None, launch_owner=os.getpid(), error=None)
    # Remove the previous round's runner ID before publishing the new reservation.
    (jobs.job_dir(project, state['id']) / 'spawned.pid').unlink(missing_ok=True)
    jobs.save(project, state)
    jobs.launch(project, state)
    return {"job_id": state["id"], "status": jobs.load(project, state['id'])['status'], "round": state["round"] + 1,
            "next": "Call team_wait with this job_id (leave `seconds` out)."}


def team_cancel(args):
    project = _project(args)
    state, requested = jobs.request_cancel(project, args["job_id"])
    note = ("Cancellation requested. Use team_wait for the terminal status and measured changes." if requested
            else "This round had already ended when the cancellation request arrived.")
    return {"job_id": state["id"], "status": state["status"], "requested": requested,
            "already_terminal": not requested, "note": note}


@_serialized
def team_steer(args):
    project = _project(args)
    state = jobs.check(project, jobs.load(project, args['job_id']))
    if state['status'] not in jobs.ACTIVE or jobs.cancelled(project, state['id']):
        raise ValueError('job is not accepting instructions; it ended or cancellation was requested')
    if (jobs.job_dir(project, state['id']) / 'role-closed').exists():
        raise ValueError('active role is finalizing; wait for the next phase or use revise after completion')
    text = args.get('instructions')
    if not isinstance(text, str) or not text.strip() or len(text) > 8000:
        raise ValueError('instructions must contain 1-8000 characters')
    delivery = args.get('delivery', 'immediate')
    if delivery not in ('immediate', 'after_call'):
        raise ValueError('delivery must be immediate or after_call')
    items = jobs.instructions(project, state['id'])
    if len(items) >= 100:
        raise ValueError('instruction limit (100 per job) reached')
    role = 'reviewer' if state['status'] == 'reviewing' or state['task'].get('mode') == 'review' else 'worker'
    target_round = state['round'] + 1 if role == 'worker' and state['status'] == 'queued' else state['round'] or 1
    item = {'id': jobs.new_id(), 'text': text.strip(), 'delivery': delivery, 'status': 'queued', 'role': role,
            'round': target_round, 'created': store.now()}
    items.append(item)
    store.write_json(jobs.job_dir(project, state['id']) / 'instructions.json', items)
    return {'job_id': state['id'], 'instruction': item,
            'note': 'Queued. team_wait reports delivered only after runtime activity in the continued call.'}


def team_evidence(args):
    project = _project(args)
    state = jobs.load(project, args['job_id'])
    return {'job_id': state['id'], 'artifacts': evidence.listing(project, state['id']),
            'note': 'Durable job artifacts; retained after browser close and team_finish.'}


def team_diff(args):
    project = _project(args)
    state = jobs.load(project, args["job_id"])
    folder = jobs.job_dir(project, state["id"])
    base = folder / "preimage-1.gz"
    if not base.exists():
        return {"job_id": state["id"], "files": [], "diff": ""}
    tracked, other = project_changes.compare(project, project_changes.load(base))
    if args.get("path"):
        wanted = args["path"].replace("\\", "/")
        tracked = {k: v for k, v in tracked.items() if k == wanted}
        other = [o for o in other if o["path"] == wanted]
    files, diff = runner._diff(project, tracked, other, limit=int(args.get("limit") or 60_000))
    return {"job_id": state["id"], "files": files, "diff": diff,
            "note": "All changes since the job started (relative to the project before round 1)."}


def team_undo(args):
    project = _project(args)
    state = jobs.check(project, jobs.load(project, args["job_id"]))
    if state["status"] in jobs.ACTIVE:
        raise ValueError("cancel the job first.")
    result = runner.undo(project, state)
    state["undone"] = {"time": store.now(), **result}
    jobs.save(project, state)
    return result


def team_finish(args):
    project = _project(args)
    state = jobs.check(project, jobs.load(project, args["job_id"]))
    if state["status"] in jobs.ACTIVE:
        raise ValueError("the job is still running.")
    outcome = args.get("outcome") or "accepted"
    if outcome not in ("accepted", "rejected", "undone"):
        raise ValueError("outcome must be accepted, rejected or undone.")
    state["finished"] = {"outcome": outcome, "note": args.get("note") or "", "time": store.now()}
    state["status"] = "finished"
    jobs.save(project, state)
    record, readable = timeline.write(project, state)
    return {"job_id": state["id"], "status": "finished", "outcome": outcome, "transcript": record,
            "readable": readable, "note": "One time-ordered record of the lead, worker and reviewer sessions."}


def team_history(args):
    project = _project(args)
    if args.get("key"):
        key = args["key"]
        offset = int(args.get("offset") or 0)
        limit = int(args.get("max_chars") or 30_000)
        if key.startswith("team-"):
            path = Path(project) / memory.transcript_path(key)
            items, _ = store.read_jsonl(path)
            messages = [i for i in items if "meta" not in i]
        else:
            for desc, path in history.sessions(project):
                if desc["id"] == key:
                    messages = history.session_messages(project, desc, path)
                    break
            else:
                raise ValueError("unknown history key; call team_history without key to list them.")
        page, used = [], 0
        for message in messages[offset:]:
            if page and used + len(message["text"]) > limit:
                break
            page.append(message)
            used += len(message["text"])
        return {"key": key, "offset": offset, "messages": page, "total": len(messages),
                "next_offset": offset + len(page) if offset + len(page) < len(messages) else None,
                "note": "Verbatim. Thinking omitted; tool calls condensed; images saved under "
                        ".workbench/transcripts/images/."}
    listing = [{"key": desc["id"], "client": desc["provider"], "title": (desc.get("title") or "")[:80],
                "updated": desc.get("updated_at")} for desc, _ in history.sessions(project)[:40]]
    listing += [{"key": "team-" + s["id"], "client": "multi-agent-bot", "title": s["task"]["instructions"][:80],
                 "updated": s.get("updated")} for s in jobs.list_jobs(project)[:20] if s.get("finished")]
    return {"project": project, "conversations": listing}


# ---- schemas ----------------------------------------------------------------------------------------

_PROJECT = {"type": "string", "description": "Project folder. Default: the folder the client was started in."}
_JOB = {"type": "string", "description": "Job id returned by team_start."}
_MEMBER = {"type": "object", "properties": {"provider": {"type": "string", "enum": ["claude", "codex"]},
                                            "model": {"type": "string"}, "effort": {"type": "string"}}}


def _schema(props, required=()):
    return {"type": "object", "properties": {"project": _PROJECT, **props}, "required": list(required)}


TOOLS = [
    ("team_status", team_status, "Show the team (worker and reviewer: company, model, effort), whether Claude Code "
     "and Codex are installed, and recent jobs in this project. Call this first.", _schema({})),
    ("team_configure", team_configure, "Change the worker or the reviewer: company (provider claude=Anthropic, "
     "codex=OpenAI), model and effort. scope 'global' sets the default for all projects, 'project' only this one. "
     "reset=true removes the setting at that scope.",
     _schema({"member": {"type": "string", "enum": ["worker", "reviewer"]},
              "provider": {"type": "string", "enum": ["claude", "codex"]}, "model": {"type": "string"},
              "effort": {"type": "string", "description": "default, low, medium, high, xhigh or max"},
              "scope": {"type": "string", "enum": ["global", "project"]}, "reset": {"type": "boolean"}},
             ["member"])),
    ("team_models", team_models, "List selectable models. OpenAI: the real catalog of the user's Codex account. "
     "Anthropic: the documented list for the installed Claude Code (it cannot list models itself).",
     _schema({"provider": {"type": "string", "enum": ["claude", "codex"]}, "refresh": {"type": "boolean"}})),
    ("team_verify_model", team_verify_model, "Make one tiny real call to check a model works for the user's account "
     "and see which model actually answered. Uses a little quota; only call when the user wants it checked.",
     _schema({"provider": {"type": "string", "enum": ["claude", "codex"]}, "model": {"type": "string"},
              "effort": {"type": "string"}}, ["provider", "model"])),
    ("team_start", team_start, "Start a background job AFTER the user approved your plan. mode 'work': the worker "
     "edits the project, then the reviewer checks it. mode 'review': only the reviewer checks the current state "
     "(e.g. changes you made yourself). Returns at once with a job_id; then call team_wait. The worker receives "
     "your conversation only when an exact project session is bound; otherwise handoff explains why unavailable.",
     _schema({"task": {"type": "string", "description": "The approved plan: goal, steps, constraints."},
              "review_inputs": {"type": "array", "items": {"type": "string"},
                                "description": "Additional ignored dependencies, fixtures or builds to copy privately into the review checkout. Project-relative paths."},
              "quota_fallback": {"type": "boolean", "description": "On confirmed quota exhaustion, continue with the other provider once per role per round (default true)."},
              'lead': {'type': 'object', 'properties': {'provider': {'type': 'string', 'enum': ['codex', 'claude']},
                       'id': {'type': 'string'}}, 'required': ['provider', 'id'],
                       'description': 'Exact current host session ID. Never guess or select the newest conversation.'},
              "criteria": {"type": "array", "items": {"type": "string"}, "description": "Acceptance criteria."},
              "rubric": {"type": "string", "description": "The user's rubric / 评分表, as text or as the path of a "
                         "file in the project. Omit when the user gave none: the reviewer then drafts its own."},
              "updates": {"type": "string", "enum": ["milestones", "end"],
                          "description": "milestones (default): team_wait also returns when the worker or reviewer "
                          "reports a stage, so you can tell the user in one line. end: only when the round ends."},
              "paths": {"type": "array", "items": {"type": "string"}, "description": "Files or folders to focus on."},
              "images": {"type": "array", "items": {"type": "string"}, "description": "Image files to show them."},
              "mode": {"type": "string", "enum": ["work", "review"]},
              "review": {"type": "boolean", "description": "false skips the reviewer (default true)."},
              "time_limit_minutes": {"type": "integer", "description": "Per call, 1-240 (default 60)."},
              "team": {"type": "object", "properties": {"worker": _MEMBER, "reviewer": _MEMBER},
                       "description": "Override the team for this job only."}}, ["task"])),
    ("team_wait", team_wait, "Wait for a job: blocks until the round is complete and then returns the worker's "
     "report, changed files and the reviewer's verdict and findings. It also returns early with `update` when "
     "the worker or reviewer reports a stage or the review starts: tell the user in one line, then wait again. "
     "If the client's time limit comes first it returns a short still-running reply; call it again with `since`. "
     "Leave `seconds` out.",
     _schema({"job_id": _JOB, "seconds": {"type": "integer"}, "since": {"type": "integer"}}, ["job_id"])),
    ("team_revise", team_revise, "Send the worker back for another round (it resumes its own session) with the "
     "findings you accepted and how to fix them; the reviewer checks again. Max 3 rounds per job.",
     _schema({"job_id": _JOB, "instructions": {"type": "string"},
              "images": {"type": "array", "items": {"type": "string"}}}, ["job_id", "instructions"])),
    ("team_cancel", team_cancel, "Stop a running job.", _schema({"job_id": _JOB}, ["job_id"])),
    ('team_steer', team_steer, 'Queue instructions for the active role in this round. Immediate corrections '
     'interrupt its CLI and running commands. after_call leaves the process running. The role can finish '
     'its call voluntarily after a costly batch to receive new instructions. Otherwise delivery waits for '
     'normal completion. Continuation uses the exact session; inspect team_wait for delivery.',
     _schema({'job_id': _JOB, 'instructions': {'type': 'string', 'maxLength': 8000},
              'delivery': {'type': 'string', 'enum': ['immediate', 'after_call'], 'default': 'immediate'}},
             ['job_id', 'instructions'])),
    ('team_evidence', team_evidence, 'List persistent clickable job evidence: measured changes, reports, diffs and '
     'browser screenshots. Files survive browser close and finish.', _schema({'job_id': _JOB}, ['job_id'])),
    ("team_diff", team_diff, "Show the unified diff of everything the job changed (optionally one path).",
     _schema({"job_id": _JOB, "path": {"type": "string"}, "limit": {"type": "integer"}}, ["job_id"])),
    ("team_undo", team_undo, "Restore all text files the job changed to how they were before it started. Binary "
     "or very large files are listed as not restorable. Ask the user before undoing.",
     _schema({"job_id": _JOB}, ["job_id"])),
    ("team_finish", team_finish, "Close a job after telling the user the outcome. Saves one time-ordered verbatim record "
     "of the lead's conversation, the worker's and reviewer's own sessions and the team's steps (.jsonl and .md).",
     _schema({"job_id": _JOB, "outcome": {"type": "string", "enum": ["accepted", "rejected", "undone"]},
              "note": {"type": "string"}}, ["job_id"])),
    ("team_history", team_history, "Without key: list this project's conversations in Claude Code, Codex and team "
     "jobs. With key: read one verbatim (user text and image paths, replies, condensed tool calls; no thinking), "
     "paged by offset.",
     _schema({"key": {"type": "string"}, "offset": {"type": "integer"}, "max_chars": {"type": "integer"}})),
]
_BY_NAME = {name: fn for name, fn, _, _ in TOOLS}
# MCP tool annotations: clients may let read-only tools run without asking, and warn before destructive ones.
READ_ONLY = {"team_status", "team_models", "team_wait", "team_diff", "team_history", 'team_evidence'}
DESTRUCTIVE = {"team_undo"}


def _annotations(name):
    return {"readOnlyHint": name in READ_ONLY, "destructiveHint": name in DESTRUCTIVE,
            "idempotentHint": name in READ_ONLY, "openWorldHint": False}


# ---- protocol ---------------------------------------------------------------------------------------

def _reply(mid, result=None, error=None):
    message = {"jsonrpc": "2.0", "id": mid}
    message["error" if error else "result"] = error or result
    return message


_NESTED = None


def _nested():
    """Inside a worker or reviewer of a running job this server offers no tools, so teams never nest."""
    global _NESTED
    if _NESTED is None:
        _NESTED = jobs.inside_runner()
    return _NESTED


def handle(message):
    method, mid = message.get("method"), message.get("id")
    if method == "initialize":
        version = (message.get("params") or {}).get("protocolVersion") or PROTOCOL
        return _reply(mid, {"protocolVersion": version, "capabilities": {"tools": {}},
                            "serverInfo": {"name": "multi-agent-bot", "version": VERSION},
                            "instructions": "Team tools for the lead: plan with the user, get approval, then "
                                            "team_start -> team_wait -> judge the review -> team_revise or team_finish."})
    if method == "ping":
        return _reply(mid, {})
    if method == "tools/list":
        if _nested():
            return _reply(mid, {"tools": []})
        return _reply(mid, {"tools": [{"name": n, "description": d, "inputSchema": s, "annotations": _annotations(n)}
                                      for n, _, d, s in TOOLS]})
    if method == "tools/call":
        params = message.get("params") or {}
        fn = _BY_NAME.get(params.get("name"))
        if fn and _nested():
            return _reply(mid, {"isError": True, "content": [{"type": "text", "text":
                "multi-agent-bot tools are disabled inside a team job's worker or reviewer."}]})
        if not fn:
            return _reply(mid, error={"code": -32602, "message": f"unknown tool {params.get('name')}"})
        try:
            arguments = params.get("arguments") or {}
            if params.get("name") == 'team_start':
                # Codex sends the actual thread in per-call metadata on supported hosts.
                # One MCP connection can outlive the chat or be shared by several chats.
                thread = (params.get('_meta') or {}).get('threadId')
                if isinstance(thread, str) and thread:
                    host_lead = {'provider': 'codex', 'id': thread}
                    explicit = arguments.get('lead')
                    if explicit is not None and explicit != host_lead:
                        raise ValueError('lead conflicts with the current host thread ID')
                    arguments = {**arguments, 'lead': host_lead}
            result = fn(arguments)
            # Compact JSON: every tool result stays in the lead's context and is re-sent with each later request.
            text = json.dumps(result, ensure_ascii=False, separators=(",", ":"))
            return _reply(mid, {"content": [{"type": "text", "text": text}]})
        except (ValueError, KeyError, RuntimeError, OSError) as error:
            return _reply(mid, {"isError": True, "content": [{"type": "text", "text": f"{type(error).__name__}: {error}"}]})
        except Exception as error:  # Keep the server alive; report the failure to the lead.
            detail = traceback.format_exc(limit=3)
            return _reply(mid, {"isError": True, "content": [{"type": "text", "text": f"internal error: {error}\n{detail}"}]})
    if mid is not None:
        return _reply(mid, error={"code": -32601, "message": f"method not found: {method}"})
    return None


def _send(message):
    if _OUT is not None and message is not None:
        with _OUT_LOCK:
            _OUT.write(json.dumps(message, ensure_ascii=False).encode("utf-8") + b"\n")
            _OUT.flush()


def _notify(params):
    _send({"jsonrpc": "2.0", "method": "notifications/progress", "params": params})


def _call_in_thread(message, cancel):
    params = message.get("params") or {}
    _CALL.cancel, _CALL.token = cancel, (params.get("_meta") or {}).get("progressToken")
    try:
        _send(handle(message))
    finally:
        _CALL.cancel = _CALL.token = None


def serve(stdin=None, stdout=None):
    """Tool calls run on their own threads, so a long team_wait never blocks team_cancel or a cancellation."""
    global _OUT
    stdin = stdin or sys.stdin.buffer
    _OUT = stdout or sys.stdout.buffer
    running, cancels = [], {}
    for raw in stdin:
        raw = raw.strip()
        if not raw:
            continue
        try:
            message = json.loads(raw)
        except ValueError:
            _send(_reply(None, error={"code": -32700, "message": "parse error"}))
            continue
        for m in message if isinstance(message, list) else [message]:
            if not isinstance(m, dict):
                continue
            if m.get("method") == "notifications/cancelled":
                event = cancels.get((m.get("params") or {}).get("requestId"))
                if event:
                    event.set()
            elif m.get("method") == "tools/call" and m.get("id") is not None:
                cancels[m["id"]] = threading.Event()
                worker = threading.Thread(target=_call_in_thread, args=(m, cancels[m["id"]]), daemon=True)
                worker.start()
                running.append(worker)
            else:
                _send(handle(m))
        running = [w for w in running if w.is_alive()]
    for worker in running:  # Input ended: finish the calls already received before exiting.
        worker.join()
