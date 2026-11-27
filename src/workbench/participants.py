"""Read-only participant observations. Expose only allowlisted measurements to the UI."""
from datetime import datetime, timezone
from dataclasses import dataclass
from collections.abc import Callable
from functools import lru_cache
import json
import os
from pathlib import Path
import queue
import re
import stat
import subprocess
import threading
import time

from . import codex, roles
from .history import SUBMIT, SUBMIT_AUTHOR, recorded_assignment

CACHE_SECONDS = 60
CONTACT_SECONDS = 90
QUOTA_SAMPLE_SECONDS = 300
MODEL_ID = re.compile(r"[A-Za-z0-9][A-Za-z0-9./:_-]{0,127}")
EFFORT = {"none", "minimal", "low", "medium", "high", "xhigh", "x-high", "max", "ultra", "auto"}
DESKTOP_PACKAGE = "claude_pzs8sxrjxfjjc"
DEFAULT_REVIEWER_MODEL = "Opus"


def now():
    return datetime.now(timezone.utc)


def metric(value, source, scope, at=None, state="observed"):
    return {"value": value, "source": source, "scope": scope, "observed_at": at,
            "state": state if value is not None else "unavailable"}


def missing(source, scope):
    return metric(None, source, scope)


def identifier(value):
    if isinstance(value, str) and MODEL_ID.fullmatch(value) and not value.lower().startswith(("sk-", "bearer")):
        return value
    return None


def count(value):
    return type(value) is int and value >= 0


def _usage_total(usage, *, claude=False):
    if not isinstance(usage, dict):
        return None
    if not claude and count(usage.get("total_tokens")):
        return usage["total_tokens"]
    if not all(count(usage.get(k)) for k in ("input_tokens", "output_tokens")):
        return None
    total = usage["input_tokens"] + usage["output_tokens"]
    if claude:
        for key in ("cache_creation_input_tokens", "cache_read_input_tokens"):
            if not count(usage.get(key, 0)):
                return None
            total += usage.get(key, 0)
    return total


def _base(role, provider, client):
    return {"role": role, "provider": provider, "client": client,
            "model": missing("等待客户端型号回执", "任务调用"),
            "effort": missing("等待客户端强度回执", "任务调用"),
            "tokens": missing("客户端未返回用量", "本任务"),
            "quota": missing("客户端未提供额度窗口", "账号"),
            "connection": missing("尚未检查", "本机客户端"),
            "requested_model": missing("无已记录的型号选择", "任务配置"),
            "requested_effort": missing("无已记录的强度选择", "任务配置")}


def author_snapshot(run):
    snap = _base("author", "codex", "Codex CLI")
    run = run or {}
    receipts = [r for r in run.get("receipts", []) if recorded_assignment(r)[0] == "codex"]
    attempts = [a for a in run.get("attempts") or [] if recorded_assignment(a)[0] == "codex"]
    latest = attempts[-1] if attempts else {}
    selected = "codex" in (run.get("roles") or roles.DEFAULT).values()
    for field in ("model", "effort"):
        configured = latest.get(field) or (run.get(field) if selected else None)
        snap["requested_" + field] = metric(identifier(configured), "工作台调用参数", "Codex 任务请求",
                                            latest.get("started") or run.get("created"), "configured")
    if receipts:
        last = receipts[-1]
        for field in ("model", "effort"):
            value = identifier(last.get("actual_" + field))
            source = last.get("actual_" + field + "_source") or "Codex 调用回执"
            stage = "项目讨论" if last.get("stage") == "discuss" else roles.STAGES[recorded_assignment(last)[1]]
            snap[field] = metric(value, source, f"最近已完成的 Codex {stage}", last.get("observed_at"))
        totals = [_usage_total(receipt.get("usage")) for receipt in receipts]
        known = [value for value in totals if value is not None]
        scope = "本任务 Codex 调用" if len(known) == len(totals) else "部分 Codex 调用"
        snap["tokens"] = metric(sum(known) if known else None, "Codex 完成回执", scope, last.get("observed_at"))
    return snap


