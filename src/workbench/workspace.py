"""Versioned, allowlisted UTF-8 text changes in a selected local project."""

import hashlib
import json
import os
from pathlib import Path, PureWindowsPath
import re
import stat
import tempfile
from contextlib import ExitStack, contextmanager, suppress
from difflib import SequenceMatcher


class WorkspaceConflict(ValueError):
    """A selected file changed since its version was frozen."""


def _relative(raw):
    if not isinstance(raw, str) or not raw:
        raise ValueError("Select a nonempty relative file path.")
    name = raw.replace("\\", "/")
    parts = name.split("/")
    for part in parts:
        if (part in {"", ".", ".."} or part.casefold() in {".git", ".hg", ".svn"}
                or part.endswith((" ", ".")) or PureWindowsPath(part).is_reserved()
                or any(ord(c) < 32 or c in '<>:"|?*' for c in part)):
            raise ValueError(f"Unsafe relative file path: {raw!r}")
    return name


def _root(project):
    root = Path(project).resolve(strict=True)
    if not root.is_dir():
        raise ValueError("Select an existing project directory.")
    return root


def _target(root, name):
    """Disallow reparse points (including junctions) at every selected level."""
    path = root
    for part in name.split("/"):
        path /= part
        try:
            info = path.lstat()
        except FileNotFoundError:
            continue
        if (stat.S_ISLNK(info.st_mode)
                or getattr(info, "st_file_attributes", 0) & stat.FILE_ATTRIBUTE_REPARSE_POINT):
            raise ValueError(f"Selected path includes a link or reparse point: {name}")
        if path != root / name and not stat.S_ISDIR(info.st_mode):
            raise ValueError(f"A parent of the selected file is not a directory: {name}")
        if path == root / name and (not stat.S_ISREG(info.st_mode) or info.st_nlink > 1):
            raise ValueError(f"Select an ordinary, unlinked file: {name}")
    if not path.resolve(strict=False).is_relative_to(root):
        raise ValueError(f"Selected file leaves the project: {name}")
    return path


def _text(content, path):
    if not isinstance(content, str) or "\0" in content:
        raise ValueError(f"{path} must be UTF-8 text.")
    try:
        content.encode("utf-8")
    except UnicodeError as exc:
        raise ValueError(f"{path} must be UTF-8 text.") from exc
    return content


def _read(root, name):
    path = _target(root, name)
    try:
        data = path.read_bytes()
    except FileNotFoundError:
        return None
    try:
        return _text(data.decode("utf-8"), name)
    except UnicodeError as exc:
        raise ValueError(f"{name} must be UTF-8 text.") from exc


def capture(project, paths):
    """Capture exact text including UTF-8 BOM and line endings; None means absent."""
    root = _root(project)
    snapshot = {}
    selected = set()
    for raw in paths:
        name = _relative(raw)
        key = name.casefold()
        if key in selected:
            raise ValueError(f"File selected more than once: {name}")
        selected.add(key)
        snapshot[name] = _read(root, name)
    return snapshot


def revision(snapshot):
    data = json.dumps(snapshot, sort_keys=True, ensure_ascii=True, separators=(",", ":"))
    return hashlib.sha256(data.encode("ascii")).hexdigest()


def _formatted(original, content):
    """Keep an existing BOM and its uniform newline convention, including CRLF."""
    if original is None or content == original:
        return content
    if original.startswith("\ufeff") and not content.startswith("\ufeff"):
        content = "\ufeff" + content
    without_pairs = original.replace("\r\n", "")
    if "\r\n" in original and "\r" not in without_pairs and "\n" not in without_pairs:
        newline = "\r\n"
    elif "\r" in original and "\n" not in original:
        newline = "\r"
    elif "\n" in original and "\r" not in original:
        newline = "\n"
    elif "\r" in original and ("\r\n" in original or "\n" in original):
        return _mixed_lines(original, content)
    else:
        return content
    return content.replace("\r\n", "\n").replace("\r", "\n").replace("\n", newline)


