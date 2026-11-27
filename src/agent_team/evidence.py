"""Bounded project measurements and durable job artifacts; never imports host history."""
import hashlib
import ntpath
import os
import re
import stat
import tempfile
from pathlib import Path

from workbench.project_changes import SKIP_DIRS
from . import store

FILE_BYTES = 16 * 1024 * 1024
TOTAL_BYTES = 256 * 1024 * 1024
FILE_COUNT = 20000
ARTIFACT_BYTES = 8 * 1024 * 1024
ARTIFACT_COUNT = 100
ARTIFACT_TOTAL = 32 * 1024 * 1024
TERMINAL_FILES = {"changes.json", "result.json", "changes.diff"}
# Two JSON reports up to 8 MiB each and a diff bounded to 40,000 characters.
TERMINAL_RESERVE = 17 * 1024 * 1024
MAX_TEST_RECEIPTS = 64

# Accept only one literal shell prefix. Pipelines and other compound commands have
# a different exit status from the test program and must not produce receipts.
_LITERAL = r"""(?:"[\w./:\\, +\-]*"|'[\w./:\\, +\-]*'|[\w./:\\,+\-]+)"""
_ASSIGNMENT = rf"[A-Za-z_]\w*={_LITERAL}"
_TEST_PREFIX = re.compile(
    rf"^(?:(?:cd\s+{_LITERAL}|(?:export\s+|\$env:){_ASSIGNMENT})\s*(?:&&|;)\s*|{_ASSIGNMENT}\s+)", re.I)


def _program(command):
    """Read just the executable and remaining arguments without evaluating shell syntax."""
    match = re.match(r"""(?:"([^"]+)"|'([^']+)'|([^\s'"]+))\s*(.*)$""", command.strip())
    if not match:
        return "", ""
    name = ntpath.basename(next(part for part in match.groups()[:3] if part)).lower()
    return name.removesuffix(".exe").removesuffix(".cmd"), match[4]


def _test_runner(command):
    if not isinstance(command, str) or len(command) > 4096:
        return None
    name, args = _program(command)
    if name in {"powershell", "pwsh", "sh", "bash"}:
        wrapped = re.search(r"(?:^|\s)-(?:command|c|lc)\s+(.+)$", args, re.I)
        if not wrapped:
            return None
        command = wrapped[1].strip()
        if len(command) > 1 and command[0] == command[-1] and command[0] in {"'", '"'}:
            command = command[1:-1]
    command = _TEST_PREFIX.sub("", command.strip(), count=1).lstrip().removeprefix("& ").lstrip()
    if any(symbol in command for symbol in ";&|<>$`\r\n"):
        return None  # A composite shell command does not provide a reliable exit status for the tests.
    name, args = _program(command)
    if name in {"pytest", "ctest", "vitest", "jest"}:
        return name
    if name == "npm" and re.match(r"run\s+test(?:\s|$)", args):
        return "npm run test"
    if name == "npx" and re.match(r"vitest(?:\s|$)", args):
        return "vitest"
    if name == "uv" and re.match(r"run\s+pytest(?:\s|$)", args):
        return "pytest"
    if re.fullmatch(r"(?:pythonw?(?:\d+(?:\.\d+)*)?|py)", name):
        module = re.match(r"(?:(?:-B|-u|-I|-X\s+utf8|-\d+(?:\.\d+)*)\s+)*-m\s+(pytest|unittest)(?:\s|$)", args)
        return module[1] if module else None
    if name in {"go", "cargo", "dotnet", "npm", "pnpm", "yarn"} and re.match(r"test(?:\s|$)", args):
        return name + " test"
    return None


