"""Multi-Agent Bot plugin backend: team config, verbatim history hand-over, background jobs and the MCP tools."""
import base64
import json
import re
from pathlib import Path

import pytest

from agent_team import config, history, jobs, runner, server

PNG = base64.b64encode(b"\x89PNG\r\n\x1a\nfake-image-bytes").decode()


def write_log(path, rows):
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text("\n".join(json.dumps(r, ensure_ascii=False) for r in rows) + "\n", encoding="utf-8")
    return path


@pytest.fixture
def world(tmp_path, monkeypatch):
    project = tmp_path / "work" / "project"
    project.mkdir(parents=True)
    claude, codex = tmp_path / "claude", tmp_path / "codex"
    monkeypatch.setenv("CLAUDE_CONFIG_DIR", str(claude))
    monkeypatch.setenv("CODEX_HOME", str(codex))
    monkeypatch.setenv("AGENT_TEAM_HOME", str(tmp_path / "team-home"))
    return project, claude, codex


def claude_session(project, claude, rows):
    bucket = re.sub(r"[^a-zA-Z0-9-]", "-", str(project))
    base = dict(isSidechain=False, cwd=str(project), sessionId="c-one")
    return write_log(claude / "projects" / bucket / "c-one.jsonl", [{**base, **r} for r in rows])


# ---- config ------------------------------------------------------------------------------------------

def test_team_defaults_global_and_project_layers(world):
    project, *_ = world
    team, source = config.load(project)
    assert team == config.DEFAULT and source == {"worker": "built-in default", "reviewer": "built-in default"}
    config.update("global", "worker", {"provider": "claude", "model": "claude-opus-5-5"})
    config.update("project", "reviewer", {"model": "gpt-6.2-astra", "provider": "codex", "effort": "ultra"}, project)
    team, source = config.load(project)
    assert team["worker"]["model"] == "claude-opus-5-5" and source["worker"] == "global"
    assert team["reviewer"] == {"provider": "codex", "model": "gpt-6.2-astra", "effort": "ultra"}
    assert config.load(None)[0]["reviewer"] == config.DEFAULT["reviewer"]  # project override stays local
    with pytest.raises(ValueError, match="also give the model"):
        config.update("global", "reviewer", {"provider": "codex"})
    with pytest.raises(ValueError, match="effort"):
        config.update("global", "worker", {"effort": "ultra"})  # ultra exists only in Codex
    config.reset("project", None, project)
    assert config.load(project)[1]["reviewer"] == "built-in default"


# ---- history -----------------------------------------------------------------------------------------

def test_claude_history_keeps_text_and_images_condenses_tools_drops_thinking(world):
    project, claude, _ = world
    claude_session(project, claude, [
        {"type": "user", "turnOrigin": "task_notification", "message": {"role": "user", "content": "<task>done</task>"}},
        {"type": "user", "turnOrigin": "sdk", "timestamp": "2026-11-26T09:00:00Z", "message": {"role": "user", "content": [
            {"type": "image", "source": {"type": "base64", "media_type": "image/png", "data": PNG}},
            {"type": "text", "text": "看这张图，<system-reminder>internal</system-reminder>把阈值改成 0.5"}]}},
        {"type": "assistant", "timestamp": "2026-11-26T09:00:05Z", "message": {"role": "assistant", "content": [
            {"type": "thinking", "thinking": "", "signature": "abc"},
            {"type": "tool_use", "id": "t1", "name": "Read", "input": {"file_path": "C:/p/train.py"}}]}},
        {"type": "user", "timestamp": "2026-11-26T09:00:06Z", "message": {"role": "user", "content": [
            {"type": "tool_result", "tool_use_id": "t1", "content": "threshold = 0.3\n" * 50}]}},
        {"type": "assistant", "timestamp": "2026-11-26T09:00:09Z", "message": {"role": "assistant", "content": [
            {"type": "text", "text": "已把阈值改为 0.5。"}]}},
    ])
    desc, path = history.sessions(project)[0]
    messages = history.session_messages(project, desc, path)
    assert [m["speaker"] for m in messages] == ["user", "tool", "assistant"]
    assert messages[0]["text"] == "看这张图，把阈值改成 0.5"
    image = project / messages[0]["images"][0]
    assert image.read_bytes() == base64.b64decode(PNG)
    assert messages[1]["text"].startswith("Read: C:/p/train.py\n→ threshold = 0.3") and len(messages[1]["text"]) < 260
    assert messages[2]["text"] == "已把阈值改为 0.5。"