def _mixed_lines(original, content):
    # Align unchanged lines and carry their original endings across textual edits.
    pattern = re.compile(r"([^\r\n]*)(\r\n|\r|\n|$)")
    old = pattern.findall(original)[:-1]
    new = pattern.findall(content)[:-1]
    matcher = SequenceMatcher(None, [s for s, _ in old], [s for s, _ in new])
    output = []
    for _, start, end, new_start, new_end in matcher.get_opcodes():
        for index in range(new_start, new_end):
            line, ending = new[index]
            if ending and old:
                reference = min(start + index - new_start, max(start, end - 1), len(old) - 1)
                ending = old[reference][1] or ending
            output.append(line + ending)
    return "".join(output)


def _afterimages(baseline, changes):
    if not isinstance(changes, list) or not isinstance(baseline, dict):
        raise ValueError("Expected a frozen snapshot and a list of changes.")
    after = dict(baseline)
    changed = set()
    for item in changes:
        if not isinstance(item, dict):
            raise ValueError("Every file change needs a path and new content.")
        name = _relative(item.get("path"))
        if name not in baseline or name in changed:
            raise ValueError(f"Repeated or unselected change target: {name}")
        changed.add(name)
        content = _text(item.get("content"), name)
        after[name] = _formatted(baseline[name], content)
    return after


def _write(root, name, before, after):
    target = _target(root, name)
    target.parent.mkdir(parents=True, exist_ok=True)
    target = _target(root, name)
    with tempfile.NamedTemporaryFile(dir=target.parent, prefix=".agent-review-",
                                     suffix=".tmp", delete=False) as stream:
        staging = Path(stream.name)
        identity = os.fstat(stream.fileno())
        try:
            stream.write(after.encode("utf-8"))
            stream.flush()
            os.fsync(stream.fileno())
        except BaseException:
            stream.close()
            _discard_stage(root, staging, identity)
            raise
    try:
        if _read(root, name) != before:
            raise WorkspaceConflict(f"File changed before writing: {name}")
        if before is None and os.name == "nt":
            # Windows rename fails atomically if another writer creates this target.
            os.rename(staging, target)
        elif before is None:
            os.link(staging, target)
        elif os.name == "nt":
            _replace_windows(root, name, staging, identity, before, after)
        else:
            os.chmod(staging, stat.S_IMODE(target.stat().st_mode))
            os.replace(staging, target)
    finally:
        _discard_stage(root, staging, identity)


def _discard_stage(root, staging, identity):
    # A moved/replaced parent must never redirect cleanup into another directory.
    if not staging.parent.resolve().is_relative_to(root):
        return
    try:
        current = staging.lstat()
    except FileNotFoundError:
        return
    if os.path.samestat(current, identity):
        staging.unlink()


@contextmanager
def _win_handle(path, access, sharing, flags):
    import ctypes
    from ctypes import wintypes
    kernel = ctypes.WinDLL("kernel32", use_last_error=True)
    create = kernel.CreateFileW
    create.argtypes = (wintypes.LPCWSTR, wintypes.DWORD, wintypes.DWORD, wintypes.LPVOID,
                       wintypes.DWORD, wintypes.DWORD, wintypes.HANDLE)
    create.restype = wintypes.HANDLE
    handle = create(str(path), access, sharing, None, 3, flags, None)  # OPEN_EXISTING
    if handle == wintypes.HANDLE(-1).value:
        raise ctypes.WinError(ctypes.get_last_error())
    try:
        yield handle
    finally:
        kernel.CloseHandle(wintypes.HANDLE(handle))


@contextmanager
def _guard_content(path):
    # Deny in-place writes but permit Windows to rename this identity into the recovery slot.
    import msvcrt
    with _win_handle(path, 0x80000000, 5, 0x00200000) as handle:  # READ, SHARE_READ|DELETE, OPEN_REPARSE_POINT
        # open_osfhandle owns its handle. Duplicate first so the outer context keeps the original lock.
        import _winapi
        process = _winapi.GetCurrentProcess()
        duplicate = _winapi.DuplicateHandle(process, handle, process, 0, False, _winapi.DUPLICATE_SAME_ACCESS)
        try:
            fd = msvcrt.open_osfhandle(duplicate, os.O_RDONLY | os.O_BINARY)
        except BaseException:
            _winapi.CloseHandle(duplicate)
            raise
        with os.fdopen(fd, "rb") as stream:
            yield stream