def reviewer_snapshot(run, rows):
    snap = _base("reviewer", "claude_code", "Claude Code")
    plan = (run or {}).get("roles") or roles.DEFAULT
    active = (run or {}).get("stage_role") or {}
    requested = (run or {}).get("reviewer_model_request")
    if (run or {}).get("roles"):
        # The selected plan may change while the previously dispatched reviewer finishes.
        requested = DEFAULT_REVIEWER_MODEL if requested and plan["review"] == "claude" else None
    if "claude" in (plan["draft"], plan["revise"]) or active.get("provider") == "claude":
        requested = DEFAULT_REVIEWER_MODEL
    snap["requested_model"] = metric(identifier(requested), "工作台子代理配置", "本任务 Claude 子代理请求",
                                     (run or {}).get("created"), "configured")
    snap["coordinator_requested_model"] = missing("未取得桌面会话选择", "评审主会话")
    snap["coordinator_requested_effort"] = missing("未取得桌面会话选择", "评审主会话")
    observations = {}
    for role, row in rows:
        message = row.get("message")
        if row.get("type") != "assistant" or not isinstance(message, dict):
            continue
        if row.get("entrypoint") == "claude-desktop":
            snap["client"] = "Claude Desktop · Code"
        model = identifier(message.get("model"))
        if not model or model == "synthetic":
            continue
        mid = message.get("id")
        if not isinstance(mid, str) or not mid:
            continue
        effort = row.get("perTurnEffort") or row.get("effort")
        observations[(role, mid)] = (row.get("timestamp"), model,
                                     effort if isinstance(effort, str) and effort in EFFORT else None,
                                     _usage_total(message.get("usage"), claude=True))
    for role, prefix, scope in (("reviewer", "reviewer_", "最近独立审稿子代理"),
                                ("writer", "writer_", "最近写作子代理"),
                                ("session", "coordinator_", "Claude 主会话回复")):
        matches = (v for (observed_role, _), v in observations.items() if observed_role == role)
        last = max(matches, key=lambda v: v[0] or "", default=(None, None, None, None))
        snap[prefix + "model"] = metric(last[1], "Claude Code 回复元数据", scope, last[0])
        snap[prefix + "effort"] = metric(last[2], "Claude Code 回复元数据", scope, last[0])
    for field in ("model", "effort"):
        options = [snap[prefix + field] for prefix in ("reviewer_", "writer_")]
        snap[field] = max(options, key=lambda item: item["observed_at"] or "")
    if observations:
        totals = [v[3] for v in observations.values() if v[3] is not None]
        scope = "本任务已关联回复（含缓存）" if len(totals) == len(observations) else "部分已关联回复（含缓存）"
        at = max((v[0] for v in observations.values() if v[3] is not None and v[0]), default=None)
        snap["tokens"] = metric(sum(totals) if totals else None, "Claude Code 回复用量", scope, at)
    return snap


def archived_contact(run, rows):
    if not run:
        return None
    calls, contacts = set(), []
    for role, row in rows:
        blocks = row["message"].get("content", [])
        if role != "session" or not isinstance(blocks, list):
            continue
        for block in blocks:
            if not isinstance(block, dict):
                continue
            sid = row.get("sessionId")
            if (block.get("name") in (SUBMIT, SUBMIT_AUTHOR) and
                    (block.get("input") or {}).get("run_id") == run["id"]):
                calls.add((sid, block.get("id")))
            if block.get("type") != "tool_result" or (sid, block.get("tool_use_id")) not in calls:
                continue
            content = block.get("content")
            if isinstance(content, list):
                content = "".join(b.get("text", "") for b in content if isinstance(b, dict) and b.get("type") == "text")
            try:
                result = json.loads(content)
            except (TypeError, ValueError, RecursionError):
                continue
            if (isinstance(result, dict) and result.get("run_id") == run["id"] and
                    result.get("status") in ("accepted", "duplicate")):
                contacts.append({"project":run["project"], "seen_at":row.get("timestamp"), "operation":"submit",
                                 "source":"Claude Code 提交回执", "state":"stale", "live":False})
    if contacts:
        return max(contacts, key=_contact_time)
    if any(recorded_assignment(r)[0] == "claude" for r in run.get("receipts", [])):
        return {"project":run["project"], "seen_at":None, "operation":"submit", "source":"工作台 Claude 回执",
                "state":"stale", "live":False}
    return None