def test_codex_history_and_imported_claude_tool_lines(world):
    project, _, codex = world
    write_log(codex / "sessions" / "2026" / "11" / "26" / "rollout-x.jsonl", [
        {"type": "session_meta", "payload": {"cwd": str(project), "id": "t1", "source": "cli"}},
        {"type": "response_item", "timestamp": "2026-11-26T10:00:00Z", "payload": {"type": "message", "role": "user",
         "content": [{"type": "input_text", "text": "<environment_context>cwd</environment_context>"}]}},
        {"type": "response_item", "timestamp": "2026-11-26T10:00:01Z", "payload": {"type": "message", "role": "user",
         "content": [{"type": "input_text", "text": "跑一下测试"},
                     {"type": "input_image", "image_url": "data:image/png;base64," + PNG}]}},
        {"type": "response_item", "payload": {"type": "reasoning", "encrypted_content": "zzz", "summary": []}},
        {"type": "response_item", "payload": {"type": "function_call", "name": "shell",
                                              "arguments": json.dumps({"command": ["pytest", "-q"]})}},
        {"type": "response_item", "payload": {"type": "function_call_output",
                                              "output": json.dumps({"output": "1 failed", "metadata": {"exit_code": 1}})}},
        {"type": "response_item", "payload": {"type": "message", "role": "assistant", "content": [
            {"type": "output_text", "text": "[external_agent_tool_call: Read] file: a.py [/external_agent_tool_call]"}]}},
        {"type": "response_item", "payload": {"type": "message", "role": "assistant",
                                              "content": [{"type": "output_text", "text": "有 1 个测试失败。"}]}},
    ])
    desc, path = history.sessions(project)[0]
    messages = history.session_messages(project, desc, path)
    assert [m["speaker"] for m in messages] == ["user", "tool", "assistant"]
    assert messages[0]["text"] == "跑一下测试" and messages[0]["images"]
    assert messages[1]["text"] == "shell: pytest -q\n✗ 1 failed\nRead: file: a.py"
    assert messages[2]["text"] == "有 1 个测试失败。"


def test_handoff_keeps_recent_verbatim_indexes_older_and_archives(world):
    project, claude, _ = world
    rows = []
    for i in range(30):
        rows.append({"type": "user", "timestamp": f"2026-11-26T09:{i:02d}:00Z",
                     "message": {"role": "user", "content": f"请求 {i} " + "x" * 200}})
        rows.append({"type": "assistant", "timestamp": f"2026-11-26T09:{i:02d}:30Z",
                     "message": {"role": "assistant", "content": [{"type": "text", "text": f"回复 {i}"}]}})
    claude_session(project, claude, rows)
    data = history.handoff(project, budget=2000, lead={'provider': 'claude', 'id': 'c-one'})
    assert data["messages"][-1]["text"] == "回复 29" and data["earlier_count"] > 0
    assert data["earlier_index"][-1].startswith("[2026-11-26T09:") and "请求" in data["earlier_index"][-1]
    archived = (project / data["archive"]).read_text(encoding="utf-8").splitlines()
    assert len(archived) == 61  # meta line + every message verbatim
    text = history.render(data)
    assert "earlier messages are not included" in text and "回复 29" in text


# ---- jobs and tools ------------------------------------------------------------------------------------

@pytest.fixture
def team(world, monkeypatch):
    """Run jobs inline with fake worker / reviewer calls instead of the real CLIs."""
    project, *_ = world
    (project / "report.md").write_text("旧结论\n", encoding="utf-8")
    calls = []

    def fake_call(project_, job_id, member, who, system, material, schema, *, write, session, images, time_limit):
        calls.append({"who": who, "material": material, "session": session, "write": write})
        if who == "worker":
            rnd = material["round"]
            (Path(project_) / "report.md").write_text(f"新结论 第{rnd}轮\n", encoding="utf-8")
            (Path(project_) / "check.py").write_text("print('A')\n", encoding="utf-8")
            jobs.event(project_, job_id, "worker", "run: python check.py")
            return {"summary": f"第{rnd}轮完成", "verification": "python check.py -> A", "open_issues": [],
                    "rebuttals": [], "thread_id": "codex-thread-1", "actual_model": member["model"]}
        verdict = "concerns" if len([c for c in calls if c["who"] == "reviewer"]) == 1 else "pass"
        return {"verdict": verdict, "summary": "检查完毕", "actual_model": member["model"],
                "findings": [{"severity": "major", "file": "report.md", "issue": "缺少单位", "evidence": "新结论",
                              "suggestion": "加上元"}] if verdict == "concerns" else []}

    monkeypatch.setattr(runner, "_call", fake_call)
    monkeypatch.setattr(runner, "_history", lambda project_, state, budget: ("(history)", []))
    monkeypatch.setattr(jobs, "spawn", lambda project_, job_id: runner.run_job(project_, job_id) or 0)
    return project, calls


def call(name, **args):
    return server.handle({"jsonrpc": "2.0", "id": 1, "method": "tools/call", "params": {"name": name, "arguments": args}})


def payload(reply):
    content = reply["result"]["content"][0]["text"]
    assert not reply["result"].get("isError"), content
    return json.loads(content)