def _native_replace(target, staged, backup):
    """ReplaceFileW also merges the original DACL, compression and named streams."""
    import ctypes
    from ctypes import wintypes
    replace = ctypes.WinDLL("kernel32", use_last_error=True).ReplaceFileW
    replace.argtypes = (wintypes.LPCWSTR, wintypes.LPCWSTR, wintypes.LPCWSTR,
                        wintypes.DWORD, wintypes.LPVOID, wintypes.LPVOID)
    replace.restype = wintypes.BOOL
    if not replace(str(target), str(staged), str(backup), 0, None, None):
        raise ctypes.WinError(ctypes.get_last_error())


def _restore_if_absent(backup, target):
    if backup.exists() and not target.exists():
        # Unlike os.replace, Windows rename never overwrites a new concurrent creation.
        with suppress(OSError):
            os.rename(backup, target)


def _recovery_location(root, name, before, after):
    # A restarted process can locate the preimage before accepting an apparently complete write.
    key = revision({"path":name, "before":before, "after":after})
    return (root / name).parent / (".agent-review-recovery-" + key[:32])


def _replace_windows(root, name, staging, identity, before, after):
    target = root / name
    with ExitStack() as locks:
        # Keep parent names stable while the native operation works by path.
        for directory in reversed([target.parent, *target.parent.parents]):
            if directory.is_relative_to(root):
                locks.enter_context(_win_handle(directory, 0x80, 3, 0x02200000))
        _target(root, name)
        if not os.path.samestat(staging.lstat(), identity):
            raise WorkspaceConflict(f"Staging file changed before publishing: {name}")
        original = locks.enter_context(_guard_content(target))
        original_id = os.fstat(original.fileno())
        if not os.path.samestat(original_id, _target(root, name).stat()) or original.read() != before.encode("utf-8"):
            raise WorkspaceConflict(f"File changed before writing: {name}")
        recovery = _recovery_location(root, name, before, after)
        try:
            recovery.mkdir()
        except FileExistsError:
            raise WorkspaceConflict(f"An earlier publication of {name} needs inspection: {recovery}") from None
        backup = recovery / "previous"
        try:
            try:
                _native_replace(target, staging, backup)
            except OSError as exc:
                _restore_if_absent(backup, target)
                if backup.exists():
                    raise WorkspaceConflict(f"Windows interrupted the replacement of {name}. Recoverable file: {backup}") from exc
                raise
            # Editors performing rename-on-save can replace the name despite the content lock.
            # Windows gives us the exact displaced identity, even if it arrived at the last instant.
            if os.path.samestat(backup.lstat(), original_id):
                backup.unlink()
                return
            try:
                published = locks.enter_context(_guard_content(_target(root, name)))
                if os.path.samestat(os.fstat(published.fileno()), identity) and published.read() == after.encode("utf-8"):
                    # Restore the editor's version. Keep the displaced file too: a second racing
                    # editor may have added data or streams since our publication.
                    _native_replace(target, backup, recovery / "displaced")
            except (OSError, ValueError):
                _restore_if_absent(backup, target)
            raise WorkspaceConflict(f"Another editor saved {name} during publication. Recoverable files: {recovery}")
        finally:
            # Remove only the empty directory allocated here. Never recursively clean conflict evidence.
            with suppress(OSError):
                recovery.rmdir()


def _has_named_streams(path):
    import ctypes
    from ctypes import wintypes
    class StreamData(ctypes.Structure):
        _fields_ = [("size", ctypes.c_longlong), ("name", wintypes.WCHAR * 296)]
    kernel = ctypes.WinDLL("kernel32", use_last_error=True)
    first = kernel.FindFirstStreamW
    first.argtypes = (wintypes.LPCWSTR, ctypes.c_int, ctypes.POINTER(StreamData), wintypes.DWORD)
    first.restype = wintypes.HANDLE
    following = kernel.FindNextStreamW
    following.argtypes = (wintypes.HANDLE, ctypes.POINTER(StreamData))
    info = StreamData()
    handle = first(str(path), 0, ctypes.byref(info), 0)
    eof = 38  # ERROR_HANDLE_EOF
    if handle == wintypes.HANDLE(-1).value:
        error = ctypes.get_last_error()
        if error == eof:
            return False
        raise ctypes.WinError(error)
    try:
        while info.name == "::$DATA":
            if not following(handle, ctypes.byref(info)):
                error = ctypes.get_last_error()
                if error == eof:
                    return False
                raise ctypes.WinError(error)
        return True
    finally:
        kernel.FindClose(wintypes.HANDLE(handle))