def test_receipt(event):
    """Keep only typed exit information and numeric framework summaries from an observed command."""
    if event.get("type") != "command_execution":
        return None
    runner = _test_runner(event.get("command"))
    if not runner:
        return None
    code = event.get("exit_code")
    status = event.get("status")
    if type(code) is int:
        status = "failed" if code else "completed"
    elif status not in {"failed", "completed"}:
        status = "unknown"
    output = event.get("aggregated_output")
    lines = output[-8192:].splitlines() if isinstance(output, str) else []
    counts = {}
    for line in lines:
        summary = line.strip(" =\t")
        if runner == "pytest" and re.fullmatch(
                r"\d{1,9} (?:passed|failed|skipped|errors?|xfailed|xpassed|deselected|warnings?)"
                r"(?:, \d{1,9} (?:passed|failed|skipped|errors?|xfailed|xpassed|deselected|warnings?))*"
                r" in \d+(?:\.\d+)?s(?: \([\d:]+\))?", summary):
            counts = {label: int(n) for n, label in re.findall(r"(\d+) ([a-z]+)", summary.split(" in ")[0])}
        elif runner == "unittest" and (match := re.fullmatch(r"Ran (\d{1,9}) tests? in [\d.]+s", summary)):
            counts = {"ran": int(match[1])}
    return {"runner": runner, "status": status, "exit_code": code if type(code) is int else None,
            "counts": counts, "observed_at": store.now()}


def snapshot(project):
    root = Path(project).resolve(strict=True)
    files, unknown, budget = {}, [], TOTAL_BYTES
    stack = [root]
    while stack:
        folder = stack.pop()
        try:
            entries = sorted(folder.iterdir())
        except OSError:
            unknown.append(folder.relative_to(root).as_posix() or '.')
            continue
        for path in entries:
            name = path.relative_to(root).as_posix()
            if path.name in SKIP_DIRS or path.name.startswith('.agent-review-'):
                continue
            try:
                info = path.lstat()
                if stat.S_ISLNK(info.st_mode) or getattr(info, 'st_file_attributes', 0) & 0x400:
                    unknown.append(name + ' (link not followed)')
                elif path.is_dir():
                    stack.append(path)
                elif stat.S_ISREG(info.st_mode):
                    if len(files) >= FILE_COUNT:
                        return {'files': files, 'unknown': unknown + ['file count limit'], 'excluded': sorted(SKIP_DIRS)}
                    if info.st_size > min(FILE_BYTES, budget):
                        files[name] = None
                        unknown.append(name + ' (size budget)')
                        continue
                    with path.open('rb') as stream:
                        data = stream.read(min(FILE_BYTES, budget) + 1)
                    if len(data) > min(FILE_BYTES, budget):
                        files[name] = None
                        unknown.append(name + ' (grew beyond size budget)')
                        continue
                    after = path.stat()
                    if (info.st_size, info.st_mtime_ns) != (after.st_size, after.st_mtime_ns):
                        unknown.append(name + ' (changed during measurement)')
                    files[name] = hashlib.sha256(data).hexdigest()
                    budget -= len(data)
            except OSError:
                files[name] = None
                unknown.append(name + ' (unreadable)')
    return {'files': files, 'unknown': unknown, 'excluded': sorted(SKIP_DIRS)}


def measure(project, before):
    if not isinstance(before, dict) or 'files' not in before:
        return {'status': 'unknown', 'files': [], 'reason': 'No baseline (legacy job or early snapshot failure).'}
    after = snapshot(project)
    changes = []
    for name in sorted(set(before['files']) | set(after['files'])):
        old, new = before['files'].get(name), after['files'].get(name)
        if old != new or old is None or new is None:
            changes.append({'path': name, 'change': 'added' if name not in before['files'] else
                            'deleted' if name not in after['files'] else 'modified' if old and new else 'unknown',
                            'before_sha256': old, 'after_sha256': new})
    unknown = sorted(set(before.get('unknown', []) + after['unknown']))
    return {'status': 'partial' if unknown else 'measured', 'files': changes, 'unknown': unknown,
            'excluded': after['excluded'], 'scope': 'project ordinary files; excluded directories are not measured'}


def folder(project, job_id):
    from .jobs import job_dir
    root = Path(project).resolve()
    target = job_dir(root, job_id) / 'evidence'
    # Reject links at every existing component, including .workbench and jobs.
    for item in [target, *target.parents]:
        if item == root:
            break
        if item.exists() and (item.is_symlink() or getattr(item.lstat(), 'st_file_attributes', 0) & 0x400):
            raise ValueError('evidence path must not contain links')
    if not target.resolve().is_relative_to(root):
        raise ValueError('evidence must stay inside the project')
    target.mkdir(parents=True, exist_ok=True)
    return target


