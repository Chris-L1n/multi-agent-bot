"""The reviewer can inspect a worker's verification without claiming to have run it."""
import hashlib
from pathlib import Path

from agent_team import config, jobs, runner


def test_role_schemas_express_reusable_runs_and_independent_review():
    # Both host CLIs receive strict schemas. Older reports still have the plain-text summary.
    worker_fields = runner.WORK_SCHEMA["properties"]
    assert worker_fields["verification"]["type"] == "string"
    run = worker_fields["verification_runs"]["items"]
    assert set(run["required"]) == {"inputs", "scope", "environment", "check", "result", "evidence"}
    criterion = runner.REVIEW_SCHEMA["properties"]["rubric"]["items"]
    assert set(criterion["properties"]["verification_source"]["enum"]) == {
        "independent", "artifact", "both", "none",
    }
    assert "verification_source" in criterion["required"]


def test_worker_evidence_reaches_review_and_review_source_survives(tmp_path, monkeypatch):
    project = tmp_path / "project"
    project.mkdir()
    report = project / "notes.md"
    report.write_bytes(b"# Field notes\n")
    run = {
        "inputs": "notes.md SHA-256 " + hashlib.sha256(report.read_bytes()).hexdigest(),
        "scope": "Markdown title",
        "environment": "UTF-8",
        "check": "Read the first line",
        "result": "Heading matches",
        "evidence": "heading-check.txt",
    }
    criterion = {
        "criterion": "The report starts with the requested heading",
        "source": "user",
        "check": "Checked the cited artifact",
        "verification_source": "artifact",
        "result": "met",
        "evidence": "heading-check.txt",
    }
    received = {}

    def complete_role(project, job_id, member, who, system, material, schema, **kwargs):
        if who == "worker":
            (Path(project) / "heading-check.txt").write_text(report.read_text(encoding="utf-8"),
                                                            encoding="utf-8")
            return {"summary": "Prepared notes", "verification": "Heading checked",
                    "verification_runs": [run], "open_issues": [], "rebuttals": []}
        received.update(material["worker_report"])
        assert (Path(project) / criterion["evidence"]).read_text(encoding="utf-8") == "# Field notes\n"
        return {"summary": "Checked heading", "verdict": "pass", "findings": [],
                "rubric": [criterion], "out_of_scope": []}

    monkeypatch.setattr(runner, "_call", complete_role)
    job = jobs.create(str(project), {"instructions": "Check the report heading"}, config.DEFAULT)
    runner.run_worker(str(project), job, {"action": "work"})
    runner.run_review(str(project), job)
    assert received["verification_runs"] == [run]
    completed = jobs.load(str(project), job["id"])["rounds"][0]
    assert completed["review"]["rubric"] == [criterion]