def _remove_created(root, name, before):
    """Unlink only the known creation; on Windows verify and delete by the same locked handle."""
    path = _target(root, name)
    if os.name != "nt":
        if _read(root, name) != before:
            raise WorkspaceConflict(f"Created file changed before undo: {name}")
        path.unlink()
        return

    import ctypes
    from ctypes import wintypes
    import msvcrt

    kernel = ctypes.WinDLL("kernel32", use_last_error=True)
    create = kernel.CreateFileW
    create.argtypes = (wintypes.LPCWSTR, wintypes.DWORD, wintypes.DWORD, wintypes.LPVOID,
                       wintypes.DWORD, wintypes.DWORD, wintypes.HANDLE)
    create.restype = wintypes.HANDLE
    # GENERIC_READ | DELETE, FILE_SHARE_READ, OPEN_EXISTING, FILE_FLAG_OPEN_REPARSE_POINT
    handle = create(str(path), 0x80010000, 1, None, 3, 0x00200000, None)
    if handle == wintypes.HANDLE(-1).value:
        raise ctypes.WinError(ctypes.get_last_error())
    try:
        fd = msvcrt.open_osfhandle(handle, os.O_RDONLY | os.O_BINARY)
    except BaseException:
        kernel.CloseHandle(wintypes.HANDLE(handle))
        raise
    with os.fdopen(fd, "rb") as stream:
        identity = os.fstat(fd)
        if (not os.path.samestat(identity, _target(root, name).stat())
                or stream.read() != before.encode("utf-8")):
            raise WorkspaceConflict(f"Created file changed before undo: {name}")
        if _has_named_streams(path):
            raise WorkspaceConflict(f"Created file has additional named streams; preserving it: {name}")
        dispose = kernel.SetFileInformationByHandle
        dispose.argtypes = (wintypes.HANDLE, ctypes.c_int, wintypes.LPVOID, wintypes.DWORD)
        dispose.restype = wintypes.BOOL
        flag = ctypes.c_ubyte(1)  # FILE_DISPOSITION_INFO.DeleteFile (BOOLEAN)
        if not dispose(handle, 4, ctypes.byref(flag), ctypes.sizeof(flag)):
            raise ctypes.WinError(ctypes.get_last_error())


def _converge(project, baseline, expected, recovering):
    root = _root(project)
    current = capture(root, list(baseline))
    for name, old in baseline.items():
        if os.name == "nt" and old is not None and expected[name] is not None and old != expected[name]:
            recovery = _recovery_location(root, name, old, expected[name])
            if os.path.lexists(recovery):
                raise WorkspaceConflict(f"An interrupted publication of {name} needs inspection: {recovery}")
        if current[name] != old and not (recovering and current[name] == expected[name]):
            raise WorkspaceConflict(f"Selected file changed since the snapshot: {name}")
    for name, new in expected.items():
        if current[name] != new:
            if new is None:
                _remove_created(root, name, baseline[name])
            else:
                _write(root, name, baseline[name], new)
    observed = capture(root, list(baseline))
    if observed != expected:
        raise WorkspaceConflict("A selected file changed during the write. Inspect the recorded operation.")
    return observed


def apply_changes(project, baseline, changes):
    """Apply a new operation after validating every selected file and proposed change."""
    return _converge(project, baseline, _afterimages(baseline, changes), recovering=False)


def reconcile_changes(project, baseline, changes):
    """Finish a persisted write intent after interruption; refuse any third version."""
    return _converge(project, baseline, _afterimages(baseline, changes), recovering=True)


def restore_changes(project, original, latest, *, recovering=False):
    """Undo only host-touched paths from a durable original/postimage pair."""
    if not isinstance(original, dict) or not isinstance(latest, dict) or original.keys() != latest.keys():
        raise ValueError("Undo requires matching original and final snapshot paths.")
    before, after = {}, {}
    for name, value in original.items():
        if value != latest[name]:
            if latest[name] is None:
                raise ValueError("A recorded host change cannot delete an existing file.")
            before[name] = _text(latest[name], name)
            after[name] = None if value is None else _text(value, name)
    return _converge(project, before, after, recovering=recovering)
