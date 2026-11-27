"""Whole-project snapshots for project-mode runs, where the author edits the folder directly.

Before an author call the workbench records every file's size and modification time, plus the
exact text of ordinary UTF-8 files small enough to restore. Afterwards the difference shows which
files the author created, modified or deleted. Text files with a saved preimage become versioned,
undoable changes; everything else is reported as a change the workbench cannot undo.
"""
import gzip
import json
import os
from pathlib import Path
import stat

from . import workspace

SKIP_DIRS = {".git", ".hg", ".svn", "node_modules", "__pycache__", ".venv", "venv", ".mypy_cache",
             ".pytest_cache", ".ipynb_checkpoints", ".ruff_cache", ".tox", ".idea", ".workbench"}
TEXT_LIMIT = 512 * 1024
TOTAL_TEXT_LIMIT = 64 * 1024 * 1024
FILE_LIMIT = 200_000


def _skipped(name):
    return name in SKIP_DIRS or name.startswith(".agent-review-")


def scan(project):
    """Return {relative/path: [size, mtime_ns]} for ordinary files, without following links."""
    root = Path(project).resolve(strict=True)
    manifest = {}
    stack = [(root, "")]
    while stack:
        folder, prefix = stack.pop()
        try:
            entries = list(os.scandir(folder))
        except OSError:
            continue
        for entry in entries:
            name = prefix + entry.name
            try:
                info = entry.stat(follow_symlinks=False)
            except OSError:
                continue
            if stat.S_ISLNK(info.st_mode) or getattr(info, "st_file_attributes", 0) & stat.FILE_ATTRIBUTE_REPARSE_POINT:
                continue
            if stat.S_ISDIR(info.st_mode):
                if not _skipped(entry.name):
                    stack.append((Path(entry.path), name + "/"))
            elif stat.S_ISREG(info.st_mode) and not entry.name.startswith(".agent-review-"):
                manifest[name] = [info.st_size, info.st_mtime_ns]
                if len(manifest) >= FILE_LIMIT:
                    return manifest
    return manifest


def _text(root, name, size):
    if size > TEXT_LIMIT:
        return None
    try:
        workspace._relative(name)
        content = workspace._read(root, name)
    except (OSError, ValueError):
        return None
    return content


def preimage(project):
    """Manifest plus restorable text of small UTF-8 files, smallest first, within a total budget."""
    root = Path(project).resolve(strict=True)
    manifest = scan(root)
    texts, budget = {}, TOTAL_TEXT_LIMIT
    for name, (size, _) in sorted(manifest.items(), key=lambda item: item[1][0]):
        if size > TEXT_LIMIT or size > budget:
            continue
        content = _text(root, name, size)
        if content is not None:
            texts[name] = content
            budget -= size
    return {"manifest": manifest, "text": texts}


def save(path, image):
    path = Path(path)
    path.parent.mkdir(parents=True, exist_ok=True)
    with gzip.open(path, "wt", encoding="utf-8") as stream:
        json.dump(image, stream, ensure_ascii=False)


def load(path):
    with gzip.open(path, "rt", encoding="utf-8") as stream:
        return json.load(stream)


def compare(project, image):
    """Split author changes into undoable text changes and other changes.

    Returns (tracked, other) where tracked maps a path to (before, after) text, with None for an
    absent file, and other lists {"path", "change"} the workbench can show but not restore.
    """
    root = Path(project).resolve(strict=True)
    before, texts = image["manifest"], image["text"]
    after = scan(root)
    tracked, other = {}, []
    for name in sorted(set(before) | set(after)):
        old, new = before.get(name), after.get(name)
        if old == new:
            continue
        change = "added" if old is None else "deleted" if new is None else "modified"
        restorable = old is None or name in texts
        current = None if new is None else _text(root, name, new[0])
        if change == "modified" and restorable and current == texts[name]:
            continue  # Touched but identical content.
        if restorable and (new is None or current is not None):
            tracked[name] = (texts.get(name), current)
        else:
            other.append({"path": name, "change": change})
    return tracked, other


def restore_deleted(project, files):
    """Recreate text files the author deleted, unless something now occupies the name."""
    root = Path(project).resolve(strict=True)
    restored, skipped = [], []
    for name, content in files.items():
        try:
            if workspace._read(root, name) is not None:
                skipped.append(name)
                continue
            workspace._write(root, name, None, content)
            restored.append(name)
        except (OSError, ValueError):
            skipped.append(name)
    return restored, skipped