def test_full_job_round_trip_revise_diff_finish_and_undo(team):
    project, calls = team
    started = payload(call("team_start", project=str(project), task="写 check.py 并更新结论", criteria=["打印 A"]))
    job = started["job_id"]
    first = payload(call("team_wait", project=str(project), job_id=job, seconds=1))
    assert first["status"] == "awaiting_lead" and first["result"]["round"] == 1
    assert first["result"]["review"]["verdict"] == "concerns" and first["result"]["rounds_left"] == 2
    assert {c["path"] for c in first["result"]["changed_files"]} == {"report.md", "check.py"}
    assert any("run: python check.py" in line for line in first["progress"])
    assert calls[0]["material"]["conversation_history"] == "(history)" and calls[0]["session"] == {"resume": False}

    payload(call("team_revise", project=str(project), job_id=job, instructions="评审第 0 条成立：加上单位"))
    second = payload(call("team_wait", project=str(project), job_id=job, seconds=1, since=first["since"]))
    assert second["result"]["round"] == 2 and second["result"]["review"]["verdict"] == "pass"
    worker_again = calls[2]
    assert worker_again["session"] == {"id": "codex-thread-1", "resume": True}  # resumes its own session
    assert "conversation_history" not in worker_again["material"]  # a resumed session already has it
    assert worker_again["material"]["review_findings"][0]["issue"] == "缺少单位"

    diff = payload(call("team_diff", project=str(project), job_id=job))
    assert "-旧结论" in diff["diff"] and "+新结论 第2轮" in diff["diff"]

    undone = payload(call("team_undo", project=str(project), job_id=job))
    assert set(undone["restored"]) == {"report.md", "check.py"}
    assert (project / "report.md").read_text(encoding="utf-8") == "旧结论\n" and not (project / "check.py").exists()

    finished = payload(call("team_finish", project=str(project), job_id=job, outcome="undone", note="用户不要"))
    record = (project / finished["transcript"]).read_text(encoding="utf-8")
    assert "缺少单位" in record and "第2轮完成" in record and '"outcome": "undone"' in record
    assert (project / finished["readable"]).read_text(encoding="utf-8").startswith("# 团队任务 " + job)
    listing = payload(call("team_history", project=str(project)))
    assert any(c["key"] == "team-" + job for c in listing["conversations"])
    read = payload(call("team_history", project=str(project), key="team-" + job))
    assert read["messages"][0]["text"].startswith("任务开始：写 check.py")


def test_round_limit_busy_project_and_errors(team, monkeypatch):
    project, _ = team
    job = payload(call("team_start", project=str(project), task="t"))["job_id"]
    for _ in range(2):
        payload(call("team_revise", project=str(project), job_id=job, instructions="again"))
    reply = call("team_revise", project=str(project), job_id=job, instructions="again")
    assert reply["result"]["isError"] and "3 rounds" in reply["result"]["content"][0]["text"]
    assert call("team_start", project=str(project))["result"]["isError"]  # task required

    state = jobs.load(str(project.resolve()), job)
    state["status"] = "working"
    jobs.save(str(project.resolve()), state)
    monkeypatch.setattr(jobs, "alive", lambda pid: True)
    monkeypatch.setattr(jobs, "_runner_pid", lambda project_, state_: 123)
    busy = call("team_start", project=str(project), task="another")
    assert busy["result"]["isError"] and "still running" in busy["result"]["content"][0]["text"]


def test_worker_failure_is_reported_not_hidden(team, monkeypatch):
    project, _ = team

    def boom(*args, **kwargs):
        raise RuntimeError("Codex 运行失败：quota exceeded")
    monkeypatch.setattr(runner, "_call", boom)
    job = payload(call("team_start", project=str(project), task="t"))["job_id"]
    result = payload(call("team_wait", project=str(project), job_id=job, seconds=1))
    assert result["status"] == "failed" and "quota exceeded" in result["error"]


def test_dead_runner_is_detected(world, monkeypatch):
    project, *_ = world
    state = jobs.create(str(project), {"instructions": "t"}, config.DEFAULT)
    state["status"] = "working"
    state["pid"] = 999999
    jobs.save(str(project), state)
    monkeypatch.setattr(jobs, "alive", lambda pid: False)
    assert jobs.check(str(project), jobs.load(str(project), state["id"]))["status"] == "failed"


