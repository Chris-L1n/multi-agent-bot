"""Stage updates for the lead, live progress lines, and cleanup of what tests leave in the clients."""
import json
import sys
import time
from pathlib import Path

import pytest

from agent_team import config, jobs, runner, server, store

TOOLS = Path(__file__).resolve().parents[1] / "tools"
sys.path.insert(0, str(TOOLS))
import cleanup_test_hosts  # noqa: E402
import package_release  # noqa: E402


def _job(tmp_path, monkeypatch, status="working", task=None):
    project = tmp_path / "project"
    project.mkdir(exist_ok=True)
    job = jobs.create(str(project), task or {"instructions": "写一个页面"}, config.DEFAULT)
    job.update(status=status, round=1, rounds=[{"round": 1, "started": store.now()}])
    jobs.save(str(project), job)
    monkeypatch.setattr(jobs, "check", lambda project_, state: state)
    monkeypatch.setattr(server, "WAIT_MAX", 2)
    return str(project), job["id"]


def wait(project, job_id, **args):
    return server.team_wait({"project": project, "job_id": job_id, **args})


def test_marked_lines_become_stage_events_and_plain_text_does_not():
    assert runner.milestone_lines("先看文件\n【阶段】解析完成，下一步写测试\n- 【需要决定】用哪种格式？先按 CSV") == [
        ("milestone", "解析完成，下一步写测试"), ("decision", "用哪种格式？先按 CSV")]
    assert runner.milestone_lines("正在运行测试") == []
    assert runner.milestone_lines("【阶段】") == []


def test_observer_records_stage_events(tmp_path, monkeypatch):
    project, job_id = _job(tmp_path, monkeypatch)
    runner._observer(project, job_id, "worker")("message", "已改好 solver.js\n【阶段】求解器完成，下一步写页面")
    events, _ = store.read_jsonl(jobs.job_dir(project, job_id) / "events.jsonl")
    assert [(e["kind"], e["text"]) for e in events if e["kind"] == "milestone"] == [("milestone", "求解器完成，下一步写页面")]


def test_wait_wakes_on_a_stage_once_merges_close_ones_and_caps_per_round(tmp_path, monkeypatch):
    project, job_id = _job(tmp_path, monkeypatch)
    jobs.event(project, job_id, "worker", "run: npm test")
    jobs.event(project, job_id, "worker", "求解器完成，下一步写页面", "milestone")
    first = wait(project, job_id)
    assert [u["text"] for u in first["update"]] == ["求解器完成，下一步写页面"] and first["status"] == "working"
    # Nothing new: the same stage is never relayed twice, even when `since` is not passed back.
    assert "update" not in wait(project, job_id)
    # A second stage within the gap is held, not relayed at once.
    jobs.event(project, job_id, "worker", "页面完成", "milestone")
    held = wait(project, job_id, since=first["since"])
    assert "update" not in held
    monkeypatch.setattr(server, "MILESTONE_GAP", 0)
    released = wait(project, job_id, since=first["since"])
    assert [u["text"] for u in released["update"]] == ["页面完成"]
    monkeypatch.setattr(server, "MILESTONE_CAP", 2)
    jobs.event(project, job_id, "worker", "第三个阶段", "milestone")
    over = wait(project, job_id, since=released["since"])
    assert "update" not in over  # Over the cap: stays in the progress line and the final report.


def test_review_start_wakes_but_not_in_review_only_jobs_and_end_mode_stays_quiet(tmp_path, monkeypatch):
    for name in ("a", "b", "c"):
        (tmp_path / name).mkdir()
    project, job_id = _job(tmp_path / "a", monkeypatch, status="reviewing")
    jobs.event(project, job_id, "reviewer", "claude claude-opus-5-5 started reviewing", "status")
    assert wait(project, job_id)["update"][0]["kind"] == "phase"
    review_only, job2 = _job(tmp_path / "b", monkeypatch, status="reviewing", task={"instructions": "x", "mode": "review"})
    jobs.event(review_only, job2, "reviewer", "claude x started reviewing", "status")
    assert "update" not in wait(review_only, job2)
    quiet, job3 = _job(tmp_path / "c", monkeypatch, task={"instructions": "x", "updates": "end"})
    jobs.event(quiet, job3, "worker", "阶段", "milestone")
    assert "update" not in wait(quiet, job3)


def test_progress_line_shows_role_model_round_and_latest_activity(tmp_path, monkeypatch):
    project, job_id = _job(tmp_path, monkeypatch)
    jobs.event(project, job_id, "worker", "run: npm test")
    sent = []
    monkeypatch.setattr(server, "_notify", sent.append)
    server._CALL.token, server._CALL.cancel = "p1", None
    try:
        monkeypatch.setattr(server, "MILESTONE_GAP", 10_000)
        wait(project, job_id)
    finally:
        server._CALL.token = None
    line = sent[0]["message"]
    assert line.startswith("执行 · codex gpt-6-astra · 第 1 轮 · 已 0 分钟") and line.endswith("run: npm test")
    assert len({s["message"] for s in sent}) == 1  # unchanged lines are not repeated every second


def test_running_wait_returns_only_undelivered_instructions_in_short_form(tmp_path, monkeypatch):
    project, job_id = _job(tmp_path, monkeypatch)
    items = [{"id": "a", "role": "worker", "round": 1, "text": "x" * 5000, "status": "queued"},
             {"id": "b", "role": "worker", "round": 1, "text": "done", "status": "delivered"}]
    store.write_json(jobs.job_dir(project, job_id) / "instructions.json", items)
    running = wait(project, job_id)
    assert "instructions" not in running and running["queued_instructions"] == [
        {"id": "a", "role": "worker", "text": "x" * 200}]


