"""Live user decisions and observed test receipts, using synthetic projects and streams."""
import json
from pathlib import Path
import os
import subprocess
import sys

import pytest

from agent_team import config, evidence, jobs, runner, server
from workbench import claude_cli, codex


def test_delivered_worker_correction_reaches_review_and_revision(tmp_path, monkeypatch):
    project = tmp_path / "project"
    project.mkdir()
    monkeypatch.setattr(jobs, "spawn", lambda *_: None)
    calls = []

    def execute(_, job_id, member, role, system, material, schema, *, session, observer, **kwargs):
        calls.append((role, material))
        observer("session", {"id": session.get("id") or role})
        observer("message", "synthetic runtime event")
        if role == "worker":
            return {"summary": "finished", "verification": "", "thread_id": session["id"]}
        return {"summary": "review complete", "rubric": [], "findings": [], "thread_id": session["id"]}

    monkeypatch.setattr(runner, "_call_once", execute)
    args = {"project": str(project), "task": "Use red", "criteria": ["red"]}
    job_id = server.team_start(args)["job_id"]
    ref = {"project": str(project), "job_id": job_id}
    server.team_steer({**ref, "instructions": "Use blue instead of red"})
    runner.run_job(project, job_id)
    server.team_revise({**ref, "instructions": "Improve contrast"})
    runner.run_job(project, job_id)
    assert [role for role, _ in calls] == ["worker", "reviewer", "worker", "reviewer"]
    for _, material in calls[1:]:
        assert [(i["role"], i["round"], i["text"]) for i in material["delivered_instructions"]] == [
            ("worker", 1, "Use blue instead of red")]


@pytest.mark.parametrize("provider", ["claude", "codex"])
def test_observed_test_receipt_survives_finish_without_private_output(tmp_path, provider):
    state = jobs.create(tmp_path, {"instructions": "synthetic"}, config.DEFAULT)
    state.update(round=1, status="awaiting_lead")
    jobs.save(tmp_path, state)
    observe = runner._observer(tmp_path, state["id"], "reviewer")
    command = '"C:\\Program Files\\PowerShell\\pwsh.exe" -Command "python -m pytest tests -q -k PRIVATE_ARG"'
    output = "PRIVATE_LINE\n================ 2 passed, 1 skipped in 0.33s ================"
    if provider == "codex":
        with codex.observe_messages(observe):
            for phase in ("started", "completed"):
                item = {"id": "t1", "type": "command_execution"}
                if phase == "started":
                    item["command"] = command
                else:
                    item.update(aggregated_output=output, exit_code=0, status="completed")
                codex._visible_event({"type": "item." + phase, "item": item})
    else:
        with claude_cli.observe_messages(observe):
            reply = claude_cli._Reply(None)
            reply.receive(json.dumps({"type": "assistant", "message": {"content": [
                {"type": "tool_use", "id": "t1", "name": "PowerShell", "input": {"command": command}}]}}))
            reply.receive(json.dumps({"type": "user", "message": {"content": [
                {"type": "tool_result", "tool_use_id": "t1", "content": output, "is_error": False}]}}))
    ref = {"project": str(tmp_path), "job_id": state["id"]}
    server.team_finish(ref)
    artifacts = server.team_evidence(ref)["artifacts"]
    receipts = [item for item in artifacts if item["name"] == "round-1-reviewer-tests.json"]
    assert len(receipts) == 1
    raw = Path(receipts[0]["path"]).read_text(encoding="utf-8")
    assert "PRIVATE" not in raw
    row, = json.loads(raw)["runs"]
    assert row["runner"] == "pytest" and row["counts"] == {"passed": 2, "skipped": 1}
    assert row["status"] == "completed"


def test_unrelated_output_never_becomes_a_test_receipt(tmp_path):
    state = jobs.create(tmp_path, {"instructions": "synthetic"}, config.DEFAULT)
    observe = runner._observer(tmp_path, state["id"], "worker")
    observe("tool_result", {"type": "command_execution", "command": "echo pytest",
                            "aggregated_output": "1 passed in 0.05s", "exit_code": 0})
    assert not server.team_evidence({"project": str(tmp_path), "job_id": state["id"]})["artifacts"]


def test_receipt_matches_an_actual_failing_pytest_process(tmp_path):
    (tmp_path / "test_probe.py").write_text(
        "def test_ok():\n    assert True\n\ndef test_fail():\n    assert False\n", encoding="utf-8")
    args = [sys.executable, "-B", "-m", "pytest", "-q", "-p", "no:cacheprovider", "test_probe.py"]
    run = subprocess.run(args, cwd=tmp_path, env={**os.environ, "PYTEST_DISABLE_PLUGIN_AUTOLOAD": "1"},
                         stdout=subprocess.PIPE, stderr=subprocess.STDOUT, text=True, timeout=30)
    row = evidence.test_receipt({"type": "command_execution", "command": subprocess.list2cmdline(args),
                                 "aggregated_output": run.stdout, "exit_code": run.returncode})
    assert run.returncode == row["exit_code"] == 1
    assert row["status"] == "failed" and row["counts"] == {"passed": 1, "failed": 1}
