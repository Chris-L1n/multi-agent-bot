"""Background jobs. Each job lives in <project>/.workbench/jobs/<id>/ and runs in its own detached process,
so it survives MCP call time limits and restarts of the client.

state.json   the job (task, team, rounds, status)
events.jsonl progress lines for team_wait
preimage-<round>.gz  project snapshot before each worker round (for diff and undo)
cancel       present when the lead asked to stop
"""
import ctypes
import os
import secrets
import subprocess
import sys
from pathlib import Path

from workbench import memory

from . import store
from .locking import exclusive

ACTIVE = ("queued", "working", "reviewing")
MAX_ROUNDS = 3


def transaction(project):
    return exclusive(Path(project) / memory.DIR / '.lock')


def assert_idle(project):
    busy = [s for s in (check(project, s) for s in list_jobs(project)) if s['status'] in ACTIVE]
    if busy:
        raise ValueError(f"job {busy[0]['id']} is still running in this project; wait or cancel first.")


def launch(project, state):
    """Caller holds the project transaction. Every launch failure remains waitable."""
    from . import evidence
    folder = job_dir(project, state['id'])
    (folder / 'spawned.pid').unlink(missing_ok=True)
    (folder / 'role-closed').unlink(missing_ok=True)
    state.update(launch_owner=os.getpid(), pid=None)
    save(project, state)
    try:
        if state.get('measurement_version') and not (folder / 'baseline.json').exists():
            store.write_json(folder / 'baseline.json', evidence.snapshot(project))
        spawn(project, state['id'])
    except Exception as error:
        state.update(status='failed', error=f'launch failed: {type(error).__name__}: {error}', pending=None)
        evidence.finalize(project, state)
        save(project, state)


def instructions(project, job_id):
    return store.read_json(job_dir(project, job_id) / 'instructions.json', [])


def queued(project, job_id, role):
    return [i for i in instructions(project, job_id) if i['status'] == 'queued' and i['role'] == role]


def queued_any(project, job_id):
    """Instructions not yet delivered, shortened: what a waiting lead needs while the job runs."""
    pending = []
    for item in instructions(project, job_id):
        if item["status"] == "queued":
            brief = {"id": item["id"], "role": item["role"], "text": item["text"][:200]}
            if "delivery" in item:
                brief["delivery"] = item["delivery"]
            pending.append(brief)
    return pending


def acknowledge(project, job_id, ids, session_id):
    with transaction(project):
        items = instructions(project, job_id)
        for item in items:
            if item['id'] in ids and item['status'] == 'queued':
                item.update(status='delivered', delivered=store.now(), session_id=session_id,
                            receipt='runtime activity after instruction prompt; adoption requires result verification')
        store.write_json(job_dir(project, job_id) / 'instructions.json', items)


def jobs_dir(project):
    return Path(project) / memory.DIR / "jobs"


def job_dir(project, job_id):
    if not isinstance(job_id, str) or not job_id.replace("-", "").isalnum():
        raise ValueError("invalid job id.")
    return jobs_dir(project) / job_id


def load(project, job_id):
    state = store.read_json(job_dir(project, job_id) / "state.json")
    if not isinstance(state, dict):
        raise ValueError(f"job {job_id} not found in this project.")
    return state


def save(project, state):
    state["updated"] = store.now()
    store.write_json(job_dir(project, state["id"]) / "state.json", state)


def event(project, job_id, who, text, kind="progress"):
    store.append_jsonl(job_dir(project, job_id) / "events.jsonl",
                       {"time": store.now(), "who": who, "kind": kind, "text": str(text)[:600]})


def new_id():
    return store.now()[:10].replace("-", "") + "-" + secrets.token_hex(3)


