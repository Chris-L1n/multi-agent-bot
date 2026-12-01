"""Archive only the exact CLI sessions and working directories belonging to a team job."""
import json
import os
from pathlib import Path
import re

import pytest

from agent_team import config, jobs, review_workspace, runner, timeline


def stamp(minute):
    return f"2026-11-27T18:{minute:02}:00Z"


def write_session(provider, identity, cwd, entries, *, filename_id=None):
    if provider == "claude":
        # Claude can keep resumes in an ancestor bucket. Scope is proven from the JSONL.
        slug = re.sub(r"[^a-zA-Z0-9-]", "-", cwd.anchor)
        path = Path(os.environ["CLAUDE_CONFIG_DIR"]) / "projects" / slug / f"{filename_id or identity}.jsonl"
        lines = [{"type": speaker, "sessionId": identity, "cwd": str(cwd), "turnOrigin": "sdk",
                  "timestamp": stamp(minute), "message": {"content": text}}
                 for minute, speaker, text in entries]
    else:
        path = Path(os.environ["CODEX_HOME"]) / "sessions" / f"rollout-date-{filename_id or identity}.jsonl"
        lines = [{"type": "session_meta", "payload": {"id": identity, "cwd": str(cwd)}}]
        for minute, speaker, text in entries:
            lines.append({"type": "response_item", "timestamp": stamp(minute),
                          "payload": {"type": "message", "role": speaker, "content": [
                              {"type": "input_text" if speaker == "user" else "output_text", "text": text}]}})
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text("".join(json.dumps(line) + "\n" for line in lines), encoding="utf-8")


@pytest.mark.parametrize(("original", "alternate"), [("claude", "codex"), ("codex", "claude")])
def test_transcript_keeps_both_providers_and_rounds_of_an_isolated_review(tmp_path, original, alternate):
    state = jobs.create(tmp_path, {"instructions": "test"}, config.DEFAULT)
    state["created"] = stamp(0)
    cwd = jobs.job_dir(tmp_path, state["id"]) / "review-workspace"  # Already cleaned up at finish.
    first = {"provider": original, "model": "first-model", "id": "first-session", "cwd": str(cwd), "round": 1}
    second = {"provider": alternate, "model": "second-model", "id": "next-session", "cwd": str(cwd), "round": 1}
    state["sessions"]["reviewer"] = {k: second[k] for k in ("provider", "id")}
    state["role_sessions"] = {"reviewer": [first, second, {**second, "round": 2}]}
    state["rounds"] = [{"round": 1, "started": stamp(1), "quota_handoffs": [
        {"role": "reviewer", "from": first, "to": second, "time": stamp(4), "reason": "quota exhausted"}]},
                       {"round": 2, "started": stamp(8)}]
    write_session(original, "first-session", cwd, [(2, "user", "input one"), (3, "assistant", "original note")])
    write_session(alternate, "next-session", cwd, [(4, "user", "handoff"), (5, "assistant", "taking over"),
                  (6, "user", "steer within round"), (7, "assistant", "still first round"),
                  (8, "user", "new round"), (9, "assistant", "second round")])
    record, readable = timeline.write(tmp_path, state)
    meta, *rows = [json.loads(line) for line in (tmp_path / record).read_text("utf-8").splitlines()]
    notes = [(x["text"], x["provider"], x["model"], x["round"]) for x in rows if x["speaker"] == "reviewer"]
    assert notes == [("original note", original, "first-model", 1), ("taking over", alternate, "second-model", 1),
                     ("still first round", alternate, "second-model", 1), ("second round", alternate, "second-model", 2)]
    assert meta["meta"]["role_sessions"] == state["role_sessions"]
    switches = [r for r in rows if r.get("kind") == "quota_handoff"]
    assert len(switches) == 1 and switches[0]["time"] == stamp(4)
    assert switches[0]["role"] == "reviewer" and switches[0]["round"] == 1
    assert "first-model" in switches[0]["text"] and "second-model" in switches[0]["text"]
    assert "quota exhausted" in (tmp_path / readable).read_text("utf-8")


@pytest.mark.parametrize("provider", ["claude", "codex"])
def test_history_does_not_import_another_job_project_or_native_id(tmp_path, provider):
    project = tmp_path / "project"
    project.mkdir()
    state = jobs.create(project, {"instructions": "test"}, config.DEFAULT)
    wanted = jobs.job_dir(project, state["id"]) / "review-workspace"
    other_job = project / ".workbench" / "jobs" / "unrelated" / "review-workspace"
    unrelated = tmp_path / "other-project"
    notes = [(1, "assistant", "private")]
    write_session(provider, "other", wanted, notes, filename_id="mismatch")
    write_session(provider, "different-cwd", other_job, notes)
    write_session(provider, "external", unrelated, notes)
    write_session(provider, "real-role", wanted, notes)
    state["role_sessions"] = {"reviewer": [
        {"provider": provider, "id": identity, "cwd": str(cwd), "model": "m", "round": 1}
        for identity, cwd in (("mismatch", wanted), ("different-cwd", wanted),
                              ("external", unrelated), ("*", wanted))]}
    # Even a matching latest-session pointer must not expand the authorized cwd.
    state["sessions"]["reviewer"] = {"provider": provider, "id": "different-cwd"}
    assert not timeline._role_rows(project, state, "reviewer")


def test_archives_the_exact_external_review_cwd_only(tmp_path, monkeypatch):
    state = jobs.create(tmp_path, {"instructions": "test"}, config.DEFAULT)
    state["rounds"] = [{"round": 1, "started": stamp(0)}]
    cwd = tmp_path.parent / "review-host" / state["id"]
    monkeypatch.setattr(review_workspace, "checkout_path", lambda project, job_id: cwd, raising=False)
    for loc, identity in ((cwd, "correct"), (cwd.parent / "another", "wrong")):
        write_session("codex", identity, loc, [(1, "assistant", identity)])
        state.setdefault("role_sessions", {}).setdefault("reviewer", []).append(
            {"provider": "codex", "id": identity, "model": "codex", "cwd": str(loc), "round": 1})
    assert [row["text"] for row in timeline._role_rows(tmp_path, state, "reviewer")] == ["correct"]


def test_handoff_keeps_test_receipts_from_each_provider_under_one_round_limit(tmp_path, monkeypatch):
    from agent_team import evidence

    state = jobs.create(tmp_path, {"instructions": "test"}, config.DEFAULT)
    state.update(round=1, status="working")
    jobs.save(tmp_path, state)
    monkeypatch.setattr(evidence, "MAX_TEST_RECEIPTS", 2)
    sample = {"type": "command_execution", "command": "python -m pytest", "exit_code": 0,
              "aggregated_output": "1 passed in 0.1s"}
    for provider in ("claude", "codex", "codex"):
        observer = runner._observer(tmp_path, state["id"], "worker", provider=provider)
        observer("tool_result", sample)
    receipt = jobs.job_dir(tmp_path, state["id"]) / "evidence" / "round-1-worker-tests.json"
    rows = json.loads(receipt.read_text("utf-8"))["runs"]
    assert [(r["provider"], r["counts"]) for r in rows] == [("claude", {"passed": 1}), ("codex", {"passed": 1})]
