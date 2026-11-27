"""Run-local assignments. The selected plan and the actually dispatched step are distinct.

A team run also names, per role, the company (client), the exact model and the thinking effort:
lead (talks with the user, plans, arbitrates), worker (writes and revises) and reviewer.
"""
import re

DEFAULT = {"draft": "codex", "revise": "codex", "review": "claude"}
STAGES = {"draft": "起草", "revise": "修订", "review": "评审"}
CLIENTS = {"codex": "Codex", "claude": "Claude Code"}
COMPANIES = {"claude": "Anthropic", "codex": "OpenAI"}
MEMBERS = ("lead", "worker", "reviewer")
EFFORTS = ("default", "low", "medium", "high", "xhigh", "max")
MODELS = {
    "claude": ["claude-opus-5-5", "claude-sonnet-5-5", "claude-haiku-5-5", "claude-fable-5-2"],
    "codex": ["gpt-6-astra"],
}
DEFAULT_TEAM = {
    "lead": {"provider": "claude", "model": "claude-opus-5-5", "effort": "default"},
    "worker": {"provider": "codex", "model": "gpt-6-astra", "effort": "default"},
    "reviewer": {"provider": "claude", "model": "claude-sonnet-5-5", "effort": "default"},
}
_MODEL = re.compile(r"[A-Za-z0-9._:/\[\]-]{1,128}")


def validate(plan):
    if not isinstance(plan, dict) or plan.keys() != DEFAULT.keys() or any(
            not isinstance(value, str) or value not in CLIENTS for value in plan.values()):
        raise ValueError("请为起草、修订和评审各选择 Codex 或 Claude Code。")
    return dict(plan)


def validate_team(team):
    if not isinstance(team, dict) or set(team) != set(MEMBERS):
        raise ValueError("请为主持、执行和评审各选择公司和模型。")
    clean = {}
    for name in MEMBERS:
        item = team[name]
        if not isinstance(item, dict) or item.get("provider") not in CLIENTS:
            raise ValueError("请为每个角色选择 Anthropic 或 OpenAI。")
        model_name = item.get("model")
        if not isinstance(model_name, str) or not _MODEL.fullmatch(model_name.strip()) or model_name.startswith("-"):
            raise ValueError("模型名称无效。")
        effort = item.get("effort") or "default"
        if effort not in EFFORTS:
            raise ValueError("思考强度无效。")
        clean[name] = {"provider": item["provider"], "model": model_name.strip(), "effort": effort}
    return clean


def team_roles(team):
    """The stage assignment a team implies: the worker writes and revises, the reviewer reviews."""
    return {"draft": team["worker"]["provider"], "revise": team["worker"]["provider"],
            "review": team["reviewer"]["provider"]}


def member(stage):
    return {"draft": "worker", "revise": "worker", "review": "reviewer", "lead": "lead"}[stage]


def assigned(run, stage):
    current = run.get("stage_role") or {}
    if current.get("stage") == stage and current.get("round") == run["round"]:
        return current["provider"]
    return (run.get("roles") or DEFAULT)[stage]


def model(run, provider):
    return "Opus" if provider == "claude" else run["model"]


def _team_member(run, stage, provider):
    item = (run.get("team") or {}).get(member(stage))
    return item if item and item.get("provider") == provider else None


def model_for(run, stage, provider):
    """The exact model for a stage; a team names it per role, older runs used Opus or the Codex model."""
    item = _team_member(run, stage, provider)
    return item["model"] if item else model(run, provider)


def effort_for(run, stage, provider):
    """None means the client's default effort."""
    item = _team_member(run, stage, provider)
    if item:
        return None if item["effort"] == "default" else item["effort"]
    return None if provider != "codex" or run.get("effort") == "default" else run.get("effort")


def claude_access(plan):
    if "claude" in (plan["draft"], plan["revise"]):
        return "author"
    return "review" if plan["review"] == "claude" else None
