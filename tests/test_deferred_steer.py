"""Exercise queued instructions and review evidence without an account or a live host."""
import base64
import json
from pathlib import Path

import pytest

from agent_team import browser, config, jobs, runner, server
from workbench import codex


@pytest.mark.parametrize("boundary", ["completed", "urgent", "cancelled", "failed"])
def test_ordinary_instructions_leave_current_call_running(tmp_path, monkeypatch, boundary):
    monkeypatch.setattr(jobs, "spawn", lambda *args: None)
    job_id = server.team_start({"project": str(tmp_path), "task": "verify", "review": False})["job_id"]
    ref = {"project": str(tmp_path), "job_id": job_id}
    completed = []
    seen = []

    def execute(_, __, member, role, system, material, schema, *, session, observer, stop, **kwargs):
        if session.get("resume"):
            assert session["id"] == "original"
            seen.extend(item["instruction"] for item in material["live_instructions"])
            observer("message", "processing the batch")
            return {"summary": "adopted", "verification": "fixture"}
        observer("session", {"id": "original"})
        for text in ["use blue", "check contrast"]:
            server.team_steer({**ref, "instructions": text, "delivery": "after_call"})
        if stop.wait(0.4):
            raise RuntimeError("the in-progress command was interrupted by ordinary instructions")
        if boundary == "cancelled":
            server.team_cancel(ref)
        elif boundary == "urgent":
            server.team_steer({**ref, "instructions": "stop the current command"})
        if boundary in ("cancelled", "urgent"):
            assert stop.wait(5)
            raise RuntimeError("interrupted")
        if boundary == "failed":
            raise RuntimeError("original call failed")
        completed.append("first command finished")
        return {"summary": "first pass", "verification": "fixture"}

    monkeypatch.setattr(runner, "_call_once", execute)
    runner.run_job(tmp_path, job_id)
    result = server.team_wait({**ref, "seconds": 1})
    if boundary in ("failed", "cancelled"):
        assert result["status"] == boundary
        if boundary == "failed":
            assert "original call failed" in result["error"]
        expected = "undelivered" if boundary == "failed" else "cancelled"
        assert [item["status"] for item in result["instructions"]] == [expected, expected]
        assert not completed and not seen
    else:
        assert result["status"] == "awaiting_lead", result.get("error")
        assert result["round"] == 1
        assert completed == (["first command finished"] if boundary == "completed" else [])
        expected = ["use blue", "check contrast"]
        if boundary == "urgent":
            expected.append("stop the current command")
        assert seen == expected
        assert all(item["session_id"] == "original" for item in result["instructions"])
        assert all(item["status"] == "delivered" for item in result["instructions"])


def test_invalid_delivery_mode_rejected_before_queueing(tmp_path):
    state = jobs.create(tmp_path, {}, config.DEFAULT)
    with pytest.raises(ValueError, match="delivery"):
        server.team_steer({"project": str(tmp_path), "job_id": state["id"],
                           "instructions": "add a test", "delivery": "later-ish"})
    assert not jobs.instructions(tmp_path, state["id"])


@pytest.mark.parametrize("role", ["worker", "reviewer"])
def test_long_batch_can_yield_naturally_for_new_deferred_input(tmp_path, monkeypatch, role):
    project = tmp_path / "project"
    project.mkdir()
    state = jobs.create(project, {"mode": "review" if role == "reviewer" else "work"}, config.DEFAULT)
    state.update(round=2, status="reviewing" if role == "reviewer" else "working")
    jobs.save(project, state)
    ref = {"project": str(project), "job_id": state["id"]}
    existing = server.team_steer({**ref, "instructions": "already in prompt", "delivery": "after_call"})
    existing_id = existing["instruction"]["id"]
    review_cwd = tmp_path / "private-review"
    review_cwd.mkdir()
    observed = []

    def execute(cwd, _job, member, who, system, material, schema, *, session, observer, stop, **kwargs):
        point = material["batch_checkpoint"]
        inbox = Path(point["path"])
        assert inbox == jobs.job_dir(project, state["id"]) / "instructions.json"
        assert point["match"] == {"role": role, "round": 2, "status": "queued", "delivery": "after_call"}
        def new_pending():
            return [row["id"] for row in json.loads(inbox.read_text(encoding="utf-8"))
                    if row["id"] not in point["exclude_ids"]
                    and all(row.get(k) == v for k, v in point["match"].items())]

        # The caller can receive its initial live instructions before the first runtime receipt.
        assert new_pending() == []
        observer("session", {"id": "original"})
        observer("message", "working on this batch")
        if not session.get("resume"):
            assert point["exclude_ids"] == [existing_id]
            arrived = server.team_steer({**ref, "instructions": "verify contrast", "delivery": "after_call"})
            observer("message", "【阶段】 previous command finished")
            assert not stop.wait(0.25)
            assert new_pending() == [arrived["instruction"]["id"]]
            observed.append("finished and yielded")
            return {"summary": "first batch saved"}
        assert session["id"] == "original"
        assert [item["instruction"] for item in material["live_instructions"]] == ["verify contrast"]
        observed.append("continued")
        return {"summary": "complete"}

    monkeypatch.setattr(runner, "_call_once", execute)
    result = runner._call(review_cwd if role == "reviewer" else project, state["id"], config.DEFAULT[role],
                          role, "", {}, {}, write=role == "worker", session={}, images=[], time_limit=5,
                          control_project=project if role == "reviewer" else None)
    assert result["summary"] == "complete"
    assert observed == ["finished and yielded", "continued"]


