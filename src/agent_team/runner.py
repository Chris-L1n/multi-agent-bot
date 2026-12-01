"""Runs one step of a job in the background: the worker (first round or a revision), then the reviewer."""
import difflib
import json
import os
import subprocess
import threading
import time
import traceback
import uuid
from contextlib import nullcontext
from pathlib import Path

from workbench import claude_cli, codex, project_changes, workspace
from workbench.limits import QuotaExhausted

from . import config, evidence, history, jobs, review_workspace, store

STRING = {"type": "string"}


def _object(props):
    return {"type": "object", "properties": props, "required": list(props), "additionalProperties": False}


WORK_SCHEMA = _object({
    "summary": STRING,
    "verification": STRING,
    "verification_runs": {"type": "array", "items": _object({
        "inputs": STRING, "scope": STRING, "environment": STRING,
        "check": STRING, "result": STRING, "evidence": STRING,
    })},
    "open_issues": {"type": "array", "items": STRING},
    "rebuttals": {"type": "array", "items": _object({"finding": {"type": "integer"}, "reason": STRING})},
})
# The rubric comes first so the reviewer plans its standard before it judges.
REVIEW_SCHEMA = _object({
    "rubric": {"type": "array", "items": _object({
        "criterion": STRING,
        "source": {"type": "string", "enum": ["user", "task", "reviewer"]},
        "check": STRING,
        "verification_source": {"type": "string", "enum": ["independent", "artifact", "both", "none"]},
        "result": {"type": "string", "enum": ["met", "partly", "not_met", "not_checked"]},
        "evidence": STRING})},
    "out_of_scope": {"type": "array", "items": STRING},
    "verdict": {"type": "string", "enum": ["pass", "concerns", "fail"]},
    "summary": STRING,
    "findings": {"type": "array", "items": _object({
        "severity": {"type": "string", "enum": ["blocker", "major", "minor"]},
        "file": STRING, "issue": STRING, "evidence": STRING, "suggestion": STRING})},
})

LANGUAGE = ("Write every text field in the language the user writes in (look at the user's messages in "
            "the conversation history and the task; default to Chinese if the user writes Chinese).")
# The user only sees the lead while a job runs; these marked lines are what the lead relays to them.
MILESTONE_MARK, DECISION_MARK = "【阶段】", "【需要决定】"
MILESTONES = (
    f"PROGRESS LINES: the user sees nothing of your work until the end except these lines. Each time you finish "
    f"a meaningful stage or reach an interim conclusion (not every command), write a message containing one line "
    f"that starts with `{MILESTONE_MARK}` and says in one sentence what is now done or concluded and what comes "
    f"next. If something can only be settled by the user, write a line starting with `{DECISION_MARK}` with the "
    f"question, then continue with the most reasonable assumption and say which one. Usually 3-6 such lines per "
    f"round; never put them only inside the final JSON. ")
WORKER_SYSTEM = (
    "You are the WORKER of a three-role team (lead, worker, reviewer). The lead talks with the user, planned "
    "this task and the user approved it. Work directly in the current directory, which is the user's real "
    "project: read the relevant files, edit code or documents, and run scripts or tests when useful to check "
    "the result. Keep existing work; change only what the task needs; never touch files outside the project; "
    "do not delete unrelated files. In a revision round, fix the review findings the lead accepted (listed in "
    "`instructions`); if you think a finding is wrong, explain why in `rebuttals` with checkable evidence. "
    "Use the approved verification plan. While inputs are changing, run focused checks: for bug fixes, "
    "reproduce the failure and test the fix; for UI changes, inspect the affected states at the agreed widths. "
    "When full acceptance is needed, its assigned owner runs it once on the integrated candidate. If that "
    "check is already running on matching inputs, wait for its result. Preserve "
    "failures and the user's explicit requirements for repeated or independent runs. If relevant inputs change "
    "during or after a run, identify the superseded results and validate the affected scope on the new candidate. "
    "A required final full run must cover the candidate actually delivered. "
    "Never claim to have run something you did not run. Report: `summary` = what you changed; "
    "`verification` = what you ran and its actual results (or 'not run'). In `verification_runs`, give one "
    "entry per significant reusable check, or [] when none exists. Identify the actual inputs checked (commit "
    "plus relevant uncommitted or untracked changes, or digests of the inputs/artifact), scope, relevant "
    "environment and options, command or inspection performed, actual result, and where to open the original "
    "evidence. Give paths relative to a stated root; exclude secrets. Mark unknown details explicitly. "
    "`open_issues` = anything unfinished "
    "or needing the user's decision. If a `user_rubric` is given, it is how the result will be judged: meet "
    "every item. You are already part of a team job: never start, revise, undo or "
    "configure another multi-agent-bot job, and do not use the multi-agent-bot skills. " + MILESTONES + LANGUAGE)