def create(project, task, team):
    job_id = new_id()
    folder = job_dir(project, job_id)
    folder.mkdir(parents=True)
    # Job state and the verbatim records (which can contain command output) stay out of the user's repository.
    gitignore = jobs_dir(project).parent / ".gitignore"
    try:
        current = gitignore.read_text(encoding="utf-8")
    except OSError:
        current = ""
    missing = [p for p in ("jobs/", "transcripts/", ".lock", "*.tmp") if p not in current.splitlines()]
    if missing:
        gitignore.write_text(current + ("" if not current or current.endswith("\n") else "\n")
                             + "\n".join(missing) + "\n", encoding="utf-8")
    state = {"id": job_id, "project": str(Path(project).resolve()), "created": store.now(), "status": "queued",
             "task": task, "team": team, "round": 0, "rounds": [], "pending": None, "sessions": {},
             "finished": None, "error": None, "pid": None, 'measurement_version': 1,
             'launch_owner': os.getpid()}
    save(project, state)
    return state


def list_jobs(project):
    folder = jobs_dir(project)
    found = []
    for child in sorted(folder.iterdir(), reverse=True) if folder.is_dir() else []:
        state = store.read_json(child / "state.json")
        if isinstance(state, dict):
            found.append(state)
    return found


# Our packaged exe started again from inside itself must unpack as an independent instance: otherwise it
# inherits PyInstaller's variables, depends on the parent's unpacked files (gone when the parent exits) and
# can fail PyInstaller's start-up check outright.
OWN_INSTANCE = {"PYINSTALLER_RESET_ENVIRONMENT": "1"}


def _command():
    if getattr(sys, "frozen", False):
        return [sys.executable]
    return [sys.executable, "-m", "agent_team"]


def spawn(project, job_id):
    """Start the runner in a detached process that outlives this MCP server."""
    args = [*_command(), "run-job", str(project), job_id]
    log = (job_dir(project, job_id) / "runner.log").open("ab")
    kwargs = dict(stdin=subprocess.DEVNULL, stdout=log, stderr=log, close_fds=True, cwd=str(project))
    env = dict(os.environ)
    root = str(Path(__file__).resolve().parents[1])
    env["PYTHONPATH"] = root + os.pathsep + env.get("PYTHONPATH", "")
    env.update(OWN_INSTANCE)
    kwargs["env"] = env
    try:
        if os.name == "nt":
            flags = subprocess.CREATE_NEW_PROCESS_GROUP | subprocess.CREATE_NO_WINDOW
            try:
                proc = subprocess.Popen(args, creationflags=flags | 0x01000000, **kwargs)  # CREATE_BREAKAWAY_FROM_JOB
            except OSError:
                proc = subprocess.Popen(args, creationflags=flags, **kwargs)
        else:
            proc = subprocess.Popen(args, start_new_session=True, **kwargs)
    finally:
        log.close()
    (job_dir(project, job_id) / "spawned.pid").write_text(str(proc.pid), encoding="utf-8")
    return proc.pid