def _contact_time(contact):
    try:
        return datetime.fromisoformat(contact["seen_at"]).timestamp()
    except (TypeError, KeyError, ValueError, OSError):
        return 0


def _iso_timestamp(seconds):
    if not isinstance(seconds, (float, int)) or isinstance(seconds, bool):
        return None
    try:
        return datetime.fromtimestamp(seconds, timezone.utc).isoformat()
    except (ValueError, OverflowError, OSError):
        return None


def _percent(value):
    return type(value) in (float, int) and 0 <= value <= 100


def codex_windows(response, when):
    limits = response.get("rateLimitsByLimitId") or {}
    bucket = limits.get("codex")
    if bucket is None:
        legacy = response.get("rateLimits") or {}
        if legacy.get("limitId") == "codex" or (not limits and legacy.get("limitId") is None):
            bucket = legacy
    if not isinstance(bucket, dict) or bucket.get("limitId") not in (None, "codex"):
        bucket = {}
    windows = []
    for key, label in (("primary", "主窗口"), ("secondary", "次窗口")):
        window = bucket.get(key) or {}
        pct, mins = window.get("usedPercent"), window.get("windowDurationMins")
        if not _percent(pct):
            continue
        if count(mins) and mins:
            if mins % 1440 == 0:
                label = f"{mins // 1440} 天"
            elif mins % 60 == 0:
                label = f"{mins // 60} 小时"
            else:
                label = f"{mins} 分钟"
        windows.append({"label": label, "used_percent": pct, "resets_at": _iso_timestamp(window.get("resetsAt"))})
    return {**metric(windows[0]["used_percent"] if windows else None, "Codex account/rateLimits/read",
                     "Codex 账号", when.isoformat() if windows else None), "windows": windows}


def _quota_request(exe):
    # Initialize before sending account requests. No API keys, prompts or account objects.
    with subprocess.Popen([exe, "app-server", "--listen", "stdio://"], stdin=subprocess.PIPE,
                          stdout=subprocess.PIPE, stderr=subprocess.DEVNULL, creationflags=codex.NO_WINDOW) as proc:
        lines = queue.Queue()
        def receive():
            try:
                for line in proc.stdout:
                    lines.put(line)
            finally:
                lines.put(None)
        reader = threading.Thread(target=receive, daemon=True)
        reader.start()
        deadline = time.monotonic() + 6
        def send(obj):
            proc.stdin.write((json.dumps(obj) + "\n").encode())
            proc.stdin.flush()
        def response(number):
            while True:
                line = lines.get(timeout=max(0, deadline - time.monotonic()))
                if line is None:
                    raise OSError("app-server closed")
                event = json.loads(line)
                if event.get("id") == number:
                    return event.get("result") or {}
        try:
            send({"id": 1, "method": "initialize", "params": {"clientInfo": {
                "name": "agent_review_workbench", "version": "1"}}})
            if not response(1):
                return {}
            send({"method": "initialized"})
            send({"id": 2, "method": "account/rateLimits/read"})
            return response(2)
        finally:
            if proc.poll() is None:
                proc.kill()
            proc.wait()
            reader.join(timeout=1)


def codex_quota(exe):
    try:
        return codex_windows(_quota_request(exe), now())
    except (OSError, ValueError, TypeError, AttributeError, queue.Empty):
        return missing("Codex 账号未返回额度窗口", "Codex 账号")


def desktop_installed():
    if os.name != "nt":
        return False
    import winreg
    key = r"Software\Classes\Local Settings\Software\Microsoft\Windows\CurrentVersion\AppModel\Repository\Packages"
    try:
        with winreg.OpenKey(winreg.HKEY_CURRENT_USER, key) as packages:
            for i in range(winreg.QueryInfoKey(packages)[0]):
                if re.fullmatch(r"Claude_[^\\]+__pzs8sxrjxfjjc", winreg.EnumKey(packages, i), re.I):
                    return True
    except OSError:
        pass
    local = os.environ.get("LOCALAPPDATA")
    if local:
        return any(p.is_file() for p in (Path(local)/"AnthropicClaude").glob("app-*/claude.exe"))
    return False


