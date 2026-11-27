"""Which models each company offers.

Codex: the real catalog of the signed-in account (`codex debug models`, cached for a day).
Claude Code has no listing command, so we ship the documented list (filtered by the installed
Claude Code version) and can verify a model with one tiny call.
"""
import json
import re
import subprocess
import threading
import time

from workbench import claude_install, codex

from . import store

CACHE_SECONDS = 24 * 3600
# (model id, display name, minimum Claude Code version) from the Claude Code model configuration docs.
CLAUDE_KNOWN = [
    ("claude-fable-5-2", "Fable 5.2", (2, 1, 321)),
    ("claude-fable-5-1", "Fable 5.1", (2, 1, 257)),
    ("claude-opus-5-5", "Opus 5.5", (2, 1, 280)),
    ("claude-sonnet-5-5", "Sonnet 5.5", (2, 1, 284)),
    ("claude-haiku-5-5", "Haiku 5.5", (2, 1, 293)),
]
CLAUDE_ALIASES = [("fable", "latest Fable"), ("opus", "latest Opus"), ("sonnet", "latest Sonnet"),
                  ("haiku", "latest Haiku")]
CLAUDE_EFFORTS = ["low", "medium", "high", "xhigh", "max"]


def _claude_version(binary):
    try:
        out = subprocess.run([str(binary), "--version"], capture_output=True, text=True, timeout=20,
                             creationflags=codex.NO_WINDOW).stdout
    except (OSError, subprocess.TimeoutExpired):
        return None
    match = re.search(r"(\d+)\.(\d+)\.(\d+)", out or "")
    return tuple(int(x) for x in match.groups()) if match else None


def claude_models():
    binary = claude_install.find_cli()
    if not binary:
        return {"installed": False, "models": [], "note": "Claude Code is not installed."}
    version = _claude_version(binary)
    models = []
    for model_id, name, minimum in CLAUDE_KNOWN:
        if version is None or version >= minimum:
            models.append({"id": model_id, "name": name, "efforts": CLAUDE_EFFORTS})
    models += [{"id": alias, "name": label, "efforts": CLAUDE_EFFORTS, "alias": True} for alias, label in CLAUDE_ALIASES]
    return {"installed": True, "client_version": ".".join(map(str, version)) if version else None,
            "models": models, "source": "documented list for this Claude Code version (Claude Code cannot list "
                                        "models itself); use team_verify_model to confirm one works for your account"}


def _parse_codex_catalog(text):
    data = json.loads(text)
    models = []
    for item in data.get("models", []):
        if not isinstance(item, dict) or item.get("visibility") != "list" or not isinstance(item.get("slug"), str):
            continue
        efforts = [e.get("effort") for e in item.get("supported_reasoning_levels") or [] if isinstance(e, dict)]
        models.append({"id": item["slug"], "name": item.get("display_name") or item["slug"],
                       "description": (item.get("description") or "")[:200],
                       "efforts": [e for e in efforts if isinstance(e, str)],
                       "default_effort": item.get("default_reasoning_level")})
    return models


def codex_models(refresh=False):
    exe = codex.executable(None)
    if not exe:
        return {"installed": False, "models": [], "note": "Codex is not installed."}
    cache = store.home() / "codex-models.json"
    cached = store.read_json(cache)
    if not refresh and isinstance(cached, dict) and time.time() - cached.get("at", 0) < CACHE_SECONDS:
        return {"installed": True, "models": cached["models"], "source": "codex debug models (cached)"}
    for args, label in (([exe, "debug", "models"], "codex debug models"),
                        ([exe, "debug", "models", "--bundled"], "codex debug models --bundled (offline catalog)")):
        try:
            proc = subprocess.run(args, capture_output=True, timeout=90, creationflags=codex.NO_WINDOW,
                                  stdin=subprocess.DEVNULL)
            models = _parse_codex_catalog(proc.stdout.decode("utf-8"))
        except (OSError, subprocess.TimeoutExpired, ValueError, UnicodeError):
            continue
        if models:
            store.write_json(cache, {"at": time.time(), "models": models})
            return {"installed": True, "models": models, "source": label}
    if isinstance(cached, dict):
        return {"installed": True, "models": cached["models"], "source": "codex debug models (old cache)"}
    return {"installed": True, "models": [], "note": "Codex did not return its model catalog."}


def list_models(provider=None, refresh=False):
    result = {}
    if provider in (None, "", "codex"):
        result["codex"] = codex_models(refresh)
    if provider in (None, "", "claude"):
        result["claude"] = claude_models()
    return result


_VERIFY_SCHEMA = {"type": "object", "properties": {"ok": {"type": "boolean"}}, "required": ["ok"],
                  "additionalProperties": False}


def verify(provider, model, effort=None):
    """One tiny real call; returns the model the client actually used. Costs a little quota."""
    import tempfile
    stop = threading.Event()
    with tempfile.TemporaryDirectory(prefix="agent-team-verify-") as folder:
        if provider == "codex":
            result = codex.run_schema(folder, model, effort, 'Reply with {"ok": true}.', _VERIFY_SCHEMA, stop,
                                      time_limit=180)
        elif provider == "claude":
            from workbench import claude_cli
            result = claude_cli._execute({"project": folder, "model": model, "effort": effort, "time_limit": 180},
                                         stop, "Reply with ok=true.", {"check": "ping"}, _VERIFY_SCHEMA)
        else:
            raise ValueError("provider must be 'claude' or 'codex'.")
    return {"provider": provider, "requested": model, "actual_model": result.get("actual_model"),
            "effort": result.get("actual_effort"), "ok": True}