def _runner_pid(project, state):
    if state.get("pid"):
        return state["pid"]
    try:
        return int((job_dir(project, state["id"]) / "spawned.pid").read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return None


def alive(pid):
    if not isinstance(pid, int) or pid <= 0:
        return False
    if os.name != "nt":
        try:
            os.kill(pid, 0)
            return True
        except OSError:
            return False
    kernel = ctypes.windll.kernel32
    handle = kernel.OpenProcess(0x1000, False, pid)  # PROCESS_QUERY_LIMITED_INFORMATION
    if not handle:
        return False
    try:
        code = ctypes.c_ulong()
        return bool(kernel.GetExitCodeProcess(handle, ctypes.byref(code))) and code.value == 259  # STILL_ACTIVE
    finally:
        kernel.CloseHandle(handle)


def _runners():
    return store.home() / "runners"


def register_runner():
    """Mark this process as a job runner so team tools started below it (inside a worker) stay hidden."""
    folder = _runners()
    folder.mkdir(parents=True, exist_ok=True)
    (folder / str(os.getpid())).write_text(store.now(), encoding="utf-8")


def unregister_runner():
    (_runners() / str(os.getpid())).unlink(missing_ok=True)


def _parents():
    """{pid: parent pid} for every running process."""
    if os.name != "nt":
        out = subprocess.run(["ps", "-A", "-o", "pid=,ppid="], capture_output=True, text=True).stdout
        return {int(a): int(b) for a, b in (line.split() for line in out.splitlines() if line.strip())}

    class Entry(ctypes.Structure):
        _fields_ = [("dwSize", ctypes.c_ulong), ("cntUsage", ctypes.c_ulong), ("th32ProcessID", ctypes.c_ulong),
                    ("th32DefaultHeapID", ctypes.c_size_t), ("th32ModuleID", ctypes.c_ulong),
                    ("cntThreads", ctypes.c_ulong), ("th32ParentProcessID", ctypes.c_ulong),
                    ("pcPriClassBase", ctypes.c_long), ("dwFlags", ctypes.c_ulong),
                    ("szExeFile", ctypes.c_wchar * 260)]

    kernel = ctypes.windll.kernel32
    kernel.CreateToolhelp32Snapshot.restype = ctypes.c_void_p
    snapshot = kernel.CreateToolhelp32Snapshot(0x2, 0)  # TH32CS_SNAPPROCESS
    if not snapshot or snapshot == ctypes.c_void_p(-1).value:
        return {}
    parents = {}
    try:
        entry = Entry()
        entry.dwSize = ctypes.sizeof(Entry)
        ok = kernel.Process32FirstW(ctypes.c_void_p(snapshot), ctypes.byref(entry))
        while ok:
            parents[entry.th32ProcessID] = entry.th32ParentProcessID
            ok = kernel.Process32NextW(ctypes.c_void_p(snapshot), ctypes.byref(entry))
    finally:
        kernel.CloseHandle(ctypes.c_void_p(snapshot))
    return parents


def inside_runner():
    """True when a live job runner is among this process's ancestors, i.e. we run inside a worker/reviewer."""
    try:
        registered = {int(p.name) for p in _runners().iterdir() if p.name.isdigit()}
    except OSError:
        return False
    if not registered:
        return False
    try:
        parents = _parents()
    except (OSError, ValueError):
        return False
    pid, seen = parents.get(os.getpid()), set()
    while pid and pid not in seen:
        if pid in registered and alive(pid):
            return True
        seen.add(pid)
        pid = parents.get(pid)
    return False


def check(project, state):
    """Mark a job failed when its runner died without finishing."""
    with transaction(project):
        state = load(project, state["id"])  # The runner may have finished between our two reads.
        if state["status"] not in ACTIVE:
            return state
        pid = _runner_pid(project, state)
        owner = state.get('launch_owner')
        if (pid and not alive(pid)) or (not pid and owner and not alive(owner)):
            state['status'] = 'cancelled' if cancelled(project, state['id']) else 'failed'
            state['error'] = state.get('error') or 'the background process exited unexpectedly (see runner.log).'
            from . import evidence
            evidence.finalize(project, state)
            save(project, state)
    return state


def request_cancel(project, job_id):
    with transaction(project):
        state = check(project, load(project, job_id))
        if state["status"] not in ACTIVE:
            return state, False
        (job_dir(project, job_id) / "cancel").write_text("cancel", encoding="utf-8")
        if state["status"] == "queued" and not alive(_runner_pid(project, state)):
            state["status"] = "cancelled"
            from . import evidence
            evidence.finalize(project, state)
            save(project, state)
        return state, True


def cancelled(project, job_id):
    return (job_dir(project, job_id) / "cancel").exists()


def measure_interrupted_round(project, state):
    """Preserve the historical per-round result, separately from the whole-job manifest."""
    if state['status'] not in ('failed', 'cancelled') or not state['rounds']:
        return
    current = state['rounds'][-1]
    if current.get('worker') or state['task'].get('mode') == 'review':
        return
    from workbench import project_changes
    from . import runner
    baseline = job_dir(project, state['id']) / f"preimage-{current['round']}.gz"
    current['changes'] = None
    if baseline.is_file():
        try:
            tracked, other = project_changes.compare(project, project_changes.load(baseline))
            current['changes'], _ = runner._diff(project, tracked, other)
        except (OSError, ValueError, EOFError):
            pass  # A missing or incomplete round baseline must not look like zero edits.
