from pathlib import Path
import subprocess

import pytest

from agent_team import jobs, runner, server


@pytest.mark.parametrize("aborts", [False, True])
def test_review_never_restores_concurrent_edits(tmp_path, monkeypatch, aborts):
    original = tmp_path / "project"
    original.mkdir()
    source = original / "source.txt"
    source.write_text("candidate")
    seen = []

    def review(directory, *args, **kwargs):
        copy = Path(directory)
        seen.append(copy)
        source.write_text("next user edit")
        (original / "new.txt").write_text("mine")
        assert (copy / "source.txt").read_text() == "candidate"
        (copy / "source.txt").write_text("reviewer edit")
        (copy / "scratch.txt").write_text("temporary")
        if aborts:
            raise RuntimeError("review interrupted")
        return {"verdict": "pass", "findings": []}

    monkeypatch.setattr(jobs, "spawn", runner.run_job)
    monkeypatch.setattr(runner, "_call", review)
    reply = server.team_start({"project": str(original), "task": "review", "mode": "review"})
    assert source.read_text() == "next user edit"
    assert (original / "new.txt").read_text() == "mine"
    assert not (original / "scratch.txt").exists()
    assert len(seen) == 1 and not seen[0].exists()
    state = jobs.load(original, reply["job_id"])
    assert state["status"] == ("failed" if aborts else "awaiting_lead")
    assert len(state["rounds"][0]["review_snapshot"]["sha256"]) == 64


def test_git_review_freezes_dirty_untracked_and_selected_ignored_inputs(tmp_path, monkeypatch):
    project = tmp_path / "project"
    project.mkdir()
    def git(cwd, *args):
        return subprocess.check_output(["git", "-c", "user.email=fixture@example.test", "-c",
                                        "user.name=Fixture", *args], cwd=cwd).strip()
    git(project, "init", "-q")
    (project / ".gitignore").write_text(".workbench/\ncache/\n")
    (project / "tracked").write_text("committed")
    git(project, "add", ".")
    git(project, "commit", "-qm", "base")
    commit = git(project, "rev-parse", "HEAD")
    (project / "tracked").write_text("dirty")
    (project / "new").write_bytes(b"\0new")
    (project / "cache").mkdir()
    (project / "cache" / "asset").write_text("included")
    (project / "cache" / "unused").write_text("not requested")
    snapshots = []
    def review(directory, *args, **kwargs):
        copy = Path(directory)
        assert (copy / "tracked").read_text() == "dirty"
        assert (copy / "new").read_bytes() == b"\0new"
        assert (copy / "cache/asset").read_text() == "included"
        assert not (copy / "cache/unused").exists()
        assert git(copy, "rev-parse", "HEAD") == commit
        assert not (copy / ".workbench/jobs").exists()
        assert not git(copy, "remote")
        snapshots.append(args[4]["review_snapshot"])
        return {"verdict": "pass"}
    monkeypatch.setattr(jobs, "spawn", runner.run_job)
    monkeypatch.setattr(runner, "_call", review)
    for version in ("A", "B"):
        (project / "newer").write_text(version)
        result = server.team_start({"project": str(project), "task": "review", "mode": "review",
                                    "review_inputs": ["cache/asset"]})
        state = jobs.load(project, result["job_id"])
        assert state["status"] == "awaiting_lead", state.get("error")
    assert snapshots[0]["sha256"] != snapshots[1]["sha256"]