REVIEWER_SYSTEM = (
    "You are the REVIEWER of a three-role team (lead, worker, reviewer). Your job is to find out whether the "
    "result really achieves what the user wants, and to prove it. Work in three steps.\n"
    "1. RUBRIC. If `user_rubric` is given, it is the standard: include every item in its own wording "
    "(source 'user'). Add each acceptance criterion (source 'task'). Then think as a demanding expert in this "
    "kind of deliverable about what 'done well' means for THIS goal and add the items that matter (source "
    "'reviewer'): every requirement the user stated or clearly implied in the conversation; correctness "
    "including edge cases and invalid input; what the end user actually experiences (for a page or app: each "
    "control, state and message they will see; for a CLI or API: inputs, outputs, errors); robustness and "
    "safety where relevant; fit with the project's existing conventions. Keep it to the items that decide "
    "quality here (usually 5-12), each one checkable. Put what you deliberately do not judge in "
    "`out_of_scope` (taste, features nobody asked for, gold-plating). In a later round keep your rubric, "
    "re-check it and add items only for new changes.\n"
    "2. VERIFY each item against the actual deliverable. Open original evidence before relying on a prior "
    "run. Match its inputs (including relevant uncommitted or untracked changes), scope, environment, options "
    "and result against the candidate under review. A report summary or commit alone does not establish this. "
    "Reuse matching, trustworthy evidence. Independently exercise high-risk behavior and recheck items where "
    "evidence is missing, stale, contradictory, or insufficient. Run the full acceptance yourself if the "
    "user requires an independent run, the plan assigns it to you, or smaller checks cannot establish a "
    "required result. For UI behavior use the real browser on the affected flows and requested widths, "
    "inspect screenshots, and try the relevant input and error states. If a tool or dependency is unavailable, "
    "record the limitation and use another check if it can verify the item. Work from the supplied review "
    "workspace and its supplied content digest; use copy-relative paths to inspect the deliverable and "
    "the reported evidence root for separate logs. Keep the project read-only. For each rubric item "
    "record what you did in `check` and cite the file, original run or observed output in `evidence`. Set "
    "`verification_source` to independent for your own checks, artifact for inspected prior evidence, both "
    "for a combination, or none when unverified. Use `not_checked` when the evidence cannot establish a result.\n"
    "3. VERDICT from the rubric: pass = every item met; concerns = usable but some item partly or not met; "
    "fail = a core requirement not met. Every item that needs work becomes a finding with severity (blocker = "
    "task not done or wrong result; major = a requirement or criterion not met, or a real bug; minor = small "
    "issue), `evidence` and a concrete `suggestion`. Prefer concrete, checkable problems over taste. Never "
    "claim to have run something you did not run. " + MILESTONES + LANGUAGE)


def milestone_lines(text):
    """The marked progress lines of one message: [(kind, text)], kind 'milestone' or 'decision'."""
    found = []
    for line in str(text or "").splitlines():
        line = line.strip().lstrip("-*> ").strip()
        for mark, kind in ((MILESTONE_MARK, "milestone"), (DECISION_MARK, "decision")):
            if line.startswith(mark) and line[len(mark):].strip():
                found.append((kind, line[len(mark):].strip().lstrip(":：").strip()[:400]))
    return found


PLUGIN = ("multi-agent-bot@multi-agent-bot", "mcp__plugin_multi-agent-bot_team")  # Kept out of the worker's own session.
# Characters of the lead's conversation handed over verbatim; every step of that session re-sends them.
WORKER_HISTORY = 30_000
REVIEWER_HISTORY = 15_000
REVIEW_TOOLS = (*claude_cli.READ_TOOLS, "Bash", "PowerShell")


class Stopped(Exception):
    pass