def test_terminal_report_keeps_existing_proof_when_artifact_limit_is_reached(tmp_path, monkeypatch):
    from agent_team import config, evidence, jobs

    state = jobs.create(tmp_path, {"instructions": "fixture"}, config.DEFAULT)
    state["status"] = "failed"
    evidence.put(tmp_path, state["id"], "test-receipt.json", "{}")
    monkeypatch.setattr(evidence, "ARTIFACT_COUNT", 1)
    evidence.finalize(tmp_path, state)

    assert [item["name"] for item in state["evidence"]] == ["test-receipt.json"]
    assert "limit" in state["evidence_error"]


def test_real_browser_mcp_still_delivers_image_when_evidence_slots_are_full(tmp_path, monkeypatch):
    import base64
    import io
    from agent_team import browser, store
    from workbench import project_changes
    if not browser.find_browser():
        pytest.skip("Edge/Chrome not installed")
    state = jobs.create(tmp_path, {"instructions": "synthetic page"}, config.DEFAULT)
    job_id = state["id"]
    state["status"] = "awaiting_lead"
    (tmp_path / "index.html").write_text("<h1>Real screenshot</h1>", encoding="utf-8")
    job_dir = jobs.job_dir(tmp_path, job_id)
    store.write_json(job_dir / "baseline.json", evidence.snapshot(tmp_path))
    project_changes.save(job_dir / "preimage-1.gz", project_changes.preimage(tmp_path))
    monkeypatch.setattr(evidence, "ARTIFACT_COUNT", 4)
    original = evidence.put(tmp_path, job_id, "existing.txt", "unique proof")
    calls = [{"id": i, "method": "tools/call", "params": {"name": name, "arguments": args}}
             for i, (name, args) in enumerate([("browser_open", {"target": "index.html"}),
                                               ("browser_screenshot", {})])]
    output = io.BytesIO()
    browser.serve(tmp_path, io.BytesIO(b"".join(json.dumps(c).encode() + b"\n" for c in calls)),
                  output, job_id=job_id)
    reply = json.loads(output.getvalue().splitlines()[-1])["result"]
    assert not reply.get("isError") and base64.b64decode(reply["content"][0]["data"]).startswith(b"\xff\xd8")
    info = json.loads(reply["content"][1]["text"])
    assert info["persisted"] is False and "limit" in info["evidence_error"]
    assert "path" not in info and not Path(info["temporary_path"]).exists()
    evidence.finalize(tmp_path, state)
    assert {item["name"] for item in state["evidence"]} == {
        "existing.txt", "changes.json", "result.json", "changes.diff"}
    assert Path(original["path"]).read_text() == "unique proof"


def test_optional_artifacts_cannot_use_terminal_byte_reserve(tmp_path, monkeypatch):
    state = jobs.create(tmp_path, {"instructions": "synthetic page"}, config.DEFAULT)
    job_id = state["id"]
    monkeypatch.setattr(evidence, "ARTIFACT_TOTAL", 4096)
    monkeypatch.setattr(evidence, "TERMINAL_RESERVE", 2048)
    receipt = evidence.put(tmp_path, job_id, "existing.txt", "X" * 2048)
    with pytest.raises(ValueError, match="limit"):
        evidence.put(tmp_path, job_id, "shot.jpg", b"X")
    evidence.finalize(tmp_path, state)
    assert {"changes.json", "result.json"} <= {item["name"] for item in state["evidence"]}
    assert Path(receipt["path"]).read_bytes() == b"X" * 2048


def test_screenshot_survives_unwritable_temporary_and_durable_storage(tmp_path, monkeypatch):
    import base64
    from agent_team import browser
    data = base64.b64encode(b"synthetic captured pixels").decode("ascii")
    state = jobs.create(tmp_path, {"instructions": "fixture"}, config.DEFAULT)
    # Use the real capture and MCP dispatch code. Only the CDP response is synthetic.
    captured = object.__new__(browser.Browser)
    captured.shots = tmp_path / "missing-parent"
    captured.call = lambda *args: {"data": data}
    session = browser._Session(tmp_path, state["id"])
    session.browser = captured
    def unavailable(*args):
        raise PermissionError("unwritable evidence")
    monkeypatch.setattr(evidence, "put", unavailable)
    result = session.run("browser_screenshot", {})
    assert result["image"] == data and result["temporary_path"] is None
    assert result["persisted"] is False and "unwritable evidence" in result["evidence_error"]


@pytest.mark.parametrize(("command", "expected"), [
    ("npm run test", "npm run test"), ("npx vitest run", "vitest"), ("uv run pytest -q", "pytest"),
    ("cd 'project with space' && npx vitest", "vitest"), ("cd ./app; npm run test", "npm run test"),
    ("CI=1 uv run pytest", "pytest"), ("$env:CI='yes'; npm run test", "npm run test"),
    ("export CI=1; python -m pytest", "pytest"),
    ("cd app && pytest | cat", None), ("cd app && npm test && echo done", None),
    ("$env:CI=$(something); pytest", None), ("echo cd ./tests && pytest", None),
    ("CI=1 uv run pytest; exit 0", None),
])
def test_only_direct_test_command_controls_reported_exit_status(command, expected):
    receipt = evidence.test_receipt({"type": "command_execution", "command": command, "exit_code": 1})
    assert (receipt["runner"] if receipt else None) == expected
    if receipt:
        assert receipt["status"] == "failed" and receipt["exit_code"] == 1