def test_protocol_basics():
    init = server.handle({"jsonrpc": "2.0", "id": 1, "method": "initialize", "params": {"protocolVersion": "2025-06-18"}})
    assert init["result"]["serverInfo"]["name"] == "multi-agent-bot"
    tools = server.handle({"jsonrpc": "2.0", "id": 2, "method": "tools/list"})["result"]["tools"]
    assert {t["name"] for t in tools} >= {"team_start", "team_wait", "team_revise", "team_undo", "team_history"}
    assert all(t["inputSchema"]["type"] == "object" for t in tools)
    hints = {t["name"]: t["annotations"] for t in tools}
    assert hints["team_wait"]["readOnlyHint"] and not hints["team_start"]["readOnlyHint"]
    assert hints["team_undo"]["destructiveHint"]
    assert server.handle({"jsonrpc": "2.0", "method": "notifications/initialized"}) is None
    assert server.handle({"jsonrpc": "2.0", "id": 3, "method": "nope"})["error"]["code"] == -32601


# ---- full-capability workers, reviewer revert, no nested teams ---------------------------------------


class _Launched(Exception):
    pass


def _capture_popen(monkeypatch, module):
    seen = {}

    def popen(args, **kwargs):
        seen["args"] = list(args)
        raise _Launched()
    monkeypatch.setattr(module.subprocess, "Popen", popen)
    return seen


def test_codex_worker_uses_user_config_network_and_auto_review(world, monkeypatch, tmp_path):
    from workbench import codex
    project, *_ = world
    monkeypatch.setattr(codex, "executable", lambda binary=None: "codex.exe")
    seen = _capture_popen(monkeypatch, codex)
    stop = __import__("threading").Event()
    for session in ({"resume": False}, {"id": "t-1", "resume": True}):
        with pytest.raises(_Launched):
            codex.run_schema(project, "gpt-6-astra", None, "p", {"type": "object"}, stop,
                             sandbox="workspace-write", session=session, full=True)
        args = seen["args"]
        assert "--ignore-user-config" not in args and "--sandbox" not in args
        assert 'windows.sandbox="unelevated"' not in args
        for option in ('sandbox_mode="workspace-write"', "sandbox_workspace_write.network_access=true",
                       'approval_policy="on-request"', 'approvals_reviewer="auto_review"'):
            assert option in args
    # The reviewer stays isolated and read-only.
    with pytest.raises(_Launched):
        codex.run_schema(project, "gpt-6-astra", None, "p", {"type": "object"}, stop, sandbox="read-only")
    assert "--ignore-user-config" in seen["args"] and seen["args"][seen["args"].index("--sandbox") + 1] == "read-only"


def test_claude_worker_runs_as_the_user_has_it_in_auto_mode(world, monkeypatch):
    from workbench import claude_cli, claude_install
    project, *_ = world
    monkeypatch.setattr(claude_install, "find_cli", lambda: "claude.exe")
    monkeypatch.setattr(claude_install, "cli_status", lambda binary, cwd=None: {"logged_in": True})
    seen = _capture_popen(monkeypatch, claude_cli)
    stop = __import__("threading").Event()
    request = {"project": str(project), "model": "claude-sonnet-5-5"}
    with pytest.raises(_Launched):
        claude_cli._execute(request, stop, "SYSTEM", {}, {"type": "object"}, project_bound=True, full=True,
                            exclude_plugin=runner.PLUGIN)
    args = seen["args"]
    for flag in ("--safe-mode", "--setting-sources", "--strict-mcp-config", "--tools", "--system-prompt",
                 "--disable-slash-commands"):
        assert flag not in args
    assert args[args.index("--permission-mode") + 1] == "auto"
    assert args[args.index("--append-system-prompt") + 1] == "SYSTEM"
    assert args[args.index("--disallowedTools") + 1] == "mcp__plugin_multi-agent-bot_team"
    assert json.loads(args[args.index("--settings") + 1]) == {"enabledPlugins": {"multi-agent-bot@multi-agent-bot": False}}
    with pytest.raises(_Launched):
        claude_cli._execute(request, stop, "SYSTEM", {}, {"type": "object"}, project_bound=True,
                            tools=runner.REVIEW_TOOLS, allowed=runner.REVIEW_TOOLS, permission="dontAsk")
    args = seen["args"]
    assert "--safe-mode" in args and "Bash" in args[args.index("--tools") + 1].split(",")


def test_reviewer_file_changes_are_reverted(team, monkeypatch):
    project, calls = team
    previous = runner._call

    def reviewer_scribbles(project_, job_id, member, who, *args, **kwargs):
        result = previous(project_, job_id, member, who, *args, **kwargs)
        if who == "reviewer":
            (Path(project_) / "report.md").write_text("评审乱改\n", encoding="utf-8")
            (Path(project_) / "scratch.txt").write_text("tmp\n", encoding="utf-8")
        return result
    monkeypatch.setattr(runner, "_call", reviewer_scribbles)
    job = payload(call("team_start", project=str(project), task="更新结论"))["job_id"]
    done = payload(call("team_wait", project=str(project), job_id=job, seconds=1))
    assert (project / "report.md").read_text(encoding="utf-8") == "新结论 第1轮\n"
    assert not (project / "scratch.txt").exists()
    reverted = done["result"]["review"]["reviewer_changes_reverted"]
    assert sorted(reverted["restored"]) == ["report.md", "scratch.txt"]