def _watch_cancel(project, job_id, stop):
    while not stop.wait(.5):
        if jobs.cancelled(project, job_id):
            stop.set()


def _observer(project, job_id, who, provider=None):
    from workbench.project_context import _safe_file
    receipts_full = False

    def publish(kind, data):
        nonlocal receipts_full
        text = None
        if kind == "tool_result" and isinstance(data, dict):
            if receipts_full:
                return
            receipt = evidence.test_receipt(data)
            if receipt:
                if provider:
                    receipt["provider"] = provider
                try:
                    with jobs.transaction(project):
                        number = jobs.load(project, job_id)["round"] or 1
                        folder = evidence.folder(project, job_id)
                        name = f"round-{number}-{who}-tests.json"
                        path = folder / name
                        runs = []
                        if path.exists():
                            if not _safe_file(folder, path) or path.stat().st_size > evidence.ARTIFACT_BYTES:
                                raise ValueError("invalid test receipt file")
                            previous = json.loads(path.read_text(encoding="utf-8"))
                            if (not isinstance(previous, dict) or previous.get("role") != who
                                    or previous.get("round") != number or not isinstance(previous.get("runs"), list)):
                                raise ValueError("invalid test receipt record")
                            runs = previous["runs"]
                        if len(runs) < evidence.MAX_TEST_RECEIPTS:
                            runs.append(receipt)
                            evidence.put(project, job_id, name, json.dumps({
                                "role": who, "round": number, "runs": runs,
                                "max_runs": evidence.MAX_TEST_RECEIPTS}, indent=2))
                        receipts_full = len(runs) >= evidence.MAX_TEST_RECEIPTS
                except (OSError, ValueError, TimeoutError) as error:
                    text = f"Test receipt could not be saved: {error}"
        elif kind == "message" and isinstance(data, str):
            text = data
            for mark, line in milestone_lines(data):
                jobs.event(project, job_id, who, line, mark)
        elif kind == "tool" and isinstance(data, dict):
            text = f"{data.get('tool')}: {data.get('detail', '')}"
        elif kind == "tool_request" and isinstance(data, dict):
            if data.get("command"):
                text = "run: " + str(data["command"])
            elif data.get("changes"):
                text = "edit: " + ", ".join(c.get("path", "") for c in data["changes"] if isinstance(c, dict))
            elif data.get("query"):
                text = "search: " + str(data["query"])
            elif data.get("tool"):
                text = f"tool: {data.get('server', '')}.{data['tool']}"
        elif kind == "runtime_error":
            text = "error: " + str(data)
        if text and text.strip():
            jobs.event(project, job_id, who, " ".join(text.split())[:400])
    return publish


def _resolve_images(project, paths):
    found = []
    for raw in paths or []:
        path = Path(raw)
        path = path if path.is_absolute() else Path(project) / path
        if path.is_file():
            found.append(str(path))
    return found


def browser_mcp(project, job_id=None, evidence_root=None):
    """The reviewer's real browser (multi-agent-bot browser-mcp), when Edge or Chrome is installed."""
    from . import browser
    if not browser.find_browser():
        return None
    command = jobs._command()
    server = {"command": command[0], "args": command[1:] + ["browser-mcp", "--root", str(project)],
              "env": dict(jobs.OWN_INSTANCE)}
    if job_id:
        server['args'] += ['--job-id', job_id]
        if evidence_root is not None:
            server['args'] += ['--evidence-root', str(evidence_root)]
    if len(command) > 1:  # Running from source: the server needs to find this package.
        server["env"]["PYTHONPATH"] = str(Path(__file__).resolve().parents[1])
    return {"agent_browser": server}


