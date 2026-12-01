"""Subscription exhaustion is distinct from an ordinary 429 or untrusted model text."""
from contextlib import nullcontext
import json
import subprocess
import sys
import threading

import pytest

from agent_team import config
from workbench import claude_cli, codex


def claude_event(event):
    claude_cli._Reply(None).receive(json.dumps(event))


def test_claude_quota_detection_does_not_require_account_identifier():
    from workbench.limits import QuotaExhausted

    with pytest.raises(QuotaExhausted) as error:
        claude_event({"type": "rate_limit_event", "rate_limit_info": {
            "rateLimitType": "five_hour", "status": "rejected", "resetsAt": 2000000000}})
    assert error.value.provider == "claude"
    assert error.value.window == "five_hour"
    assert error.value.resets_at == "2033-05-18T03:33:20+00:00"


CLAUDE_TEXT = "You've hit your 5-hour limit · resets 8:50pm (Europe/London)"


def test_claude_cli_synthetic_quota_error_uses_explicit_error_discriminator():
    from workbench.limits import QuotaExhausted

    synthetic = {"type": "assistant", "error": "rate_limit", "message": {"model": "<synthetic>",
                 "content": [{"type": "text", "text": CLAUDE_TEXT}]}}
    with pytest.raises(QuotaExhausted):
        claude_event(synthetic)
    # The synthetic marker plus the canonical reset notice also identifies older CLI envelopes.
    with pytest.raises(QuotaExhausted):
        claude_event({k: v for k, v in synthetic.items() if k != "error"})
    claude_event({**synthetic, "error": "authentication_failed"})
    claude_event({**synthetic, "parent_tool_use_id": "child"})
    claude_event({**synthetic, "message": {**synthetic["message"], "model": "claude-opus-5-5"}})
    claude_event({**synthetic, "message": {"model": "<synthetic>", "content": [
        {"type": "text", "text": "Rate limit exceeded, try again later"}]}})


def test_claude_terminal_error_can_confirm_a_text_only_cli_limit():
    from workbench.limits import QuotaExhausted

    reply = claude_cli._Reply(None)
    terminal = {"type": "result", "is_error": True, "api_error_status": 429, "result": CLAUDE_TEXT}
    with pytest.raises(QuotaExhausted) as raised:
        reply.receive(json.dumps(terminal))
    assert raised.value.window == "five_hour"
    for nonquota in ({**terminal, "is_error": False}, {**terminal, "api_error_status": 401},
                     {**terminal, "result": "Please retry later."}):
        reply.receive(json.dumps(nonquota))


@pytest.mark.parametrize("info", [
    {"rateLimitType": "five_hour", "status": "allowed_warning", "utilization": 1},
    {"rateLimitType": "unknown", "status": "rejected"},
    {"rateLimitType": "seven_day", "status": "rejected", "isUsingOverage": True},
])
def test_claude_does_not_abandon_usable_or_unknown_quota(info):
    claude_event({"type": "rate_limit_event", "rate_limit_info": info})
    claude_event({"type": "assistant", "message": {"content": [{"type": "text", "text": CLAUDE_TEXT}]}})
    reply = claude_cli._Reply(None)
    reply.receive(json.dumps({"type": "result", "subtype": "error_during_execution", "api_error_status": 429}))
    with pytest.raises(RuntimeError, match="HTTP 429"):
        reply.finish(1)


@pytest.mark.parametrize("event", [
    {"type": "turn.failed", "error": {"message": "rejected", "codexErrorInfo": "usageLimitExceeded"}},
    {"type": "error", "message": "You've hit your usage limit. Try again at 8:50 PM."},
    {"type": "turn.failed", "error": {"code": "usage_limit_reached", "message": "hard limit"}},
])
def test_codex_recognizes_terminal_protocol_quota_and_reports_it_live(event):
    from workbench.limits import QuotaExhausted

    with pytest.raises(QuotaExhausted) as error:
        codex._visible_event(event)
    assert error.value.provider == "codex"
    with pytest.raises(QuotaExhausted):
        codex._parse_output(json.dumps(event), 1, publish=False)