def _metadata_file(path, root):
    # Do not follow a junction or symlink to an unrelated client/profile.
    try:
        for item in (path, *path.parents):
            info = item.lstat()
            if stat.S_ISLNK(info.st_mode) or getattr(info, "st_file_attributes", 0) & stat.FILE_ATTRIBUTE_REPARSE_POINT:
                return False
            if item == root:
                return stat.S_ISREG(path.stat().st_mode)
    except OSError:
        pass
    return False


def _read_file(path, limit):
    if path.stat().st_size > limit:
        return {}
    with path.open(encoding="utf-8-sig") as source:
        obj = json.load(source)
    return obj if isinstance(obj, dict) else {}


@lru_cache(maxsize=64)
def _desktop_record(path, size, modified):
    try:
        obj = _read_file(path, 24 * 1024 * 1024)
        return (obj.get("cwd"), obj.get("cliSessionId"), identifier(obj.get("model")),
                identifier(obj.get("effort")), obj.get("lastActivityAt"))
    except (OSError, ValueError, RecursionError):
        return (None,) * 5


def _desktop_roots():
    local = os.environ.get("LOCALAPPDATA")
    appdata = os.environ.get("APPDATA")
    candidates = []
    if local:
        base = Path(local)
        candidates += [base/"Claude-Data"/DESKTOP_PACKAGE,
                       base/"Packages"/"Claude_pzs8sxrjxfjjc"/"LocalCache"/"Roaming"/"Claude"]
    if appdata:
        candidates.append(Path(appdata)/"Claude")
    return [p for p in candidates if p.is_absolute() and p.is_dir()]


def _matched_desktop(roots, project, sessions):
    if not project or not sessions:
        return None
    found, organizations = [], {}
    for root in roots:
        for path in (root/"claude-code-sessions").glob("*/*/local_*.json"):
            if not _metadata_file(path, root):
                continue
            try:
                info = path.stat()
                cwd, sid, model, effort, ts = _desktop_record(path, info.st_size, info.st_mtime_ns)
            except OSError:
                continue
            if not isinstance(cwd, str) or os.path.normcase(os.path.normpath(cwd)) != os.path.normcase(os.path.normpath(project)):
                continue
            if sid in sessions and count(ts):
                org = path.parent.name
                organizations.setdefault(sid, set()).add(org)
                found.append((ts, str(root), org, model, effort, sid))
    if not found:
        return None
    latest = max(found, key=lambda row: row[0])
    return latest[:-1] if len(organizations[latest[-1]]) == 1 else None


def desktop_quota(path, organization, when):
    source, scope = "Claude Desktop 额度记录", "桌面账号最近采样"
    try:
        if not _metadata_file(path, path.parent):
            return missing(source, scope)
        info = path.stat()
        samples = _quota_samples(path, info.st_mtime_ns, info.st_size)
    except (OSError, ValueError, RecursionError):
        return missing(source, scope)
    if not organization:
        orgs = {s[1] for s in samples}
        if len(orgs) != 1:
            return missing(source, scope)
        organization = orgs.pop()
    rows = [s for s in samples if s[1] == organization and s[0] <= when.timestamp()*1000]
    if not rows:
        return missing(source, scope)
    ts, _, short, week = max(rows, key=lambda row: row[0])
    windows = [{"label": label, "used_percent": value, "resets_at": None}
               for label, value in (("5 小时", short), ("7 天", week)) if _percent(value)]
    freshness = "stale" if when.timestamp() - ts/1000 > QUOTA_SAMPLE_SECONDS else "observed"
    return {**metric(windows[0]["used_percent"] if windows else None, source, scope,
                     _iso_timestamp(ts/1000), freshness), "windows": windows}