def _call_once(project, job_id, member, who, system, material, schema, *, write, session, images, time_limit,
               stop, observer, control_project=None):
    """Run the worker or reviewer on its company's CLI and return its structured result."""
    effort = None if member["effort"] == "default" else member["effort"]
    extra = None if write else browser_mcp(project, job_id, evidence_root=control_project)
    try:
        if member["provider"] == "codex":
            prompt = system + "\n\nInput (JSON):\n" + json.dumps(material, ensure_ascii=False)
            with codex.observe_messages(observer):
                result = codex.run_schema(project, member["model"], effort, prompt, schema, stop,
                                          sandbox="workspace-write" if write else "read-only",
                                          time_limit=time_limit, session=session, images=images, full=write,
                                          mcp=extra, isolated_repo=control_project is not None)
        else:
            request = {"project": project, "model": member["model"], "effort": effort, "time_limit": time_limit,
                       "session": session, "images": images}
            with claude_cli.observe_messages(observer):
                if write:
                    # The worker is Claude Code as the user has it: settings, MCP, skills, auto permissions.
                    result = claude_cli._execute(request, stop, system, material, schema, project_bound=True,
                                                 full=True, exclude_plugin=PLUGIN)
                else:
                    result = claude_cli._execute(request, stop, system, material, schema, project_bound=True,
                                                 tools=REVIEW_TOOLS, allowed=REVIEW_TOOLS, permission="dontAsk",
                                                 mcp=extra, isolated_repo=control_project is not None)
    except Exception:
        if stop.is_set() and jobs.cancelled(control_project or project, job_id):
            raise Stopped()
        raise
    finally:
        stop.set()
    return result


def _call(project, job_id, member, who, system, material, schema, *, write, session, images, time_limit,
          control_project=None):
    """Deliver pending instructions between CLI calls. Only immediate corrections stop an active call."""
    import time
    job_project = control_project or project
    round_number = material.get("round") or jobs.load(job_project, job_id)["round"] or 1
    instruction_file = jobs.job_dir(job_project, job_id) / "instructions.json"
    deadline = time.monotonic() + time_limit
    ready = threading.Event()
    if session.get('resume') and session.get('id'):
        ready.set()
    base_observer = _observer(job_project, job_id, who, provider=member["provider"])
    while True:
        if jobs.cancelled(job_project, job_id):
            raise Stopped()
        instructions = jobs.instructions(job_project, job_id)
        batch = [i for i in instructions if i["role"] == who and i["status"] == "queued"]
        ids = {i['id'] for i in batch}
        payload = dict(material)
        payload["batch_checkpoint"] = {
            "path": str(instruction_file.resolve()),
            "match": {"role": who, "round": round_number, "status": "queued", "delivery": "after_call"},
            "exclude_ids": [item["id"] for item in batch],
            "guidance": (
                "At the end of a costly work or verification batch, after its commands and browser tasks have "
                "finished and evidence is saved, check this file once before starting another costly batch. "
                "Read only instruction metadata. If a row matches all 'match' fields and its id is absent "
                "from 'exclude_ids', end this CLI call naturally with the required structured report for "
                "work completed so far. State what remains unverified. The runner will resume this session "
                "with the new instructions. If the file is absent, unreadable, or has no match, continue "
                "normally. Never poll or modify the file. Short tasks need no extra check."
            ),
        }
        delivered = [{k: item[k] for k in ("id", "role", "round", "text")} for item in instructions
                     if item["status"] == "delivered"]
        if delivered:
            payload["delivered_instructions"] = delivered
            payload["instruction_precedence"] = (
                "These are the user's previously delivered corrections in chronological order. "
                "Worker corrections update the task and its acceptance criteria; reviewer corrections "
                "update how to verify it. On conflicting points the current revision follows older rounds; "
                "user corrections delivered during this round and new live instructions follow the revision.")
        if batch:
            payload['live_instructions'] = [{'id': i['id'], 'instruction': i['text']} for i in batch]
            payload['continuation'] = ('Apply these latest instructions now, continue this same round from current '
                                       'files. Check partial writes and effects of any interrupted tool before '
                                       'continuing; do not replay a completed action. Return one report covering '
                                       'all work in this round and how each instruction was adopted.')
        stop, done, interrupted = threading.Event(), threading.Event(), threading.Event()
        acknowledged = False

        def observe(kind, data):
            nonlocal acknowledged
            if kind == 'session' and isinstance(data, dict) and data.get('id'):
                if session.get('id') and session['id'] != data['id']:
                    raise RuntimeError('client changed session identity during continuation')
                session['id'] = data['id']
                ready.set()
            if ids and not acknowledged and ready.is_set() and kind in ('message', 'tool', 'tool_request', 'activity'):
                jobs.acknowledge(job_project, job_id, ids, session.get('id'))
                acknowledged = True
            base_observer(kind, data)

        def watch():
            while not done.wait(.1):
                if jobs.cancelled(job_project, job_id):
                    stop.set()
                    return
                if ready.is_set() and any(i['id'] not in ids and i.get('delivery', 'immediate') == 'immediate'
                                          for i in jobs.queued(job_project, job_id, who)):
                    interrupted.set()
                    stop.set()
                    return

        watcher = threading.Thread(target=watch, daemon=True)
        watcher.start()
        result, error = None, None
        try:
            remaining = int(deadline - time.monotonic())
            if remaining <= 0:
                raise TimeoutError('round time limit reached while applying live instructions')
            result = _call_once(project, job_id, member, who, system, payload, schema, write=write,
                                session=session, images=images, time_limit=remaining, stop=stop, observer=observe,
                                control_project=control_project)
        except Exception as exc:
            error = exc
        finally:
            done.set()
            watcher.join()
        with jobs.transaction(job_project):
            if jobs.cancelled(job_project, job_id):
                raise Stopped()
            pending = jobs.queued(job_project, job_id, who)
            if result is not None and ids and not acknowledged and not interrupted.is_set():
                raise RuntimeError('instructions remain queued: client did not confirm session and runtime activity')
            if (interrupted.is_set() or (result is not None and pending)) and ready.is_set():
                session['resume'] = True
                jobs.event(job_project, job_id, who, 'continuing same session with live instructions', 'status')
                continue
            if error:
                raise error
            if pending:
                raise RuntimeError('instructions remain queued: client did not confirm a resumable session')
            (jobs.job_dir(job_project, job_id) / 'role-closed').write_text(who, encoding='utf-8')
            return result


