"""Remove what real-host tests leave behind, so Codex and Claude Code do not fill up with temporary projects.

A real-host test runs the official Codex / Claude Code in a disposable project folder. Even after the folder
is deleted, the clients keep its conversations (Codex also imports Claude's) and Codex keeps a trust entry,
so the project stays in their sidebars. This tool removes, for each disposable folder:

  1. Codex conversations whose working directory is inside it (official `codex delete --force <id>`);
  2. Claude Code conversation files whose working directory is inside it;
  3. Codex `[projects.'<folder>']` trust entries for it in config.toml (only entries holding trust_level);
  4. the folder itself.

Only folders directly under the system temp directory whose names start with one of PREFIXES qualify;
anything else is refused. Nothing is deleted without --apply.

    python tools/cleanup_test_hosts.py --all                 # list stale disposable folders and their traces
    python tools/cleanup_test_hosts.py --all --apply         # remove them (folders idle for 30+ minutes)
    python tools/cleanup_test_hosts.py <folder> --apply      # one folder, e.g. at the end of a test
"""
import argparse
import json
import os
import re
import shutil
import stat
import subprocess
import sys
import tempfile
import time
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "src"))

PREFIXES = ("agent-team-", "at-release-", "at-codex-", "at-claude-", "at-smoke-", "at-r-")
NO_WINDOW = getattr(subprocess, "CREATE_NO_WINDOW", 0)


def temp_root():
    return Path(tempfile.gettempdir()).resolve()


def _norm(path):
    return os.path.normcase(os.path.normpath(str(path)))


def disposable(path):
    """True for a folder directly under the temp directory with one of our prefixes."""
    path = Path(path).resolve()
    return path.parent == temp_root() and path.name.lower().startswith(PREFIXES)


def candidates(min_age_minutes=30):
    cutoff = time.time() - min_age_minutes * 60
    found = []
    for path in temp_root().iterdir():
        try:
            if path.is_dir() and not path.is_symlink() and disposable(path) and path.stat().st_mtime < cutoff:
                found.append(path)
        except OSError:
            continue
    return sorted(found)


def _inside(cwd, roots):
    if not cwd:
        return False
    value = _norm(cwd)
    return any(value == r or value.startswith(r + os.sep) for r in roots)


def _homes():
    codex = Path(os.environ.get("CODEX_HOME") or Path.home() / ".codex")
    claude = Path(os.environ.get("CLAUDE_CONFIG_DIR") or Path.home() / ".claude")
    return codex, claude


def codex_threads(roots):
    codex, _ = _homes()
    found = []
    for folder in ("sessions", "archived_sessions"):
        for path in (codex / folder).rglob("*.jsonl"):
            try:
                with path.open(encoding="utf-8") as stream:
                    meta = (json.loads(stream.readline()).get("payload") or {})
            except (OSError, ValueError, UnicodeError):
                continue
            if meta.get("id") and _inside(meta.get("cwd"), roots):
                found.append({"id": meta["id"], "cwd": meta.get("cwd"), "file": str(path)})
    return found


def claude_files(roots):
    _, claude = _homes()
    found = []
    for path in (claude / "projects").glob("*/*.jsonl"):
        cwds = set()
        try:
            with path.open(encoding="utf-8") as stream:
                for _, line in zip(range(50), stream):
                    try:
                        cwd = json.loads(line).get("cwd")
                    except ValueError:
                        continue
                    if cwd:
                        cwds.add(cwd)
        except (OSError, UnicodeError):
            continue
        if cwds and all(_inside(c, roots) for c in cwds):
            found.append(str(path))
    return found


_TABLE = re.compile(r"^\[projects\.(?:'([^']*)'|\"((?:[^\"\\]|\\.)*)\")\]\s*$")