def _unbound_desktop_quota(roots, when):
    """Show a local sample globally only when every available history agrees on one organization."""
    scope = "本机桌面账号采样（未关联任务）"
    unknown = missing("Claude Desktop 额度记录", scope)
    histories, organizations = [], set()
    for root in roots:
        path = root / "plan-usage-history.json"
        if not path.exists():
            continue
        if not _metadata_file(path, root):
            return unknown
        try:
            info = path.stat()
            samples = _quota_samples(path, info.st_mtime_ns, info.st_size)
        except (OSError, ValueError, RecursionError):
            return unknown
        organizations.update(sample[1] for sample in samples)
        histories.append(path)
    if len(organizations) != 1:
        return unknown
    org = organizations.pop()
    readings = [desktop_quota(path, org, when) for path in histories]
    latest = max((r for r in readings if r["value"] is not None),
                 key=lambda r: r["observed_at"], default=unknown)
    return {**latest, "scope": scope}


@lru_cache(maxsize=8)
def _quota_samples(path, modified, size):
    data = _read_file(path, 8 * 1024 * 1024)
    if data.get("version") not in (1, 2) or not isinstance(data.get("samples"), list):
        return ()
    return tuple((s["t"], s["org"], s["u"].get("fh"), s["u"].get("sd")) for s in data["samples"]
                 if isinstance(s, dict) and count(s.get("t")) and isinstance(s.get("org"), str)
                 and isinstance(s.get("u"), dict))


@dataclass(frozen=True)
class ProviderAdapter:
    """A provider checks its client and reports metrics for a task or global view."""
    check: Callable
    read: Callable
    cache_seconds: float = 0