# ---- cleanup of test traces ---------------------------------------------------------------------------


@pytest.fixture
def temp_world(tmp_path, monkeypatch):
    temp = tmp_path / "Temp"
    temp.mkdir()
    monkeypatch.setattr(cleanup_test_hosts, "temp_root", lambda: temp.resolve())
    codex, claude = tmp_path / "codex", tmp_path / "claude"
    monkeypatch.setenv("CODEX_HOME", str(codex))
    monkeypatch.setenv("CLAUDE_CONFIG_DIR", str(claude))
    return temp, codex, claude


def _traces(temp, codex, claude, folder):
    target = temp / folder
    (target / "project").mkdir(parents=True)
    rollout = codex / "sessions" / "2026" / "11" / "27" / f"rollout-x-{folder}.jsonl"
    rollout.parent.mkdir(parents=True, exist_ok=True)
    rollout.write_text(json.dumps({"type": "session_meta", "payload": {"id": f"t-{folder}", "cwd": str(target / "project")}}) + "\n",
                       encoding="utf-8")
    claude_file = claude / "projects" / f"bucket-{folder}" / "s.jsonl"
    claude_file.parent.mkdir(parents=True)
    claude_file.write_text(json.dumps({"cwd": str(target / "project"), "type": "user"}) + "\n", encoding="utf-8")
    return target, rollout, claude_file


def test_cleanup_removes_conversations_trust_entries_and_folder(temp_world, monkeypatch):
    temp, codex, claude = temp_world
    target, rollout, claude_file = _traces(temp, codex, claude, "at-codex-123")
    keep_target, keep_rollout, keep_claude = _traces(temp, codex, claude, "my-project")
    config_text = ("model = \"x\"\r\n\r\n[projects.'" + str(target / "project") + "']\r\ntrust_level = \"trusted\"\r\n\r\n"
                   "[projects.'C:\\real\\work']\r\ntrust_level = \"trusted\"\r\n")
    (codex / "config.toml").write_bytes(config_text.encode("utf-8"))
    deleted = []

    def fake_run(args, **kwargs):
        deleted.append(args[-1])
        rollout.unlink()
        return type("Done", (), {"returncode": 0, "stdout": "", "stderr": ""})()
    monkeypatch.setattr(cleanup_test_hosts, "_codex_cli", lambda: "codex.exe")
    monkeypatch.setattr(cleanup_test_hosts.subprocess, "run", fake_run)

    dry = cleanup_test_hosts.purge([target])
    assert dry["codex_threads"] == ["t-at-codex-123"] and dry["claude_files"] == [str(claude_file)]
    assert target.exists() and not deleted  # without apply nothing changes

    report = cleanup_test_hosts.purge([target, keep_target], apply=True)
    assert report["refused"] == [str(keep_target.resolve())] and not report["errors"]
    assert deleted == ["t-at-codex-123"] and not target.exists() and not claude_file.exists()
    text = (codex / "config.toml").read_bytes().decode("utf-8")
    assert "at-codex-123" not in text and "C:\\real\\work" in text and "\r\n" in text
    assert keep_target.exists() and keep_rollout.exists() and keep_claude.exists()


def test_cleanup_removes_read_only_files_like_git_objects(temp_world):
    import os
    import stat
    temp, *_ = temp_world
    target = temp / "at-r-git"
    obj = target / ".git" / "objects" / "ab" / "cdef"
    obj.parent.mkdir(parents=True)
    obj.write_text("x", encoding="utf-8")
    os.chmod(obj, stat.S_IREAD)
    report = cleanup_test_hosts.purge([target], apply=True)
    assert not report["errors"] and not target.exists()


def test_cleanup_all_only_takes_idle_disposable_folders(temp_world):
    temp, *_ = temp_world
    for name in ("agent-team-browser-1", "at-release-2", "other-app", "atlas"):
        (temp / name).mkdir()
    assert cleanup_test_hosts.candidates(min_age_minutes=30) == []  # just created: may be in use
    names = [p.name for p in cleanup_test_hosts.candidates(min_age_minutes=-1)]
    assert names == ["agent-team-browser-1", "at-release-2"]


# ---- release zip ---------------------------------------------------------------------------------------


def test_release_zip_leaves_out_work_records_and_finds_personal_traces(tmp_path, monkeypatch):
    root = tmp_path / "repo"
    for name in ("README.md", "src/a.py", ".workbench/transcripts/chat.jsonl", "src/__pycache__/a.cpython-312.pyc",
                 "dist/old.zip"):
        (root / name).parent.mkdir(parents=True, exist_ok=True)
        (root / name).write_text("x", encoding="utf-8")
    monkeypatch.setattr(package_release, "ROOT", root)
    assert [p.relative_to(root).as_posix() for p in package_release.release_files()] == ["README.md", "src/a.py"]
    monkeypatch.setenv("USERNAME", "alice7")
    patterns = package_release.personal_patterns()
    (root / "README.md").write_text("built by alice7 at C:/x", encoding="utf-8")
    (root / "src/a.py").write_text("digest = 'a1alice7b2'  # not a word on its own", encoding="utf-8")
    hits, _ = package_release.scan(package_release.release_files(), patterns)
    assert [h["file"] for h in hits] == ["README.md"]