def codex_trust_entries(roots):
    codex, _ = _homes()
    config = codex / "config.toml"
    try:
        text = config.read_bytes().decode("utf-8")
    except OSError:
        return config, None, []
    newline = "\r\n" if "\r\n" in text else "\n"
    lines, keep, removed, i = text.split(newline), [], [], 0
    while i < len(lines):
        match = _TABLE.match(lines[i])
        key = match and (match.group(1) if match.group(1) is not None else json.loads('"' + match.group(2) + '"'))
        if key and _inside(key.removeprefix("\\\\?\\"), roots):
            body, j = [], i + 1
            while j < len(lines) and not lines[j].startswith("["):
                body.append(lines[j])
                j += 1
            if all(not b.strip() or b.strip().startswith("trust_level") for b in body):
                removed.append(key)
                i = j
                continue
        keep.append(lines[i])
        i += 1
    return config, newline.join(keep) if removed else None, removed


def _codex_cli():
    try:
        from workbench import codex
        return codex.executable(None)
    except Exception:
        return shutil.which("codex")


def purge(folders, apply=False):
    """Remove the traces of these disposable folders. Returns a report; deletes only when apply is True."""
    folders = [Path(f).resolve() for f in folders]
    refused = [str(f) for f in folders if not disposable(f)]
    folders = [f for f in folders if disposable(f)]
    roots = [_norm(f) for f in folders]
    report = {"folders": [str(f) for f in folders], "refused": refused, "applied": apply}
    if not roots:
        return report
    threads, files = codex_threads(roots), claude_files(roots)
    config, new_text, entries = codex_trust_entries(roots)
    report.update(codex_threads=[t["id"] for t in threads], claude_files=files, codex_trust_entries=entries)
    if not apply:
        return report
    errors = []
    cli = _codex_cli() if threads else None
    for thread in threads:
        if not cli:
            errors.append("codex CLI not found; conversations left: " + thread["id"])
            continue
        done = subprocess.run([cli, "delete", "--force", thread["id"]], capture_output=True, text=True,
                              stdin=subprocess.DEVNULL, timeout=60, creationflags=NO_WINDOW)
        if done.returncode and Path(thread["file"]).exists():
            errors.append(f"codex delete {thread['id']}: {(done.stderr or done.stdout).strip()[:200]}")
    for name in files:
        try:
            Path(name).unlink()
            folder = Path(name).parent
            if not any(folder.iterdir()):
                folder.rmdir()
        except OSError as error:
            errors.append(f"{name}: {error}")
    if new_text is not None:
        temporary = config.with_name(config.name + ".agent-team.tmp")
        temporary.write_bytes(new_text.encode("utf-8"))
        os.replace(temporary, config)
    for folder in folders:
        _remove_tree(folder)
        if folder.exists():
            try:
                list(folder.iterdir())
                reason = "still in use (a program has files open), not fully removed"
            except PermissionError:
                reason = ("owned by another Windows account (e.g. a Codex sandbox user); remove it as administrator "
                          "or with Disk Cleanup. It holds no conversations, so it does not show in any sidebar")
            errors.append(f"{folder}: {reason}")
    report["errors"] = errors
    return report


def _remove_tree(folder):
    """rmtree that also removes read-only files, such as the object files of a .git folder on Windows."""
    def retry(function, path, _error):
        try:
            os.chmod(path, stat.S_IWRITE)
            function(path)
        except OSError:
            pass
    if sys.version_info >= (3, 12):
        shutil.rmtree(folder, onexc=retry)
    else:
        shutil.rmtree(folder, onerror=retry)


def main():
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("folders", nargs="*", type=Path)
    parser.add_argument("--all", action="store_true", help="every disposable folder idle for --min-age minutes")
    parser.add_argument("--min-age", type=int, default=30, help="minutes (with --all; default 30)")
    parser.add_argument("--apply", action="store_true", help="delete; without it only report")
    options = parser.parse_args()
    folders = list(options.folders) + (candidates(options.min_age) if options.all else [])
    if not folders:
        parser.error("give folders or --all")
    report = purge(folders, options.apply)
    print(json.dumps(report, ensure_ascii=False, indent=2))
    return 1 if report["refused"] or report.get("errors") else 0


if __name__ == "__main__":
    sys.exit(main())
