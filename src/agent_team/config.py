"""Team defaults: a global file per user, optionally overridden per project.

The lead is whatever model the user is talking to in Claude Code or Codex, so only the worker and
the reviewer are configured here.
"""
from pathlib import Path

from workbench import roles

from . import store

MEMBERS = ("worker", "reviewer")
PROVIDERS = {"claude": "Anthropic (Claude Code)", "codex": "OpenAI (Codex)"}
DEFAULT = {
    "worker": {"provider": "codex", "model": "gpt-6-astra", "effort": "default"},
    "reviewer": {"provider": "claude", "model": "claude-sonnet-5-5", "effort": "default"},
}


def global_path():
    return store.home() / "team.json"


def project_path(project):
    return Path(project) / ".workbench" / "team.json"


def validate_member(item):
    if not isinstance(item, dict) or item.get("provider") not in PROVIDERS:
        raise ValueError("provider must be 'claude' (Anthropic) or 'codex' (OpenAI).")
    model = item.get("model")
    if not isinstance(model, str) or not roles._MODEL.fullmatch(model.strip()) or model.startswith("-"):
        raise ValueError("invalid model name.")
    effort = item.get("effort") or "default"
    allowed = roles.EFFORTS + (("ultra",) if item["provider"] == "codex" else ())
    if effort not in allowed:
        raise ValueError("effort must be one of: " + ", ".join(allowed))
    return {"provider": item["provider"], "model": model.strip(), "effort": effort}


def quota_alternate(team, role, fallback=True, *, current=None):
    """Select the other provider for this job only; never mutate the configured members."""
    if role not in MEMBERS:
        raise ValueError("invalid team role")
    if fallback is False:
        return None
    provider = (current or team[role])["provider"]
    if fallback is True:
        partner = "worker" if role == "reviewer" else "reviewer"
        choices = (team[partner], team[role], *DEFAULT.values())
        other = next(member for member in choices if member["provider"] != provider)
    else:
        other = validate_member(fallback)
        if other["provider"] == provider:
            raise ValueError("quota fallback must use the other provider")
    return dict(other)


def _layers(project):
    yield "global", global_path()
    if project:
        yield "project", project_path(project)


def load(project=None):
    """The effective team and where each member's setting came from."""
    team = {m: dict(DEFAULT[m]) for m in MEMBERS}
    source = {m: "built-in default" for m in MEMBERS}
    for label, path in _layers(project):
        data = store.read_json(path, {}) or {}
        for member in MEMBERS:
            item = data.get(member) if isinstance(data, dict) else None
            if isinstance(item, dict):
                try:
                    team[member] = validate_member({**team[member], **item})
                except ValueError:
                    continue
                source[member] = label
    return team, source


def update(scope, member, changes, project=None):
    """Change provider/model/effort of one member in the global or project layer."""
    if member not in MEMBERS:
        raise ValueError("member must be 'worker' or 'reviewer'.")
    if scope not in ("global", "project"):
        raise ValueError("scope must be 'global' or 'project'.")
    if scope == "project" and not project:
        raise ValueError("a project folder is required for scope 'project'.")
    path = global_path() if scope == "global" else project_path(project)
    data = store.read_json(path, {}) or {}
    current = load(project)[0][member]
    changes = {k: v for k, v in changes.items() if k in ("provider", "model", "effort") and v not in (None, "")}
    if "provider" in changes and changes["provider"] != current["provider"] and "model" not in changes:
        raise ValueError("when changing the company, also give the model.")
    data[member] = validate_member({**current, **(data.get(member) or {}), **changes})
    store.write_json(path, data)
    return load(project)


def reset(scope, member=None, project=None):
    path = global_path() if scope == "global" else project_path(project)
    data = store.read_json(path, {}) or {}
    for name in ([member] if member else MEMBERS):
        data.pop(name, None)
    store.write_json(path, data)
    return load(project)
