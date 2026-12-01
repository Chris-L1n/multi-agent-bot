"""Create a disposable review checkout without sharing writable files with the live project."""
import hashlib
import os
from pathlib import Path
import re
import shutil
import stat
import subprocess
import tempfile
from contextlib import contextmanager

from workbench import codex, project_changes
from workbench.git_env import checkout_env
from . import jobs, store

RESERVED = {".git", ".hg", ".svn", ".workbench"}


def _fs(path):
    """Use long paths for private copies even when Windows long-path policy is disabled."""
    value = str(path)
    if os.name != "nt" or value.startswith("\\\\?\\"):
        return path
    if value.startswith("\\\\"):
        return Path("\\\\?\\UNC\\" + value[2:])
    return Path("\\\\?\\" + value)


def _remove_readonly(function, path, error):
    if not isinstance(error[1], PermissionError) or _linked(Path(path)):
        raise error[1]
    os.chmod(path, stat.S_IWRITE | stat.S_IREAD)
    function(path)


def _linked(path):
    info = path.lstat()
    return stat.S_ISLNK(info.st_mode) or bool(getattr(info, "st_file_attributes", 0)
                                              & stat.FILE_ATTRIBUTE_REPARSE_POINT)


def validate_inputs(project, inputs):
    if not isinstance(inputs, list) or not all(isinstance(name, str) and name for name in inputs):
        raise ValueError("review_inputs must be a list of project-relative paths")
    for name in inputs:
        rel = Path(name)
        if (rel.anchor or not rel.parts or ".." in rel.parts
                or any(p.lower() in RESERVED or ":" in p for p in rel.parts)):
            raise ValueError("review_inputs must stay in ordinary project files")
        path = _fs(Path(project).resolve())
        for part in rel.parts:
            path = path / part
            if _linked(path):
                raise ValueError(f"review input crosses a link: {name}")
    return inputs


def _git(cwd, *args, check=True):
    result = subprocess.run(["git", "-c", "core.longpaths=true", "-c", "core.hooksPath=NUL"
                             if os.name == "nt" else "core.hooksPath=/dev/null", *args],
                            cwd=cwd, env=checkout_env(), capture_output=True, creationflags=codex.NO_WINDOW, timeout=180)
    if check and result.returncode:
        raise RuntimeError(f"Git {args[0]} failed in the review checkout: "
                           + result.stderr.decode("utf-8", "replace").strip()[:500])
    return result.stdout if result.returncode == 0 else None


def _files(root, inputs, is_git):
    files, skipped = {}, set()

    def collect(rel, recursive=False, explicit=False):
        if any(part.lower() in RESERVED for part in rel.parts):
            return
        path = _fs(root) / rel
        if not path.exists() and not path.is_symlink():
            return  # A tracked working-tree deletion stays deleted.
        if any(_linked(_fs(root) / parent) for parent in reversed((rel, *rel.parents)) if parent.parts):
            skipped.add(rel.as_posix())
            return
        info = path.stat()
        if stat.S_ISREG(info.st_mode):
            files[rel.as_posix()] = (info.st_size, info.st_mtime_ns, info.st_mode)
        elif recursive and stat.S_ISDIR(info.st_mode):
            for child in path.iterdir():
                if explicit or child.name not in project_changes.SKIP_DIRS:
                    collect(rel / child.name, True, explicit)
        elif rel.parts:
            skipped.add(rel.as_posix())

    if is_git:
        listing = _git(root, "ls-files", "-z", "--cached", "--others", "--exclude-standard", "--", ".")
        for name in listing.split(b"\0"):
            if name:
                collect(Path(os.fsdecode(name)))
    else:
        collect(Path(), True)
    for name in inputs:
        collect(Path(name), True, True)
    return files, skipped


def _git_state(root):
    try:
        top = _git(root, "rev-parse", "--show-toplevel", check=False)
    except FileNotFoundError:
        return False, None, False
    if not top:
        return False, None, False
    at_root = Path(os.fsdecode(top).strip()).resolve() == root
    revision = _git(root, "rev-parse", "--verify", "HEAD", check=False)
    return True, revision.decode().strip() if revision else None, at_root


def checkout_path(project, job_id):
    """Stable across revisions; language/tool discovery must never walk up into the live project."""
    root = Path(project).resolve()
    origin = jobs.job_dir(root, job_id)
    key = hashlib.sha256(os.fsencode(os.path.normcase(str(origin)))).hexdigest()[:28]
    parent = Path(tempfile.gettempdir()).resolve(strict=True)
    if parent.is_relative_to(root):
        raise ValueError("The system temporary directory must be outside the project for isolated reviews.")
    return parent / ("agent-team-review-" + key)