def put(project, job_id, name, data):
    if Path(name).name != name or '/' in name or '\\' in name or name in ('.', '..'):
        raise ValueError('artifact name must be a filename')
    raw = data.encode('utf-8') if isinstance(data, str) else data
    if len(raw) > ARTIFACT_BYTES:
        raise ValueError('artifact exceeds 8 MiB')
    target = folder(project, job_id)
    path = target / name
    if path.exists() and (path.is_symlink() or getattr(path.lstat(), 'st_file_attributes', 0) & 0x400):
        raise ValueError('artifact must not be a link')
    entries = list(target.iterdir())
    if not path.exists() and len(entries) >= ARTIFACT_COUNT:
        raise ValueError('artifact count limit reached')
    sizes = {p.name: p.lstat().st_size for p in entries if p != path and p.is_file()}
    if sum(sizes.values()) + len(raw) > ARTIFACT_TOTAL:
        raise ValueError('artifact total size limit reached')
    if name not in TERMINAL_FILES:
        optional = {k: size for k, size in sizes.items() if k not in TERMINAL_FILES}
        if len(optional) + 1 > ARTIFACT_COUNT - len(TERMINAL_FILES):
            raise ValueError('artifact count limit: remaining slots are reserved for terminal reports')
        if sum(optional.values()) + len(raw) > ARTIFACT_TOTAL - TERMINAL_RESERVE:
            raise ValueError('artifact size limit: remaining space is reserved for terminal reports')
    # Keep the last complete receipt available to readers while replacing it.
    descriptor, temporary = tempfile.mkstemp(dir=target.parent, prefix=".evidence-")
    pending = Path(temporary)
    try:
        with os.fdopen(descriptor, "wb") as handle:
            handle.write(raw)
        os.replace(pending, path)
    finally:
        pending.unlink(missing_ok=True)
    return {'name': name, 'path': str(path.resolve()), 'uri': path.as_uri(), 'bytes': len(raw),
            'sha256': hashlib.sha256(raw).hexdigest()}


def listing(project, job_id):
    target = folder(project, job_id)
    return [{'name': p.name, 'path': str(p), 'uri': p.as_uri(), 'bytes': p.stat().st_size}
            for p in sorted(target.iterdir()) if p.is_file() and not p.is_symlink()
            and not getattr(p.lstat(), 'st_file_attributes', 0) & 0x400][:ARTIFACT_COUNT]


def finalize(project, state):
    """Persist terminal measurements even when no worker round ever started."""
    from .jobs import job_dir
    # A failed re-measurement must never reuse a previous round's measured result.
    state.pop('changes', None)
    state.pop('evidence', None)
    state.pop('evidence_error', None)
    try:
        from . import jobs
        items = jobs.instructions(project, state['id'])
        for item in items:
            if item['status'] == 'queued':
                item.update(status='cancelled' if state['status'] == 'cancelled' else 'undelivered',
                            reason='Job ended before runtime receipt.')
        if items:
            store.write_json(job_dir(project, state['id']) / 'instructions.json', items)
        before = store.read_json(job_dir(project, state['id']) / 'baseline.json')
        state['changes'] = measure(project, before)
        jobs.measure_interrupted_round(project, state)
        import json
        put(project, state['id'], 'changes.json', json.dumps(state['changes'], ensure_ascii=False, indent=2))
        result = {k: state.get(k) for k in ('status', 'error', 'round', 'rounds', 'changes', 'handoff')}
        result['instructions'] = items
        put(project, state['id'], 'result.json', json.dumps(result, ensure_ascii=False, indent=2))
        from . import runner
        from workbench import project_changes
        base = job_dir(project, state['id']) / 'preimage-1.gz'
        if base.exists():
            tracked, other = project_changes.compare(project, project_changes.load(base))
            _, diff = runner._diff(project, tracked, other)
            put(project, state['id'], 'changes.diff', diff)
    except Exception as error:
        state.setdefault('changes', {'status': 'unknown', 'files': []})
        state['evidence_error'] = f'{type(error).__name__}: {error}'
    # A size limit or a failed diff must not hide proofs already collected.
    try:
        state['evidence'] = listing(project, state['id'])
    except (OSError, ValueError) as error:
        state['evidence'] = []
        state.setdefault('evidence_error', f'{type(error).__name__}: {error}')