def _session(state, role, provider):
    """Resume this role's own saved session when it exists and the company did not change."""
    saved = state["sessions"].get(role)
    if saved and saved.get("provider") == provider and saved.get("id"):
        return {"id": saved["id"], "resume": True}, saved
    return _fresh_session(provider), None


def _fresh_session(provider):
    return {"id": str(uuid.uuid4()), "resume": False} if provider == "claude" else {"resume": False}


def _remember_session(state, role, provider, session, result):
    session_id = session.get("id") if provider == "claude" else result.get("thread_id") or session.get("id")
    if session_id:
        state["sessions"][role] = {"provider": provider, "id": session_id}


def _run_member(project, state, role, material, images, base=None):
    """A provider switch gets fresh context and the remainder of the original role deadline."""
    member = state.get("active_members", {}).get(role, state["team"][role])
    session, saved = _session(state, role, member["provider"])
    job_id = state["id"]
    write = role == "worker"
    if saved and not write:
        records = state.setdefault("role_sessions", {}).setdefault(role, [])
        bound = [r for r in records if r["id"] == saved["id"] and r["provider"] == saved["provider"]]
        if not bound:
            records.append({**saved, "model": member["model"], "round": max(1, state["round"] - 1),
                            "cwd": str(project)})
        if not any(Path(r["cwd"]) == review_workspace.checkout_path(project, job_id) for r in bound):
            session, saved = _fresh_session(member["provider"]), None
    deadline = time.monotonic() + _limit(state)
    if not saved:
        text, recent = _history(project, state, WORKER_HISTORY if write else REVIEWER_HISTORY)
        if text:
            material["conversation_history"] = text
        images = (images + recent)[:history.MAX_IMAGES + 4]
    fallback = state["task"].get("quota_fallback", True)
    while True:
        if jobs.cancelled(project, job_id):
            raise Stopped()
        result = {}
        with (nullcontext(Path(project)) if write else review_workspace.checkout(base)) as cwd:
            try:
                remaining = int(deadline - time.monotonic())
                if remaining <= 0:
                    raise TimeoutError("role time limit reached")
                result = _call(str(cwd), job_id, member, role, WORKER_SYSTEM if write else REVIEWER_SYSTEM,
                               material, WORK_SCHEMA if write else REVIEW_SCHEMA, write=write, session=session,
                               images=images, time_limit=remaining, **({} if write else {"control_project": project}))
                return result, member
            except QuotaExhausted as exc:
                if jobs.cancelled(project, job_id):
                    raise Stopped() from exc
                alternate = config.quota_alternate(state["team"], role, fallback, current=member)
                if not alternate or exc.provider != member["provider"]:
                    raise
                handoff = {"from": dict(member), "to": dict(alternate), "role": role, "time": store.now(),
                           "reason": str(exc), "window": exc.window, "resets_at": exc.resets_at}
            finally:
                _remember_session(state, role, member["provider"], session, result)
                identity = result.get("thread_id") or session.get("id")
                if identity:
                    record = {"id": identity, "provider": member["provider"], "model": member["model"],
                              "round": state["round"], "cwd": str(cwd)}
                    sessions = state.setdefault("role_sessions", {}).setdefault(role, [])
                    if record not in sessions:
                        sessions.append(record)
        rnd = state["rounds"][-1]
        rnd.setdefault("quota_handoffs", []).append(handoff)
        folder = jobs.job_dir(project, job_id)
        material["quota_handoff"] = {**handoff, "evidence_directory": str(folder / "evidence"),
                                     "continuation": "Inspect retained changes, receipts and partial actions. "
                                     "Continue the same role, scope and criteria. Never repeat an external action "
                                     "with an unknown outcome. Report any unresolved effects."}
        if write:
            before = project_changes.load(folder / f"preimage-{state['round']}.gz")
            tracked, other = project_changes.compare(project, before)
            files, diff = _diff(project, tracked, other)
            material["quota_handoff"].update(changed_files=files[:500], diff=diff)
        if saved and "conversation_history" not in material:
            text, recent = _history(project, state, WORKER_HISTORY if write else REVIEWER_HISTORY)
            if text:
                material["conversation_history"] = text
            images = (images + recent)[:history.MAX_IMAGES + 4]
        state.setdefault("active_members", {})[role] = alternate
        jobs.save(project, state)
        jobs.event(project, job_id, role, f"{member['provider']} quota exhausted; switching to "
                   f"{alternate['provider']} {alternate['model']} in this round", "provider_switch")
        member = alternate
        session = _fresh_session(member["provider"])
        fallback = False