def test_team_tools_are_hidden_inside_a_job(world, tmp_path):
    import os, subprocess, sys
    root = Path(__file__).resolve().parents[1] / "src"
    probe = ("import json; from agent_team import server; "
             "r = server.handle({'jsonrpc':'2.0','id':1,'method':'tools/list'}); "
             "c = server.handle({'jsonrpc':'2.0','id':2,'method':'tools/call','params':{'name':'team_status','arguments':{}}}); "
             "print(json.dumps([len(r['result']['tools']), bool(c['result'].get('isError'))]))")
    env = dict(os.environ, PYTHONPATH=str(root))

    def run():
        out = subprocess.run([sys.executable, "-c", probe], capture_output=True, text=True, env=env, cwd=world[0])
        return json.loads(out.stdout.strip().splitlines()[-1])
    assert run()[0] > 0
    jobs.register_runner()  # This test process now looks like a job runner to the child below it.
    try:
        assert run() == [0, True]
    finally:
        jobs.unregister_runner()
    assert run()[0] > 0


# ---- waiting: long blocking calls, tiny still-running replies, cancellation, progress -----------------


def _active_job(project, monkeypatch):
    job = jobs.create(str(project), {"instructions": "x"}, config.DEFAULT)
    job["status"] = "working"
    jobs.save(str(project), job)
    monkeypatch.setattr(jobs, "check", lambda project_, state: state)
    return job["id"]


def test_wait_blocks_until_the_round_ends_and_stays_small_while_running(world, monkeypatch):
    import threading
    project, *_ = world
    job = _active_job(project, monkeypatch)
    monkeypatch.setattr(server, "WAIT_MAX", 2)
    for n in range(10):
        jobs.event(str(project), job, "worker", f"step {n}")
    still = payload(call("team_wait", project=str(project), job_id=job))
    assert still["status"] == "working" and still["waited_seconds"] >= 2
    assert len(still["latest"]) == 3 and "progress" not in still and "result" not in still
    monkeypatch.setattr(server, "WAIT_MAX", 30)

    def finish():
        state = jobs.load(str(project), job)
        state["status"] = "failed"
        state["error"] = "boom"
        jobs.save(str(project), state)
    threading.Timer(1.5, finish).start()
    started = __import__("time").monotonic()
    done = payload(call("team_wait", project=str(project), job_id=job, since=still["since"]))
    assert done["status"] == "failed" and done["error"] == "boom"
    assert __import__("time").monotonic() - started < 10


def test_serve_runs_calls_in_parallel_honours_cancel_and_sends_progress(world, monkeypatch):
    import io, os, threading, time
    project, *_ = world
    job = _active_job(project, monkeypatch)
    monkeypatch.setattr(server, "WAIT_MAX", 60)
    monkeypatch.setattr(server, "PING_EVERY", 1)
    read_fd, write_fd = os.pipe()
    stdin, feed = os.fdopen(read_fd, "rb"), os.fdopen(write_fd, "wb")
    out = io.BytesIO()
    thread = threading.Thread(target=server.serve, args=(stdin, out), daemon=True)
    thread.start()

    def send(message):
        feed.write(json.dumps(message).encode() + b"\n")
        feed.flush()
    send({"jsonrpc": "2.0", "id": 7, "method": "tools/call", "params": {
        "name": "team_wait", "arguments": {"project": str(project), "job_id": job}, "_meta": {"progressToken": "p1"}}})
    time.sleep(2.5)
    send({"jsonrpc": "2.0", "id": 8, "method": "tools/call",
          "params": {"name": "team_status", "arguments": {"project": str(project)}}})
    time.sleep(1)
    replies = [json.loads(l) for l in out.getvalue().splitlines()]
    assert any(r.get("id") == 8 for r in replies), "team_status must not wait behind team_wait"
    assert not any(r.get("id") == 7 for r in replies)
    assert any(r.get("method") == "notifications/progress" and r["params"]["progressToken"] == "p1" for r in replies)
    send({"jsonrpc": "2.0", "method": "notifications/cancelled", "params": {"requestId": 7}})
    feed.close()
    thread.join(10)
    assert not thread.is_alive()
    waited = [json.loads(l) for l in out.getvalue().splitlines() if json.loads(l).get("id") == 7]
    assert waited and json.loads(waited[0]["result"]["content"][0]["text"])["status"] == "working"


# ---- merged job record ------------------------------------------------------------------------------


