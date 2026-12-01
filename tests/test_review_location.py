import os
from contextlib import nullcontext
from pathlib import Path
import shutil
import subprocess
import sys
import threading

import pytest

from agent_team import review_workspace


def test_private_cwd_cannot_find_live_node_dependencies(tmp_path):
    root = tmp_path / "project"
    job = root / ".workbench/jobs/fixture"
    job.mkdir(parents=True)
    module = root / "node_modules/review-probe"
    module.mkdir(parents=True)
    (module / "index.js").write_text("module.exports = true")
    node = shutil.which("node")
    if not node:
        pytest.skip("Node is required for the parent-directory resolution check")
    folders = []
    for _ in range(2):
        with review_workspace.frozen(root, job) as (base, _):
            with review_workspace.checkout(base) as cwd:
                folders.append(cwd)
                check = subprocess.run([node, "-e", "try { require.resolve('review-probe'); } "
                                        "catch (e) { process.exit(e.code === 'MODULE_NOT_FOUND' ? 0 : 2); } "
                                        "process.exit(1)"], cwd=cwd, capture_output=True)
                assert check.returncode == 0, "review loaded a dependency from the live checkout"
                assert not cwd.is_relative_to(root)
            assert not cwd.exists()
    assert folders[0] == folders[1] == review_workspace.checkout_path(root, job.name)


def test_next_attempt_recovers_its_own_crashed_snapshot(tmp_path):
    root = tmp_path / "project"
    job = root / ".workbench/jobs/fixture"
    job.mkdir(parents=True)
    script = ("from pathlib import Path\nimport os, sys\nfrom agent_team import review_workspace as rw\n"
              "with rw.frozen(Path(sys.argv[1]), Path(sys.argv[2])) as (base, _):\n"
              " with rw.checkout(base) as cwd:\n"
              "  (cwd / 'stale').write_text('aborted')\n  os._exit(19)\n")
    env = {**os.environ, "PYTHONPATH": str(Path(__file__).resolve().parents[1] / "src")}
    proc = subprocess.run([sys.executable, "-B", "-c", script, str(root), str(job)], env=env, timeout=20)
    assert proc.returncode == 19
    with review_workspace.frozen(root, job) as (base, _):
        with review_workspace.checkout(base) as cwd:
            assert not (cwd / "stale").exists()
    assert not cwd.exists() and not base.exists()


def test_unowned_checkout_is_never_removed(tmp_path):
    root = tmp_path / "project"
    job = root / ".workbench/jobs/fixture"
    job.mkdir(parents=True)
    with review_workspace.frozen(root, job) as (base, _):
        cwd = review_workspace.checkout_path(root, job.name)
        cwd.mkdir()
        sentinel = cwd / "mine"
        try:
            sentinel.write_text("untouched")
            with pytest.raises((FileExistsError, RuntimeError)):
                with review_workspace.checkout(base):
                    pytest.fail("unowned checkout accepted")
            assert sentinel.read_text() == "untouched"
        finally:
            sentinel.unlink()
            cwd.rmdir()


def test_git_plumbing_respects_review_cwd(tmp_path, monkeypatch):
    if not shutil.which("git"):
        pytest.skip("Git is not installed")
    live, copy = tmp_path / "live", tmp_path / "copy"
    live.mkdir()
    copy.mkdir()
    for folder in (live, copy):
        subprocess.run(["git", "init", "-q"], cwd=folder, check=True)
    monkeypatch.setenv("GIT_DIR", str(live / ".git"))
    monkeypatch.setenv("GIT_WORK_TREE", str(live))
    found = review_workspace._git(copy, "rev-parse", "--absolute-git-dir")
    assert Path(os.fsdecode(found).strip()).resolve() == (copy / ".git").resolve()
    assert os.environ["GIT_DIR"] == str(live / ".git")


def test_shallow_history(tmp_path):
    root = tmp_path / "p"
    root.mkdir()
    job = root / ".workbench/jobs/fixture"
    job.mkdir(parents=True)

    def git(cwd, *args):
        return subprocess.check_output(["git", "-c", "user.name=Fixture", "-c", "user.email=fixture@example.test",
                                        "-c", "core.hooksPath=NUL", *args], cwd=cwd).strip()

    git(root, "init", "-q", "--template=")
    for version in ("previous", "current"):
        (root / "model").write_text(version)
        git(root, "add", "model")
        git(root, "commit", "-qm", version)
    head = git(root, "rev-parse", "HEAD")
    (root / ".git/shallow").write_bytes(head + b"\n")
    with review_workspace.frozen(root, job) as (base, _):
        with review_workspace.checkout(base) as cwd:
            assert git(cwd, "log", "--format=%s") == b"current"
            assert git(cwd, "rev-parse", "--is-shallow-repository") == b"true"


@pytest.mark.parametrize("provider", ["codex", "claude"])
def test_review_cli_does_not_inherit_a_live_git_target(tmp_path, monkeypatch, provider):
    from agent_team import runner
    from workbench import claude_install, codex, codex_telemetry

    monkeypatch.setenv("GIT_INDEX_FILE", str(tmp_path / "private-index"))
    monkeypatch.setattr(runner, "browser_mcp", lambda *args, **kwargs: None)
    monkeypatch.setattr(codex, "executable", lambda _: "synthetic")
    monkeypatch.setattr(claude_install, "find_cli", lambda: "synthetic")
    monkeypatch.setattr(claude_install, "cli_status", lambda *args, **kwargs: {"logged_in": True})
    monkeypatch.setattr(codex_telemetry, "capture_runtime", lambda: nullcontext(codex_telemetry.RuntimeCapture()))

    class Seen(Exception):
        pass

    def launch(args, **opts):
        assert "GIT_INDEX_FILE" not in (opts.get("env") or os.environ)
        assert Path(opts["cwd"]).resolve() == tmp_path
        raise Seen()

    monkeypatch.setattr(subprocess, "Popen", launch)
    with pytest.raises(Seen):
        runner._call_once(tmp_path, "fixture", {"provider": provider, "model": "fixture", "effort": "default"},
                          "reviewer", "verify", {}, {}, write=False, session={}, images=[], time_limit=5,
                          stop=threading.Event(), observer=lambda *args: None, control_project=tmp_path.parent)
