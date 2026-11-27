"""Runs one step of a job in the background: the worker (first round or a revision), then the reviewer."""
import difflib
import json
import os
import subprocess
import threading
import traceback
import uuid
from pathlib import Path

from workbench import claude_cli, codex, project_changes, workspace

from . import evidence, history, jobs, store

STRING = {"type": "string"}


def _object(props):
    return {"type": "object", "properties": props, "required": list(props), "additionalProperties": False}


WORK_SCHEMA = _object({
    "summary": STRING,
    "verification": STRING,
    "open_issues": {"type": "array", "items": STRING},
    "rebuttals": {"type": "array", "items": _object({"finding": {"type": "integer"}, "reason": STRING})},
})
# The rubric comes first so the reviewer plans its standard before it judges.
REVIEW_SCHEMA = _object({
    "rubric": {"type": "array", "items": _object({
        "criterion": STRING,
        "source": {"type": "string", "enum": ["user", "task", "reviewer"]},
        "check": STRING,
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
    "Never claim to have run something you did not run. Report: `summary` = what you changed; "
    "`verification` = what you ran and the actual results (or 'not run'); `open_issues` = anything unfinished "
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
    "2. VERIFY every item yourself and prefer running over reading. Run the project's tests, but do not stop "
    "there: tests written by the worker prove only what the worker thought of. Write and run your own quick "
    "checks for the risky items - one-off commands such as `node -e` or `python -c`, or scripts in a temporary "
    "folder outside the project - and call functions with edge and invalid inputs. Anything with a user "
    "interface (a web page or web app) you test in the real browser with the browser_* tools: open it "
    "(browser_open with the project file, e.g. index.html, or the http:// URL of a server you started), use it "
    "as the user would - click every control, type, press keys, try wrong input - then read what the page "
    "shows (browser_text, browser_eval for classes and state), look at it (browser_screenshot; also a phone "
    "size with browser_viewport when layout matters) and check browser_console for errors. Reading the code "
    "is not enough for UI items when the browser is available. If the browser_* tools are missing, exercise "
    "the logic the controls trigger another way and say so. For each item record `check` (what you did) "
    "and `evidence` (the command and its real output, or a file:line quote). Use `not_checked` honestly, with "
    "the reason, when you could not verify something. Never modify project files: anything you change is "
    "reverted after the review.\n"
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


def _observer(project, job_id, who):
    tests = []

    def publish(kind, data):
        text = None
        if kind == "tool_result" and isinstance(data, dict):
            receipt = evidence.test_receipt(data)
            if receipt and len(tests) < evidence.MAX_TEST_RECEIPTS:
                tests.append(receipt)
                try:
                    with jobs.transaction(project):
                        number = jobs.load(project, job_id)["round"] or 1
                        evidence.put(project, job_id, f"round-{number}-{who}-tests.json",
                                     json.dumps({"role": who, "round": number, "runs": tests,
                                                 "max_runs": evidence.MAX_TEST_RECEIPTS}, indent=2))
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


def browser_mcp(project, job_id=None):
    """The reviewer's real browser (multi-agent-bot browser-mcp), when Edge or Chrome is installed."""
    from . import browser
    if not browser.find_browser():
        return None
    command = jobs._command()
    server = {"command": command[0], "args": command[1:] + ["browser-mcp", "--root", str(project)],
              "env": dict(jobs.OWN_INSTANCE)}
    if job_id:
        server['args'] += ['--job-id', job_id]
    if len(command) > 1:  # Running from source: the server needs to find this package.
        server["env"]["PYTHONPATH"] = str(Path(__file__).resolve().parents[1])
    return {"agent_browser": server}


def _call_once(project, job_id, member, who, system, material, schema, *, write, session, images, time_limit,
               stop, observer):
    """Run the worker or reviewer on its company's CLI and return its structured result."""
    effort = None if member["effort"] == "default" else member["effort"]
    extra = None if write else browser_mcp(project, job_id)
    try:
        if member["provider"] == "codex":
            prompt = system + "\n\nInput (JSON):\n" + json.dumps(material, ensure_ascii=False)
            with codex.observe_messages(observer):
                result = codex.run_schema(project, member["model"], effort, prompt, schema, stop,
                                          sandbox="workspace-write" if write else "read-only",
                                          time_limit=time_limit, session=session, images=images, full=write,
                                          mcp=extra)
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
                                                 mcp=extra)
    except Exception:
        if stop.is_set() and jobs.cancelled(project, job_id):
            raise Stopped()
        raise
    finally:
        stop.set()
    return result


def _call(project, job_id, member, who, system, material, schema, *, write, session, images, time_limit):
    """Steering is a controlled CLI stop followed by the exact session, within the same round."""
    import time
    deadline = time.monotonic() + time_limit
    ready = threading.Event()
    if session.get('resume') and session.get('id'):
        ready.set()
    base_observer = _observer(project, job_id, who)
    while True:
        if jobs.cancelled(project, job_id):
            raise Stopped()
        instructions = jobs.instructions(project, job_id)
        batch = [i for i in instructions if i["role"] == who and i["status"] == "queued"]
        ids = {i['id'] for i in batch}
        payload = dict(material)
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
                                       'files. Check partial writes and effects of any interrupted tool before continuing; do not replay a completed action. Report how each instruction was adopted.')
        stop, done, interrupted = threading.Event(), threading.Event(), threading.Event()

        def observe(kind, data):
            if kind == 'session' and isinstance(data, dict) and data.get('id'):
                if session.get('id') and session['id'] != data['id']:
                    raise RuntimeError('client changed session identity during continuation')
                session['id'] = data['id']
                ready.set()
            if kind in ('message', 'tool', 'tool_request', 'activity') and ids:
                jobs.acknowledge(project, job_id, ids, session.get('id'))
            base_observer(kind, data)

        def watch():
            while not done.wait(.1):
                if jobs.cancelled(project, job_id):
                    stop.set()
                    return
                if ready.is_set() and any(i['id'] not in ids for i in jobs.queued(project, job_id, who)):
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
                                session=session, images=images, time_limit=remaining, stop=stop, observer=observe)
        except Exception as exc:
            error = exc
        finally:
            done.set()
            watcher.join()
        with jobs.transaction(project):
            if jobs.cancelled(project, job_id):
                raise Stopped()
            pending = jobs.queued(project, job_id, who)
            if (interrupted.is_set() or (result is not None and pending)) and ready.is_set():
                session['resume'] = True
                jobs.event(project, job_id, who, 'continuing same session with live instructions', 'status')
                continue
            if error:
                raise error
            if pending:
                raise RuntimeError('instructions remain queued: client did not confirm a resumable session')
            (jobs.job_dir(project, job_id) / 'role-closed').write_text(who, encoding='utf-8')
            return result


def _session(state, role, provider):
    """Resume this role's own saved session when it exists and the company did not change."""
    saved = state["sessions"].get(role)
    if saved and saved.get("provider") == provider and saved.get("id"):
        return {"id": saved["id"], "resume": True}, saved
    if provider == "claude":
        return {"id": str(uuid.uuid4()), "resume": False}, None
    return {"resume": False}, None


def _remember_session(state, role, provider, session, result):
    session_id = session.get("id") if provider == "claude" else result.get("thread_id") or session.get("id")
    if session_id:
        state["sessions"][role] = {"provider": provider, "id": session_id}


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
        top = subprocess.run(["git", "rev-parse", "--show-toplevel"], cwd=project, capture_output=True, text=True,
                             timeout=20, creationflags=codex.NO_WINDOW)
        if top.returncode:
            return None
        diff = subprocess.run(["git", "diff", "HEAD", "--", "."], cwd=project, capture_output=True, timeout=60,
                              creationflags=codex.NO_WINDOW).stdout.decode("utf-8", "replace")
        new = subprocess.run(["git", "ls-files", "--others", "--exclude-standard"], cwd=project, capture_output=True,
                             text=True, timeout=60, creationflags=codex.NO_WINDOW).stdout.split()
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
    member = state["team"]["worker"]
    revise = pending["action"] == "revise"
    state["round"] += 1
    rnd = {"round": state["round"], "instructions": pending.get("instructions") or "", "worker": None,
           "changes": [], "review": None, "started": store.now()}
    state["rounds"].append(rnd)
    state["status"] = "working"
    jobs.save(project, state)
    image = project_changes.preimage(project)
    project_changes.save(jobs.job_dir(project, state["id"]) / f"preimage-{state['round']}.gz", image)
    session, saved = _session(state, "worker", member["provider"])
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
    if not saved:
        # A fresh session gets the lead's conversation verbatim; a resumed one already has its own context.
        text, recent_images = _history(project, state, WORKER_HISTORY)
        if text:
            material["conversation_history"] = text
        images = (images + recent_images)[:history.MAX_IMAGES + 4]
    jobs.event(project, state["id"], "worker", f"{member['provider']} {member['model']} started round {state['round']}"
               + (" (resumed its own session)" if saved else ""), "status")
    try:
        result = _call(project, state["id"], member, "worker", WORKER_SYSTEM, material, WORK_SCHEMA, write=True,
                       session=session, images=images, time_limit=_limit(state))
    finally:
        _remember_session(state, 'worker', member['provider'], session, {})
    _remember_session(state, "worker", member["provider"], session, result)
    tracked, other = project_changes.compare(project, image)
    files, _ = _diff(project, tracked, other)
    rnd["worker"] = {k: result.get(k) for k in ("summary", "verification", "open_issues", "rebuttals")}
    rnd["worker"].update(model=result.get("actual_model") or member["model"], provider=member["provider"])
    rnd["changes"] = files
    jobs.save(project, state)
    jobs.event(project, state["id"], "worker", f"finished round {state['round']}: {len(files)} file(s) changed", "status")


def run_review(project, state, review_only=False):
    member = state["team"]["reviewer"]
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
        git = _git_diff(project)
        material["what_to_review"] = ("The lead (or the user) made these changes; review them." if git
                                      else "Review the focus paths and the task result as they are now.")
        if git:
            material["uncommitted_changes"] = git
    else:
        rnd = state["rounds"][-1]
        image = project_changes.load(jobs.job_dir(project, state["id"]) / f"preimage-{state['round']}.gz")
        tracked, other = project_changes.compare(project, image)
        files, diff = _diff(project, tracked, other)
        material.update(round=state["round"], worker_report=rnd["worker"], changed_files=files, diff=diff)
        if len(state["rounds"]) > 1 and state["rounds"][-2].get("review"):
            material["previous_findings"] = state["rounds"][-2]["review"].get("findings", [])
            material["previous_rubric"] = state["rounds"][-2]["review"].get("rubric", [])
    session, saved = _session(state, "reviewer", member["provider"])
    images = _resolve_images(project, state["task"].get("images"))
    if not saved:
        text, recent_images = _history(project, state, REVIEWER_HISTORY)
        if text:
            material["conversation_history"] = text
        images = (images + recent_images)[:history.MAX_IMAGES + 4]
    jobs.event(project, state["id"], "reviewer", f"{member['provider']} {member['model']} started reviewing", "status")
    before = project_changes.preimage(project)
    try:
        result = _call(project, state["id"], member, "reviewer", REVIEWER_SYSTEM, material, REVIEW_SCHEMA,
                       write=False, session=session, images=images, time_limit=_limit(state))
    finally:
        reverted = _restore(project, before)
    if reverted["restored"] or reverted["failed"] or reverted["not_restorable"]:
        jobs.event(project, state["id"], "reviewer", "reverted files the reviewer changed: "
                   + ", ".join(reverted["restored"] + reverted["not_restorable"]
                               + [f["path"] for f in reverted["failed"]]), "status")
    _remember_session(state, "reviewer", member["provider"], session, result)
    state["rounds"][-1]["review"] = {k: result.get(k) for k in ("verdict", "summary", "findings", "rubric",
                                                                "out_of_scope")}
    if reverted["restored"] or reverted["failed"] or reverted["not_restorable"]:
        state["rounds"][-1]["review"]["reviewer_changes_reverted"] = reverted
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