def test_finished_job_merges_lead_worker_and_reviewer_sessions_in_time_order(world, monkeypatch):
    from agent_team import timeline
    project, claude, codex = world
    monkeypatch.setenv("AGENT_REVIEW_OWNED_SESSIONS", str(project.parent / "owned.json"))
    T = lambda s: f"2026-11-26T10:{s}Z"
    claude_session(project, claude, [
        {"type": "user", "turnOrigin": "human", "timestamp": T("00:00"),
         "message": {"role": "user", "content": [{"type": "text", "text": "把结论更新一下"},
                                                 {"type": "image", "source": {"type": "base64", "media_type": "image/png", "data": PNG}}]}},
        {"type": "assistant", "timestamp": T("01:00"), "message": {"role": "assistant", "content": [{"type": "text", "text": "计划：改 report.md"}]}},
        {"type": "user", "turnOrigin": "human", "timestamp": T("02:00"), "message": {"role": "user", "content": "可以"}},
        {"type": "assistant", "timestamp": T("09:00"), "message": {"role": "assistant", "content": [{"type": "text", "text": "裁决：意见成立"}]}},
    ])
    lead_desc, lead_path = history.sessions(project)[0]
    rollout = codex / "sessions" / "2026" / "11" / "26" / "rollout-2026-11-26T10-03-00-thread-w1.jsonl"
    write_log(rollout, [
        {"timestamp": T("03:00"), "type": "session_meta", "payload": {"id": "thread-w1", "cwd": str(project)}},
        {"timestamp": T("03:01"), "type": "response_item", "payload": {"type": "message", "role": "user",
            "content": [{"type": "input_text", "text": "You are the WORKER ... Input (JSON): {huge material}"}]}},
        {"timestamp": T("03:30"), "type": "response_item", "payload": {"type": "function_call", "name": "shell",
            "arguments": json.dumps({"command": ["python", "check.py"]})}},
        {"timestamp": T("03:31"), "type": "response_item", "payload": {"type": "function_call_output",
            "output": json.dumps({"output": "A\n", "metadata": {"exit_code": 0}})}},
        {"timestamp": T("04:00"), "type": "response_item", "payload": {"type": "message", "role": "assistant",
            "content": [{"type": "output_text", "text": json.dumps({"summary": "改好了", "verification": "跑了",
                                                                    "open_issues": [], "rebuttals": []})}]}},
    ])
    reviewer_id = "11111111-2222-3333-4444-555555555555"
    bucket = re.sub(r"[^a-zA-Z0-9-]", "-", str(project))
    base = dict(isSidechain=False, cwd=str(project), sessionId=reviewer_id)
    write_log(claude / "projects" / bucket / f"{reviewer_id}.jsonl", [{**base, **r} for r in [
        {"type": "user", "turnOrigin": "sdk", "timestamp": T("05:00"), "message": {"role": "user", "content": "{material}"}},
        {"type": "assistant", "timestamp": T("06:00"), "message": {"role": "assistant", "content": [
            {"type": "text", "text": "我先跑一下脚本"},
            {"type": "tool_use", "id": "t1", "name": "Bash", "input": {"command": "python check.py"}}]}},
        {"type": "user", "turnOrigin": "sdk", "timestamp": T("06:10"), "message": {"role": "user", "content": [
            {"type": "tool_result", "tool_use_id": "t1", "content": "A"}]}},
        {"type": "assistant", "timestamp": T("07:00"), "message": {"role": "assistant", "content": [
            {"type": "tool_use", "id": "t2", "name": "StructuredOutput", "input": {"verdict": "concerns"}}]}},
    ]])
    state = jobs.create(str(project), {"instructions": "更新结论", "criteria": ["带单位"]}, config.DEFAULT)
    state.update(created=T("02:30"), lead={"id": lead_desc["id"], "provider": "claude",
                 "path": str(lead_path), "from": T("00:00")},
                 sessions={"worker": {"provider": "codex", "id": "thread-w1"},
                           "reviewer": {"provider": "claude", "id": reviewer_id}},
                 rounds=[{"round": 1, "instructions": "", "started": T("03:00"), "changes": [{"path": "report.md", "change": "modified"}],
                          "worker": {"summary": "改好了", "verification": "跑了", "provider": "codex", "model": "gpt-6-astra"},
                          "review": {"verdict": "concerns", "summary": "缺单位", "provider": "claude", "model": "claude-sonnet-5-5",
                                     "findings": [{"severity": "major", "file": "report.md", "issue": "缺少单位",
                                                   "evidence": "40", "suggestion": "加元"}]}}],
                 finished={"outcome": "accepted", "note": "", "time": T("10:00")})
    jobs.event(str(project), state["id"], "worker", "finished round 1: 1 file(s) changed", "status")
    events = jobs.job_dir(str(project), state["id"]) / "events.jsonl"
    rows = [json.loads(l) for l in events.read_text(encoding="utf-8").splitlines()]
    rows[-1]["time"] = T("04:00")
    events.write_text("\n".join(json.dumps(r, ensure_ascii=False) for r in rows) + "\n", encoding="utf-8")
    jobs.save(str(project), state)

    record, readable = timeline.write(str(project), jobs.load(str(project), state["id"]))
    lines = (project / record).read_text(encoding="utf-8").splitlines()
    meta, merged = json.loads(lines[0])["meta"], [json.loads(l) for l in lines[1:]]
    assert meta["sessions"]["worker"]["id"] == "thread-w1"
    order = [(m["speaker"], m.get("kind")) for m in merged]
    assert order[:4] == [("user", "message"), ("lead", "message"), ("user", "message"), ("team", "event")]
    texts = "\n".join(m["text"] for m in merged)
    assert "huge material" not in texts and "{material}" not in texts      # team inputs are not repeated
    assert texts.count("改好了") == 1 and "StructuredOutput" not in texts   # reports appear once
    worker_tools = next(m for m in merged if m["speaker"] == "worker" and m.get("kind") == "tools")
    assert "python check.py" in worker_tools["text"] and worker_tools["round"] == 1
    assert any(m["speaker"] == "reviewer" and m["text"] == "我先跑一下脚本" for m in merged)
    assert merged[0].get("images") and merged[-1]["text"].startswith("任务结束")
    times = [m["time"] for m in merged]
    assert times == sorted(times)
    md = (project / readable).read_text(encoding="utf-8")
    assert "## [" in md and "评审·第1轮" in md and "执行·第1轮" in md and "](images/" in md