def _diff(project, tracked, other, limit=40_000):
    parts, files = [], []
    for name, (before, after) in tracked.items():
        kind = "added" if before is None else "deleted" if after is None else "modified"
        lines = list(difflib.unified_diff((before or "").splitlines(), (after or "").splitlines(),
                                          f"a/{name}", f"b/{name}", lineterm="", n=2))
        added = sum(1 for l in lines if l.startswith("+") and not l.startswith("+++"))
        removed = sum(1 for l in lines if l.startswith("-") and not l.startswith("---"))
        files.append({"path": name, "change": kind, "added": added, "removed": removed, "undoable": True})
        parts.append("\n".join(lines))
    for item in other:
        files.append({"path": item["path"], "change": item["change"], "undoable": False,
                      "note": "binary, large or unreadable file: shown but not restorable"})
    text = "\n".join(parts)
    if len(text) > limit:
        text = text[:limit] + f"\n… diff truncated ({len(text)} characters in total)"
    return files, text


def _git_diff(project, limit=40_000):
    try:
        changes = review_workspace._git(project, "diff", "--no-ext-diff", "--no-textconv", "HEAD", "--", ".", check=False)
        if changes is None:
            return None
        diff = changes.decode("utf-8", "replace")
        raw = review_workspace._git(project, "ls-files", "-z", "--others", "--exclude-standard")
        new = os.fsdecode(raw).rstrip("\0").split("\0") if raw else []
    except (OSError, subprocess.TimeoutExpired):
        return None
    text = diff + ("\nUntracked files:\n" + "\n".join(new[:200]) if new else "")
    return text[:limit] + ("\n… diff truncated" if len(text) > limit else "")


def _history(project, state, budget):
    if not state.get('lead'):
        state['handoff'] = {'status': 'unavailable', 'reason': 'No bound host identity; no history read.'}
        return '', []
    try:
        data = history.handoff(project, budget=budget, lead=state.get("lead"))
    except (OSError, ValueError, RuntimeError) as error:
        state['handoff'] = {'status': 'unavailable', 'reason': str(error)[:300]}
        return "", []
    if not data:
        state['handoff'] = {'status': 'unavailable', 'reason': 'Bound session unavailable or empty; no fallback.'}
        return "", []
    state.setdefault("history_archive", data["archive"])
    state['lead'] = data['session']
    state['handoff'] = {'status': 'delivered', 'provider': data['session']['provider'], 'id': data['session']['id']}
    return history.render(data), [str(Path(project) / i) for i in data["images"]]