@pytest.mark.parametrize("event", [
    {"type": "item.completed", "item": {"type": "agent_message", "text": "You've hit your usage limit."}},
    {"type": "item.completed", "item": {"type": "command_execution", "aggregated_output": "usage_limit_reached"}},
    {"type": "error", "message": "429 Too Many Requests"},
    {"type": "error", "message": "Output from a tool: You've hit your usage limit."},
    {"type": "turn.failed", "error": {"code": "rate_limit_exceeded", "message": "try again later"}},
])
def test_codex_does_not_switch_for_tool_or_model_output_and_transient_limits(event):
    codex._visible_event(event)


def test_fallback_prefers_effective_team_and_can_be_disabled_or_explicit():
    other = {"provider": "claude", "model": "claude-opus-5-5", "effort": "high"}
    team = {**config.DEFAULT, "reviewer": other}
    assert config.quota_alternate(team, "worker") == other
    assert config.quota_alternate(team, "reviewer") == config.DEFAULT["worker"]
    assert config.quota_alternate(team, "worker", False) is None
    assert config.quota_alternate(team, "worker", config.DEFAULT["reviewer"]) == config.DEFAULT["reviewer"]
    with pytest.raises(ValueError):
        config.quota_alternate(team, "worker", config.DEFAULT["worker"])
    same_provider = {"worker": other, "reviewer": other}
    assert config.quota_alternate(same_provider, "reviewer") == config.DEFAULT["worker"]


def test_fallback_in_a_later_round_can_return_to_the_original_configured_model():
    worker = {"provider": "codex", "model": "my-codex", "effort": "high"}
    reviewer = {"provider": "claude", "model": "my-claude", "effort": "medium"}
    team = {"worker": worker, "reviewer": reviewer}
    assert config.quota_alternate(team, "reviewer", current=worker) == reviewer
    assert config.quota_alternate(team, "worker", current=reviewer) == worker


@pytest.mark.parametrize("provider", ["claude", "codex"])
def test_quota_stops_the_synthetic_cli_before_its_delayed_retry(tmp_path, monkeypatch, provider):
    from workbench import claude_install, codex_telemetry
    from workbench.limits import QuotaExhausted

    marker = tmp_path / "retried"
    event = ({"type": "error", "message": "You’ve hit your usage limit."} if provider == "codex" else
             {"type": "rate_limit_event", "rate_limit_info": {"rateLimitType": "five_hour", "status": "rejected"}})
    script = ("import pathlib,sys,time\n"
              "sys.stdin.buffer.read()\n"
              f"print({json.dumps(event)!r}, flush=True)\n"
              "time.sleep(3)\n"
              f"pathlib.Path({str(marker)!r}).touch()\n")
    popen = subprocess.Popen

    def launch(args, **kwargs):
        if args[0] == "synthetic_cli":
            return popen([sys.executable, "-I", "-B", "-c", script], **kwargs)
        return popen(args, **kwargs)

    monkeypatch.setattr(subprocess, "Popen", launch)
    stop = threading.Event()
    with pytest.raises(QuotaExhausted):
        if provider == "claude":
            monkeypatch.setattr(claude_install, "cli_status", lambda *a, **k: {"logged_in": True})
            claude_cli._execute({"claude_path": "synthetic_cli", "project": str(tmp_path)},
                                stop, "test", {}, {}, project_bound=True)
        else:
            monkeypatch.setattr(codex, "executable", lambda _: "synthetic_cli")
            monkeypatch.setattr(codex_telemetry, "capture_runtime",
                                lambda: nullcontext(codex_telemetry.RuntimeCapture()))
            codex.run_schema(tmp_path, "test", None, "test", {}, stop)
    assert not marker.exists()