def test_workbench_folder_keeps_records_out_of_git(world):
    project, *_ = world
    folder = project / ".workbench"
    folder.mkdir()
    (folder / ".gitignore").write_text(".lock\n*.tmp\n", encoding="utf-8")  # written earlier by project memory
    jobs.create(str(project), {"instructions": "x"}, config.DEFAULT)
    jobs.create(str(project), {"instructions": "y"}, config.DEFAULT)
    lines = (folder / ".gitignore").read_text(encoding="utf-8").splitlines()
    assert sorted(lines) == sorted([".lock", "*.tmp", "jobs/", "transcripts/"])


# ---- rubric and compact tool output -----------------------------------------------------------------


def test_user_rubric_reaches_worker_and_reviewer_and_review_keeps_rubric(team, monkeypatch):
    project, calls = team
    (project / "rubric.txt").write_text("1. 结论带单位\n2. 不改原有段落\n", encoding="utf-8")
    previous = runner._call

    def with_rubric(project_, job_id, member, who, *args, **kwargs):
        result = previous(project_, job_id, member, who, *args, **kwargs)
        if who == "reviewer":
            result["rubric"] = [{"criterion": "结论带单位", "source": "user", "check": "读 report.md",
                                 "result": "not_met", "evidence": "report.md:1 新结论"}]
            result["out_of_scope"] = ["文风"]
        return result
    monkeypatch.setattr(runner, "_call", with_rubric)
    job = payload(call("team_start", project=str(project), task="更新结论", rubric="rubric.txt"))["job_id"]
    done = payload(call("team_wait", project=str(project), job_id=job, seconds=1))
    worker, reviewer = calls[0]["material"], calls[1]["material"]
    assert worker["user_rubric"].startswith("1. 结论带单位") and reviewer["user_rubric"] == worker["user_rubric"]
    review = done["result"]["review"]
    assert review["rubric"][0]["result"] == "not_met" and review["out_of_scope"] == ["文风"]
    assert len(done["progress"]) <= 5
    payload(call("team_revise", project=str(project), job_id=job, instructions="加单位"))
    payload(call("team_wait", project=str(project), job_id=job, seconds=1))
    assert calls[3]["material"]["previous_rubric"][0]["criterion"] == "结论带单位"
    finished = payload(call("team_finish", project=str(project), job_id=job))
    assert "评分表" in (project / finished["readable"]).read_text(encoding="utf-8")


def test_rubric_text_is_used_as_is_and_outside_files_are_not_read(world, tmp_path):
    project, *_ = world
    outside = tmp_path / "secret.txt"
    outside.write_text("secret", encoding="utf-8")
    assert server._rubric(str(project), "必须离线可用") == "必须离线可用"
    assert server._rubric(str(project), str(outside)) == str(outside)
    assert server._rubric(str(project), "") == ""


def test_tool_results_are_compact_and_models_one_line_each(monkeypatch):
    monkeypatch.setattr(server.models, "list_models", lambda provider=None, refresh=False: {
        "codex": {"installed": True, "models": [{"id": "gpt-6-astra", "name": "GPT-6-Astra", "description": "Strong.",
                                                  "efforts": ["low", "high"], "default_effort": "low"}]}})
    reply = call("team_models")
    text = reply["result"]["content"][0]["text"]
    assert "\n" not in text and ": " not in text
    assert json.loads(text)["codex"]["models"] == ["gpt-6-astra | efforts low/high (default low) | Strong."]


# ---- the reviewer's real browser --------------------------------------------------------------------

from agent_team import browser as real_browser