class Participants:
    def __init__(self, *, adapters=None, slots=(("author", "codex"), ("reviewer", "claude_code")), legacy_desktop=False):
        self._lock = threading.Lock()
        self._last_checks = {}
        self._checked = None
        self.installed = False
        self.path = None
        self.signed = None
        self.seen_at = None
        self.quota = missing("等待 Codex 账号查询", "Codex 账号")
        self.previous_contacts = {}
        self.legacy_desktop = legacy_desktop
        self.cli = {}
        self.cli_quota = missing("等待 Claude Code CLI 提供额度", "Claude 订阅账号")
        self._sample_lock = threading.RLock()
        self.slots = slots
        self.adapters = {
            "codex": ProviderAdapter(self._refresh_codex, self._codex_snapshot, CACHE_SECONDS),
            "claude_code": (ProviderAdapter(self.refresh_claude, self._claude_snapshot, CACHE_SECONDS) if legacy_desktop
                            else ProviderAdapter(self._refresh_cli, self._cli_snapshot, CACHE_SECONDS)),
            **(adapters or {}),
        }

    def refresh_claude(self, explicit=None):
        self.installed = desktop_installed()
        # A new check rereads the desktop's files, including a replacement with identical stat metadata.
        _quota_samples.cache_clear()
        _desktop_record.cache_clear()

    def public_cli_status(self):
        with self._sample_lock:
            return {k:v for k,v in self.cli.items() if k in ("executable","version","logged_in","auth_method","message","login_pending")}

    @staticmethod
    def _cli_reading(sample, source):
        windows = sample.get("windows") or []
        first = next((w for w in windows if _percent(w.get("used_percent"))), {})
        return {**metric(first.get("used_percent"), source, "Claude 订阅账号", sample.get("observed_at")),
                "windows":windows}

    def remember_cli_event(self, event):
        with self._sample_lock:
            key = event.get("account_key")
            if key and self.cli.get("logged_in") and key == self.cli.get("account_key") and event.get("windows"):
                self.cli_quota = self._cli_reading(event, "Claude Code CLI 运行事件")

    def _refresh_cli(self, explicit=None):
        from .claude_install import cli_status, quota_for_cli
        status = cli_status()
        sample = quota_for_cli(status) if status.get("logged_in") else None
        with self._sample_lock:
            if (sample or {}).get("account_changed"):
                reason = sample.get("reason") or "当前订阅身份未确认，请重新查询。"
                self.cli = dict(status) if not status.get("account_key") else {
                    **status, "logged_in":None, "account_key":None, "message":reason}
                self.cli_quota = missing(reason, "Claude 订阅账号")
                return
            same = bool(status.get("account_key") and status.get("account_key") == self.cli.get("account_key"))
            self.cli = status
            if sample and sample.get("windows"):
                self.cli_quota = self._cli_reading(sample, "Claude Code CLI /usage")
            elif same and status.get("logged_in") and self.cli_quota.get("observed_at"):
                self.cli_quota = {**self.cli_quota, "state":"stale"}
            else:
                reason = (sample or {}).get("reason") or ("CLI 本次未返回额度窗口" if status.get("logged_in") else status.get("message"))
                self.cli_quota = missing(reason or "等待 Claude Code CLI 登录", "Claude 订阅账号")

    def _cli_snapshot(self, run, bridge):
        result = _base("reviewer", "claude_code", "Claude Code CLI")
        run = run or {}
        plan = run.get("roles") or roles.DEFAULT
        if "claude" in plan.values():
            result["requested_model"] = metric("Opus", "工作台 Claude 角色配置", "任务请求", run.get("created"), "configured")
        receipts = [r for r in run.get("receipts", []) if recorded_assignment(r)[0] == "claude"
                    and r.get("source") == "Claude Code CLI"]
        if receipts:
            last = receipts[-1]
            for key in ("model","effort"):
                result[key] = metric(identifier(last.get("actual_" + key)), "Claude Code CLI 运行回执",
                                     "本任务最近的 Claude 调用", last.get("observed_at"))
            counts = [_usage_total(r.get("usage"), claude=True) for r in receipts]
            known = [v for v in counts if v is not None]
            result["tokens"] = metric(sum(known) if known else None, "Claude Code CLI result.usage",
                                      "本任务 CLI 调用（含缓存）" if len(known) == len(counts) else "部分 CLI 调用（含缓存）",
                                      last.get("observed_at"))
        with self._sample_lock:
            status = self.cli
            result["connected"] = bool(status.get("logged_in"))
            result["connection"] = metric(status.get("message") or "等待检测", "Claude Code CLI auth status", "本机客户端")
            result["quota"] = dict(self.cli_quota)
        return result

    def refresh(self, explicit, *, force=False):
        # Each completed check publishes a new entry; even simultaneous clicks on a coarse OS clock can join it.
        at_request = self._last_checks.copy()
        with self._lock:
            for provider in dict.fromkeys(provider for _, provider in self.slots):
                adapter = self.adapters[provider]
                last = self._last_checks.get(provider)
                if last and last[0] == explicit:
                    # Another caller finished this check while we waited for the lock.
                    if last is not at_request.get(provider) or (not force and time.monotonic() - last[1] < adapter.cache_seconds):
                        continue
                adapter.check(explicit)
                self._last_checks[provider] = (explicit, time.monotonic())

    def _refresh_codex(self, explicit):
        path, signed = codex.connection(explicit)
        quota = codex_quota(path) if signed else missing("未确认 Codex 登录", "Codex 账号")
        self.path, self.signed, self.quota = path, signed, quota
        self._checked, self.seen_at = time.monotonic(), now().isoformat()

    def settings_snapshot(self, run, bridge, default_model, default_effort):
        snapshots = self.snapshots(run, bridge)
        for slot in snapshots:
            for key in ("model", "effort", "tokens", "coordinator_model", "coordinator_effort"):
                if run and key in slot and slot[key]["value"] is not None:
                    slot[key]["scope"] = "最近任务 · " + slot[key]["scope"]
            if slot["role"] == "author" and slot["provider"] == "codex":
                for key, value in (("requested_model", default_model), ("requested_effort", default_effort)):
                    slot[key] = metric(value, "工作台默认参数", "新任务默认选择", state="configured")
            if run and slot["provider"] == "claude_code" and self.legacy_desktop:
                global_reading = self.adapters["claude_code"].read(None, bridge)
                if global_reading["quota"]["value"] is not None:
                    slot["quota"] = global_reading["quota"]
            if not run and slot["provider"] == "claude_code":
                slot["requested_model"] = metric(DEFAULT_REVIEWER_MODEL, "工作台独立审稿配置",
                                                 "新任务默认选择", state="configured")
        return snapshots

    def snapshots(self, run, bridge):
        selected = []
        for role, provider in self.slots:
            reading = self.adapters[provider].read(run, bridge)
            snapshot = _base(role, provider, reading["client"])
            client_key = "claude" if provider == "claude_code" else provider
            plan = (run or {}).get("roles") or roles.DEFAULT
            stages = [stage for stage in roles.STAGES if plan.get(stage) == client_key]
            selected.append({**snapshot, **reading, "role": role, "provider": provider, "assigned_stages": stages})
        return selected

    def _codex_snapshot(self, run, bridge):
        author = author_snapshot(run)
        stale = self._checked is not None and time.monotonic() - self._checked >= CACHE_SECONDS
        author["connected"] = bool(self.signed) and not stale
        if self.path:
            status = ("未检测到" if self.path == "未找到 Codex" else
                      {True: "已登录", False: "未登录", None: "登录状态未知"}[self.signed])
            author["connection"] = metric(status, "Codex login status", "本机客户端", self.seen_at,
                                          "stale" if stale else "observed")
        author["quota"] = dict(self.quota)
        if stale and author["quota"]["state"] == "observed":
            author["quota"]["state"] = "stale"
        return author

    def _claude_snapshot(self, run, bridge):
        project = (run or {}).get("project")
        latest = getattr(bridge, "last_contact", None)
        if project and bridge:
            contact = (getattr(bridge, "contacts", {}) or {}).get(os.path.normcase(project))
            if not contact and latest and os.path.normcase(latest["project"]) == os.path.normcase(project):
                contact = latest
        else:
            contact = latest
        when = now()
        rows, sessions = (), set()
        if run and run.get("id") and project:
            from . import history
            rows = list(history.claude_rows(run))
            # A successful claim also binds its session if the transcript has been moved or expired.
            sessions.update(sid for sid in run.get("claude_session_ids") or [] if history.valid_session(sid))
            sessions.update(history.session_ids(run))
        reviewer = reviewer_snapshot(run, rows)
        roots = _desktop_roots()
        if not run and contact and contact.get("session_id"):
            sessions.add(contact["session_id"])
        match = _matched_desktop(roots, project or (contact or {}).get("project"), sessions)
        if match:
            ts, root, org, model, effort = match
            reviewer["client"] = "Claude Desktop · Code"
            scope = "任务关联桌面会话最近选择" if run else "本机插件关联会话最近选择（未关联任务）"
            for key, value in (("coordinator_requested_model", model), ("coordinator_requested_effort", effort)):
                reviewer[key] = metric(value, "Claude Desktop 会话选择", scope,
                                       _iso_timestamp(ts/1000), "configured")
            reviewer["quota"] = desktop_quota(Path(root)/"plan-usage-history.json", org, when)
            reviewer["quota"]["scope"] = "任务关联桌面账号最近采样" if run else "本机插件关联账号最近采样（未关联任务）"
        elif not run:
            reviewer["quota"] = _unbound_desktop_quota(roots, when)
        reviewer["connected"] = False
        if contact:
            stamp = contact.get("seen_at")
            try:
                fresh = 0 <= (when - datetime.fromisoformat(stamp)).total_seconds() <= CONTACT_SECONDS
            except (TypeError, ValueError):
                fresh = False
            reviewer["connected"] = fresh
            reviewer["last_contact"] = {**{k: contact.get(k) for k in ("project", "seen_at", "operation")},
                    "source":"项目插件心跳", "live":fresh, "state":"observed" if fresh else "stale"}
            reviewer["connection"] = metric("插件最近已联络" if fresh else "插件上次联络",
                    "项目插件心跳", "当前项目" if project else "本机插件", stamp, "observed" if fresh else "stale")
        else:
            if self.installed:
                reviewer["client"] = "Claude Desktop · Code"
            previous = (self.previous_contacts.get(os.path.normcase(project)) if project else
                        max(self.previous_contacts.copy().values(), key=_contact_time, default=None))
            archive = archived_contact(run, rows)
            last = max((c for c in (previous, archive) if c), key=_contact_time, default=None)
            reviewer["last_contact"] = last
            if last:
                reviewer["connection"] = metric("本次启动未联络 · 有历史回执", last["source"], "此前项目联络",
                                                last["seen_at"], "stale")
            else:
                reviewer["connection"] = metric("已安装 · 等待插件" if self.installed else "等待插件联络",
                                                "Windows 应用注册 / 插件握手", "本机客户端", self.seen_at)
        return reviewer
