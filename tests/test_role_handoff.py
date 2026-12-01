from pathlib import Path
import pytest

from agent_team import config, jobs, runner, server
from workbench.limits import QuotaExhausted


@pytest.mark.parametrize("role,primary", [("worker", "codex"), ("reviewer", "claude")])
def test_quota_switches_only_that_role_and_keeps_partial_work(tmp_path, monkeypatch, role, primary):
    project = tmp_path / "project"
    project.mkdir()
    (project / "task.txt").write_text("start")
    calls = []
    alternate = "claude" if primary == "codex" else "codex"
    def execute(cwd, job_id, member, who, system, material, schema, **opts):
        calls.append((member["provider"], opts["session"].copy(), Path(cwd)))
        if len(calls) == 1:
            opts["session"]["id"] = "primary-session"
            if who == "worker":
                (Path(cwd) / "task.txt").write_text("partial")
            else:
                (Path(cwd) / "task.txt").write_text("reviewer scratch")
                (project / "task.txt").write_text("concurrent user edit")
            raise QuotaExhausted(primary, "five_hour")
        assert opts["session"].get("id") != "primary-session" and not opts["session"]["resume"]
        assert material["quota_handoff"]["from"]["provider"] == primary
        assert (Path(cwd) / "task.txt").read_text() == ("partial" if who == "worker" else "start")
        return {"summary": "done", "verdict": "pass", "thread_id": "alternate-session"}
    monkeypatch.setattr(runner, "_call", execute)
    monkeypatch.setattr(jobs, "spawn", runner.run_job)
    key = server.team_start({"project": str(project), "task": "check",
                             "mode": "review" if role == "reviewer" else "work", "review": False})
    state = jobs.load(project, key["job_id"])
    assert state["status"] == "awaiting_lead", state["error"]
    assert [item[0] for item in calls] == [primary, alternate]
    assert calls[0][2] == calls[1][2]
    report = state["rounds"][0]["review" if role == "reviewer" else "worker"]
    assert report["provider"] == alternate
    if role == "reviewer":
        assert (project / "task.txt").read_text() == "concurrent user edit"


@pytest.mark.parametrize("enabled,expected", [(False, 1), (True, 2)])
def test_exhausted_alternate_never_bounces_between_models(tmp_path, monkeypatch, enabled, expected):
    calls = []
    def exhaust(cwd, job_id, member, *args, **kwargs):
        calls.append(member["provider"])
        raise QuotaExhausted(member["provider"])
    monkeypatch.setattr(runner, "_call", exhaust)
    monkeypatch.setattr(jobs, "spawn", runner.run_job)
    key = server.team_start({"project": str(tmp_path), "task": "check", "review": False,
                             "quota_fallback": enabled})
    state = jobs.load(tmp_path, key["job_id"])
    assert state["status"] == "failed"
    assert len(calls) == expected


def test_legacy_review_session_bound_to_live_folder_starts_fresh_after_upgrade(tmp_path, monkeypatch):
    project = tmp_path / "old-project"
    project.mkdir()
    state = jobs.create(project, {"instructions": "check"}, config.DEFAULT)
    state["round"] = 1
    state["rounds"] = [{"round": 1}]
    state["sessions"]["reviewer"] = {"provider": "claude", "id": "legacy-live-review"}
    jobs.save(project, state)
    sessions = []
    def inspect(cwd, *args, **options):
        sessions.append(options["session"].copy())
        return {"verdict": "pass"}
    monkeypatch.setattr(runner, "_call", inspect)
    runner.run_review(str(project), state, review_only=True)
    assert not sessions[0]["resume"] and sessions[0]["id"] != "legacy-live-review"
    assert any(s["id"] == "legacy-live-review" for s in state["role_sessions"]["reviewer"])