@pytest.mark.parametrize("activity", ["session-only", "message-only"])
def test_incomplete_receipt_is_not_delivered_or_replayed(tmp_path, monkeypatch, activity):
    monkeypatch.setattr(jobs, "spawn", lambda *args: None)
    job_id = server.team_start({"project": str(tmp_path), "task": "verify", "review": False})["job_id"]
    ref = {"project": str(tmp_path), "job_id": job_id}
    server.team_steer({**ref, "instructions": "check contrast", "delivery": "after_call"})
    calls = []

    def execute(*args, observer, **kwargs):
        calls.append(activity)
        if len(calls) > 1:
            raise RuntimeError("fragment with no delivery receipt was replayed")
        if activity == "session-only":
            observer("session", {"id": "original"})
        else:
            observer("message", "unbound activity")
        return {"summary": "incomplete host stream"}

    monkeypatch.setattr(runner, "_call_once", execute)
    runner.run_job(tmp_path, job_id)
    result = server.team_wait({**ref, "seconds": 1})
    assert result["status"] == "failed"
    assert result["instructions"][0]["status"] == "undelivered"
    assert len(calls) == 1


def test_snapshot_evidence(tmp_path, monkeypatch):
    project, snapshot = tmp_path / "p", tmp_path / "snapshot"
    project.mkdir()
    snapshot.mkdir()
    state = jobs.create(project, {"mode": "review"}, config.DEFAULT)
    state.update(round=1, status="reviewing")
    jobs.save(project, state)
    ref = {"project": str(project), "job_id": state["id"]}
    server.team_steer({**ref, "instructions": "verify the button", "delivery": "after_call"})
    monkeypatch.setattr(browser, "find_browser", lambda: "synthetic")

    class Capture:
        def screenshot(self, selector, full):
            return base64.b64encode(b"captured").decode(), None

    def execute(cwd, model, effort, prompt, schema, stop, *, mcp, **kwargs):
        assert Path(cwd) == snapshot
        assert "verify the button" in prompt
        args = mcp["agent_browser"]["args"]
        root = args[args.index("--root") + 1]
        assert Path(root) == snapshot
        capture = browser._Session(root, state["id"], evidence_root=args[args.index("--evidence-root") + 1])
        capture.browser = Capture()
        shot = capture.run("browser_screenshot", {})
        assert shot["persisted"], shot.get("evidence_error")
        assert Path(shot["path"]).is_relative_to(project)
        assert Path(shot["path"]).read_bytes() == b"captured"
        codex._publish("session", {"id": "review-session"})
        codex._publish("message", "【阶段】checked snapshot")
        return {"summary": "verified"}

    monkeypatch.setattr(codex, "run_schema", execute)
    member = {"provider": "codex", "model": "fixture", "effort": "default"}
    answer = runner._call(snapshot, state["id"], member, "reviewer", "review", {}, {}, write=False,
                          session={}, images=[], time_limit=5, control_project=project)
    assert answer["summary"] == "verified"
    assert jobs.instructions(project, state["id"])[0]["status"] == "delivered"
    events = (jobs.job_dir(project, state["id"]) / "events.jsonl").read_text(encoding="utf-8").splitlines()
    assert any(json.loads(line)["kind"] == "milestone" for line in events)
    assert not (snapshot / ".workbench").exists()


def test_fallback_keeps_delivered_and_pending_instructions(tmp_path, monkeypatch):
    from workbench.limits import QuotaExhausted

    monkeypatch.setattr(jobs, "spawn", lambda *args: None)
    job_id = server.team_start({"project": str(tmp_path), "task": "verify", "review": False})["job_id"]
    ref = {"project": str(tmp_path), "job_id": job_id}
    server.team_steer({**ref, "instructions": "original instruction"})
    seen = []

    def execute(_, __, member, who, system, material, schema, *, observer, session, **kwargs):
        identity = session.get("id") or "primary-session"
        observer("session", {"id": identity})
        observer("message", "checking the requested behaviour")
        if member["provider"] == "codex":
            server.team_steer({**ref, "instructions": "queued before limit", "delivery": "after_call"})
            raise QuotaExhausted("codex", "five_hour")
        seen.extend(item["text"] for item in material["delivered_instructions"])
        seen.extend(item["instruction"] for item in material["live_instructions"])
        assert identity != "primary-session"
        return {"summary": "verified", "verification": "fixture"}

    monkeypatch.setattr(runner, "_call_once", execute)
    runner.run_job(tmp_path, job_id)
    result = server.team_wait({**ref, "seconds": 1})
    assert result["status"] == "awaiting_lead", result.get("error")
    assert seen == ["original instruction", "queued before limit"]
    receipts = result["instructions"]
    assert all(item["status"] == "delivered" for item in receipts)
    assert receipts[0]["session_id"] != receipts[1]["session_id"]