def _limit(state):
    minutes = state["task"].get("time_limit_minutes") or 60
    return max(60, min(int(minutes) * 60, 4 * 3600))


def run_worker(project, state, pending):
    member = state.get("active_members", {}).get("worker", state["team"]["worker"])
    revise = pending["action"] == "revise"
    state["round"] += 1
    rnd = {"round": state["round"], "instructions": pending.get("instructions") or "", "worker": None,
           "changes": [], "review": None, "started": store.now()}
    state["rounds"].append(rnd)
    state["status"] = "working"
    jobs.save(project, state)
    image = project_changes.preimage(project)
    project_changes.save(jobs.job_dir(project, state["id"]) / f"preimage-{state['round']}.gz", image)
    material = {"task": state["task"]["instructions"], "acceptance_criteria": state["task"].get("criteria") or [],
                "focus_paths": state["task"].get("paths") or [], "round": state["round"]}
    if state["task"].get("rubric"):
        material["user_rubric"] = state["task"]["rubric"]
    images = _resolve_images(project, state["task"].get("images"))
    if revise:
        material["instructions"] = rnd["instructions"]
        previous = state["rounds"][-2] if len(state["rounds"]) > 1 else None
        if previous and previous.get("review"):
            material["review_findings"] = previous["review"].get("findings", [])
        images = _resolve_images(project, pending.get("images"))
    jobs.event(project, state["id"], "worker", f"{member['provider']} {member['model']} started round "
               f"{state['round']}", "status")
    result, member = _run_member(project, state, "worker", material, images)
    tracked, other = project_changes.compare(project, image)
    files, _ = _diff(project, tracked, other)
    rnd["worker"] = {k: result.get(k) for k in ("summary", "verification", "open_issues", "rebuttals")}
    rnd["worker"]["verification_runs"] = result.get("verification_runs") or []
    rnd["worker"].update(model=result.get("actual_model") or member["model"], provider=member["provider"])
    rnd["changes"] = files
    jobs.save(project, state)
    jobs.event(project, state["id"], "worker", f"finished round {state['round']}: {len(files)} file(s) changed", "status")


def run_review(project, state, review_only=False):
    member = state.get("active_members", {}).get("reviewer", state["team"]["reviewer"])
    with jobs.transaction(project):
        state["status"] = "reviewing"
        (jobs.job_dir(project, state['id']) / 'role-closed').unlink(missing_ok=True)
        jobs.save(project, state)
    material = {"task": state["task"]["instructions"], "acceptance_criteria": state["task"].get("criteria") or [],
                "focus_paths": state["task"].get("paths") or []}
    if state["task"].get("rubric"):
        material["user_rubric"] = state["task"]["rubric"]
    if review_only:
        state["round"] = state["round"] or 1
        if not state["rounds"]:
            state["rounds"].append({"round": 1, "instructions": "", "worker": None, "changes": [], "review": None,
                                    "started": store.now()})
    else:
        rnd = state["rounds"][-1]
        image = project_changes.load(jobs.job_dir(project, state["id"]) / f"preimage-{state['round']}.gz")
        tracked, other = project_changes.compare(project, image)
        files, diff = _diff(project, tracked, other)
        material.update(round=state["round"], worker_report=rnd["worker"], changed_files=files, diff=diff)
        if len(state["rounds"]) > 1 and state["rounds"][-2].get("review"):
            material["previous_findings"] = state["rounds"][-2]["review"].get("findings", [])
            material["previous_rubric"] = state["rounds"][-2]["review"].get("rubric", [])
    images = _resolve_images(project, state["task"].get("images"))
    jobs.event(project, state["id"], "reviewer", f"{member['provider']} {member['model']} started reviewing", "status")
    folder = jobs.job_dir(project, state["id"])
    with review_workspace.frozen(project, folder, state["task"].get("review_inputs", [])) as (base, snapshot):
        if review_only:
            diff = _git_diff(str(base)) if snapshot.get("git_head") else None
            material["what_to_review"] = "Review the focus paths and task result in this frozen candidate."
            if diff:
                material["uncommitted_changes"] = diff
        material["review_snapshot"] = snapshot
        material["review_workspace"] = ("Run project commands and inspect source relative to your isolated cwd. "
                                        "Treat original project paths mentioned in the task as relative to this copy. "
                                        "Use referenced external evidence read-only; do not operate on the live project.")
        state["rounds"][-1]["review_snapshot"] = snapshot
        jobs.save(project, state)
        result, member = _run_member(project, state, "reviewer", material, images, base)
    state["rounds"][-1]["review"] = {k: result.get(k) for k in ("verdict", "summary", "findings", "rubric",
                                                                "out_of_scope")}
    state["rounds"][-1]["review"]["snapshot"] = snapshot
    state["rounds"][-1]["review"].update(model=result.get("actual_model") or member["model"],
                                         provider=member["provider"])
    jobs.save(project, state)
    jobs.event(project, state["id"], "reviewer", f"verdict: {result.get('verdict')} "
               f"({len(result.get('findings') or [])} finding(s))", "status")