def _identity(folder):
    if _linked(folder) or folder.resolve().parent != folder.parent or not folder.is_dir():
        raise RuntimeError("Review directory was replaced. Left the replacement untouched.")
    info = folder.stat()
    if not info.st_ino:
        raise RuntimeError("Cannot identify private review directory on this filesystem.")
    # Windows ctime is creation time on Python 3.11. Unix ctime changes when files are added.
    birth = getattr(info, "st_birthtime_ns", info.st_ctime_ns if os.name == "nt" else None)
    return [info.st_dev, info.st_ino, birth]


@contextmanager
def _private_folder(job_folder, folder):
    owner = _fs(job_folder) / (".base-owner.json" if folder.parent == job_folder else ".checkout-owner.json")
    if os.path.lexists(folder):
        previous = store.read_json(owner)
        if (not isinstance(previous, dict) or previous.get("path") != str(folder)
                or previous.get("identity") != _identity(folder) or jobs.alive(previous.get("pid"))):
            raise RuntimeError("Private review directory exists without confirmed abandoned ownership.")
        shutil.rmtree(_fs(folder), onerror=_remove_readonly)
    folder.mkdir(mode=0o700)
    identity = _identity(folder)
    try:
        store.write_json(owner, {"path": str(folder), "identity": identity, "pid": os.getpid()})
        yield folder
    finally:
        if os.path.lexists(folder):
            if _identity(folder) != identity:
                raise RuntimeError("Review checkout was replaced. Left the replacement untouched.")
            shutil.rmtree(_fs(folder), onerror=_remove_readonly)
        owner.unlink(missing_ok=True)


@contextmanager
def checkout(base):
    """Each reviewer attempt sees the same bytes, even after another provider wrote or failed."""
    job = base.parent
    project = job.parents[2]  # <project>/.workbench/jobs/<id>
    with _private_folder(job, checkout_path(project, job.name)) as folder:
        shutil.copytree(_fs(base), _fs(folder), dirs_exist_ok=True)
        yield folder


@contextmanager
def frozen(project, job_folder, inputs=()):
    root, job_folder = Path(project).resolve(strict=True), Path(job_folder)
    if job_folder.resolve(strict=True) != job_folder or not job_folder.is_relative_to(root / ".workbench" / "jobs"):
        raise ValueError("review checkout must belong to this job")
    with _private_folder(job_folder, job_folder / "review-base") as folder:
        is_git, revision, at_root = _git_state(root)
        if is_git:
            object_format = ["--object-format=sha256"] if revision and len(revision) == 64 else []
            _git(folder, "init", "-q", "--template=", *object_format)
            _git(folder, "config", "--local", "core.longpaths", "true")
        if revision and at_root:
            # Transfer the reachable history without a remote, shared objects, or a transport shell.
            bundle = folder / ".git/review.bundle"
            _git(root, "bundle", "create", str(bundle), "HEAD")
            _git(folder, "bundle", "unbundle", str(bundle))
            (_fs(folder) / ".git/review.bundle").unlink()
            if _git(root, "rev-parse", "--is-shallow-repository").strip() == b"true":
                location = _git(root, "rev-parse", "--path-format=absolute", "--git-path", "shallow")
                shallow = _fs(Path(os.fsdecode(location).strip()))
                if _linked(shallow) or not shallow.is_file():
                    raise ValueError("Invalid shallow repository metadata")
                boundaries = shallow.read_bytes().splitlines()
                if not boundaries or any(len(ref) != len(revision) or not re.fullmatch(b"[0-9a-f]+", ref)
                                         for ref in boundaries):
                    raise ValueError("Invalid shallow commit boundary")
                (_fs(folder) / ".git/shallow").write_bytes(b"\n".join(boundaries) + b"\n")
            _git(folder, "update-ref", "--no-deref", "HEAD", revision)
            _git(folder, "read-tree", revision)
        inputs = validate_inputs(root, list(inputs))
        files, skipped = _files(root, inputs, is_git)
        fingerprint = hashlib.sha256()
        for name, (_, _, mode) in sorted(files.items()):
            source, dest = _fs(root) / name, _fs(folder) / name
            dest.parent.mkdir(parents=True, exist_ok=True)
            digest = hashlib.sha256()
            with source.open("rb") as reader, dest.open("xb") as writer:
                while chunk := reader.read(1024 * 1024):
                    writer.write(chunk)
                    digest.update(chunk)
            shutil.copymode(source, dest)
            fingerprint.update(os.fsencode(name) + b"\0" + str(mode).encode() + b"\0" + digest.digest())
        if (files, skipped) != _files(root, inputs, is_git) or _git_state(root) != (is_git, revision, at_root):
            raise RuntimeError("Review inputs changed while the snapshot was being copied. Retry on a stable version.")
        yield folder, {"sha256": fingerprint.hexdigest(), "git_head": revision, "files": len(files),
                       "review_inputs": inputs, "omitted_links_or_special": len(skipped),
                       "omitted_examples": sorted(skipped)[:20]}