needs_browser = pytest.mark.skipif(not real_browser.find_browser(), reason="no Edge or Chrome installed")
PAGE = """<!doctype html><meta charset="utf-8"><title>测试页</title>
<input id="n" oninput="this.className = this.value === '7' ? 'bad' : ''">
<button onclick="document.getElementById('out').textContent = '已求解'">求解</button>
<p id="out">未开始</p><script>console.error('page warns')</script>"""


@needs_browser
def test_browser_opens_project_page_clicks_types_and_reports_console(tmp_path):
    (tmp_path / "index.html").write_text(PAGE, encoding="utf-8")
    b = real_browser.Browser(tmp_path)
    try:
        opened = b.open("index.html")
        assert opened["title"] == "测试页" and "未开始" in opened["text"]
        assert any("page warns" in line for line in opened["console"])
        assert b.click(text="求解")["clicked"]["tag"] == "button"
        assert b.text("#out")["text"] == "已求解"
        assert b.type("#n", "7")["value"] == "7" and b.js("document.getElementById('n').className") == "bad"
        b.press("Backspace")
        assert b.js("document.getElementById('n').value") == "" and b.js("document.getElementById('n').className") == ""
        data, path = b.screenshot()
        assert len(data) > 1000 and Path(path).is_file() and not Path(path).is_relative_to(tmp_path)
        with pytest.raises(ValueError):
            b.open(str(tmp_path.parent / "elsewhere.html"))
    finally:
        b.close()
    assert not Path(b.profile).exists()


@needs_browser
def test_browser_mcp_server_speaks_mcp_and_returns_screenshots(tmp_path):
    import io
    (tmp_path / "index.html").write_text(PAGE, encoding="utf-8")
    calls = [{"jsonrpc": "2.0", "id": 1, "method": "initialize", "params": {}},
             {"jsonrpc": "2.0", "id": 2, "method": "tools/list"},
             {"jsonrpc": "2.0", "id": 3, "method": "tools/call", "params": {"name": "browser_open", "arguments": {"target": "index.html"}}},
             {"jsonrpc": "2.0", "id": 4, "method": "tools/call", "params": {"name": "browser_screenshot", "arguments": {}}},
             {"jsonrpc": "2.0", "id": 5, "method": "tools/call", "params": {"name": "browser_click", "arguments": {"text": "没有这个按钮"}}}]
    out = io.BytesIO()
    real_browser.serve(str(tmp_path), io.BytesIO(b"".join(json.dumps(c).encode() + b"\n" for c in calls)), out)
    replies = {r["id"]: r for r in map(json.loads, out.getvalue().splitlines())}
    assert {t["name"] for t in replies[2]["result"]["tools"]} >= {"browser_open", "browser_click", "browser_screenshot"}
    assert json.loads(replies[3]["result"]["content"][0]["text"])["title"] == "测试页"
    assert replies[4]["result"]["content"][0]["type"] == "image"
    assert replies[5]["result"]["isError"]


def test_reviewers_get_the_browser_and_claude_drops_safe_mode_for_it(world, monkeypatch):
    from workbench import claude_cli, claude_install, codex
    project, *_ = world
    monkeypatch.setattr(real_browser, "find_browser", lambda: "msedge.exe")
    extra = runner.browser_mcp(str(project))
    assert extra["agent_browser"]["args"][-3:] == ["browser-mcp", "--root", str(project)]
    monkeypatch.setattr(claude_install, "find_cli", lambda: "claude.exe")
    monkeypatch.setattr(claude_install, "cli_status", lambda binary, cwd=None: {"logged_in": True})
    seen = _capture_popen(monkeypatch, claude_cli)
    stop = __import__("threading").Event()
    with pytest.raises(_Launched):
        claude_cli._execute({"project": str(project), "model": "claude-sonnet-5-5"}, stop, "S", {}, {"type": "object"},
                            project_bound=True, tools=runner.REVIEW_TOOLS, allowed=runner.REVIEW_TOOLS,
                            permission="dontAsk", mcp=extra)
    args = seen["args"]
    assert "--safe-mode" not in args and args[args.index("--setting-sources") + 1] == ""
    assert "mcp__agent_browser" in args[args.index("--allowedTools") + 1].split(",")
    assert json.loads(args[args.index("--mcp-config") + 1])["mcpServers"] == extra
    monkeypatch.setattr(codex, "executable", lambda binary=None: "codex.exe")
    seen = _capture_popen(monkeypatch, codex)
    with pytest.raises(_Launched):
        codex.run_schema(project, "gpt-6-astra", None, "p", {"type": "object"}, stop, sandbox="read-only", mcp=extra)
    joined = " ".join(seen["args"])
    assert "mcp_servers.agent_browser.command=" in joined and 'default_tools_approval_mode="approve"' in joined
    assert "--ignore-user-config" in seen["args"]