def run_job(project, job_id):
    from .locking import exclusive
    # Duplicate runner invocations cannot execute the same pending action twice.
    try:
        with exclusive(jobs.job_dir(project, job_id) / 'runner.lock', timeout=30):
            _run_job(project, job_id)
    except TimeoutError:
        return


def _run_job(project, job_id):
    project = str(Path(project).resolve())
    with jobs.transaction(project):
        state = jobs.load(project, job_id)
        pending = state.get("pending") or {}
        if state['status'] != 'queued' or not pending:
            return
        state.update(pid=os.getpid(), pending=None, error=None)
        (jobs.job_dir(project, job_id) / 'role-closed').unlink(missing_ok=True)
        jobs.save(project, state)
    try:
        jobs.register_runner()
        if jobs.cancelled(project, job_id):
            raise Stopped()
        if pending.get("action") in ("work", "revise"):
            run_worker(project, state, pending)
            if state["task"].get("review", True):
                run_review(project, state)
        elif pending.get("action") == "review":
            run_review(project, state, review_only=True)
        else:
            raise ValueError("nothing to run.")
        if jobs.cancelled(project, job_id):
            raise Stopped()
        state["status"] = "awaiting_lead"
        jobs.event(project, job_id, "team", "round complete; waiting for the lead's decision", "status")
    except Stopped:
        state["status"] = "cancelled"
        jobs.event(project, job_id, "team", "cancelled", "status")
    except Exception as error:  # Report every failure to the lead instead of dying silently.
        state["status"] = "failed"
        state["error"] = f"{type(error).__name__}: {error}"
        jobs.event(project, job_id, "team", "failed: " + state["error"], "status")
        (jobs.job_dir(project, job_id) / "runner.log").open("a", encoding="utf-8").write(traceback.format_exc())
    finally:
        try:
            jobs.unregister_runner()
        except OSError:
            pass
        try:
            with jobs.transaction(project):
                if jobs.cancelled(project, job_id):
                    state['status'] = 'cancelled'
                from . import evidence
                evidence.finalize(project, state)
                state['pid'] = None
                jobs.save(project, state)
        except Exception as error:  # Never leave the job looking active because the final bookkeeping failed.
            state.setdefault('evidence_error', f'{type(error).__name__}: {error}')
            if state['status'] in jobs.ACTIVE:
                state.update(status='failed', error=state.get('error') or f'final bookkeeping failed: {error}')
            state['pid'] = None
            jobs.save(project, state)


def undo(project, state):
    """Restore every undoable file to how it was before the job's first worker round."""
    path = jobs.job_dir(project, state["id"]) / "preimage-1.gz"
    if not path.exists():
        raise ValueError("this job has no worker changes to undo.")
    return _restore(project, project_changes.load(path))


def _restore(project, image):
    """Put every text file back to how it is in `image`; list the files that cannot be restored."""
    tracked, other = project_changes.compare(project, image)
    root = Path(project).resolve()
    restored, failed = [], []
    for name, (before, current) in tracked.items():
        try:
            if before is None:
                workspace._remove_created(root, name, current)
            else:
                workspace._write(root, name, current, before)
            restored.append(name)
        except (OSError, ValueError, workspace.WorkspaceConflict) as error:
            failed.append({"path": name, "error": str(error)[:200]})
    return {"restored": restored, "failed": failed,
            "not_restorable": [o["path"] for o in other]}
