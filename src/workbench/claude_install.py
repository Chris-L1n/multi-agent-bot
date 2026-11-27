"""Local, unmodified Claude Code CLI, its own subscription login and read-only usage report."""
from datetime import datetime, timezone
import hashlib
import json
import os
from pathlib import Path
import re
import shutil
import subprocess
import tempfile
import threading


NO_WINDOW = getattr(subprocess, "CREATE_NO_WINDOW", 0)
_login_process = None
_login_lock = threading.Lock()
_install_lock = threading.Lock()


def subscription_env():
    # Keep the user's normal OS, proxy and certificate settings. Select the CLI's
    # default account directory and suppress ambient tokens, model/provider redirects
    # and outbound instrumentation only for this child process.
    prefixes = ("ANTHROPIC_", "CLAUDE_", "CLAUDECODE", "CLAUDEAI_", "OTEL_", "MCP_")
    env = {k: v for k, v in os.environ.items()
           if not k.upper().startswith(prefixes) and k.upper() not in {"NODE_OPTIONS", "BASH_ENV", "ENV"}}
    env.update(DISABLE_TELEMETRY="1", DISABLE_ERROR_REPORTING="1")
    return env


def find_cli():
    home = Path.home()
    roots = [Path(os.environ.get("LOCALAPPDATA") or home / "AppData/Local")]
    if program_files := os.environ.get("ProgramFiles"):
        roots.append(Path(program_files))
    candidates = [home / ".local/bin/claude.exe"]
    for root in roots:
        winget = root / "Microsoft/WinGet" if root == roots[0] else root / "WinGet"
        candidates.append(winget / "Links/claude.exe")
        candidates += list((winget / "Packages").glob("Anthropic.ClaudeCode_*/claude.exe"))
    found = shutil.which("claude.exe" if os.name == "nt" else "claude")
    if found:
        candidates.append(Path(found))
    for candidate in candidates:
        try:
            path = candidate.resolve(strict=True)
            if not path.is_file() or path.parent == Path.cwd().resolve():
                continue
            # Claude Desktop also ships an executable of this name; it has a separate session.
            parts = {part.lower() for part in path.parts}
            if ("claude-data" in parts or "windowsapps" in parts or "anthropicclaude" in parts
                    or any(p.startswith("claude_pzs8sxrjxfjjc") for p in parts)):
                continue
            return str(path)
        except (OSError, RuntimeError):
            continue
    return None


def _command(executable, args, cwd, *, timeout=12, input_text=None):
    return subprocess.run(
        [executable, *args], cwd=cwd, env=subscription_env(), input=input_text,
        capture_output=True, encoding="utf-8", errors="replace", timeout=timeout,
        creationflags=NO_WINDOW,
    )


def _account_key(account):
    identity = account.get("email")
    organization = account.get("orgId")
    # A single Claude user can join multiple organizations with separate quota windows.
    if not isinstance(identity, str) or not identity.strip() or not isinstance(organization, str) or not organization.strip():
        return None
    encoded = json.dumps([identity.strip().casefold(), organization.strip()], ensure_ascii=True).encode()
    return hashlib.sha256(b"agent-review-workbench:claude.ai:" + encoded).hexdigest()


def cli_status(executable=None, *, cwd=None):
    exe = executable or find_cli()
    status = {"executable": str(exe) if exe else None, "version": None, "logged_in": None,
              "auth_method": None, "account_key": None, "login_pending": False,
              "message": "未找到独立 Claude Code CLI。"}
    with _login_lock:
        status["login_pending"] = _login_process is not None and _login_process.poll() is None
    if not exe:
        return status
    try:
        with tempfile.TemporaryDirectory(prefix="arw-claude-status-") as temp:
            directory = cwd or temp
            version = _command(exe, ["--version"], directory)
            match = re.fullmatch(r"(\d+\.\d+\.\d+(?:[-+][\w.-]+)?) \(Claude Code\)", version.stdout.strip())
            if version.returncode or not match:
                return {**status, "message": "所选程序未报告有效的 Claude Code 版本。"}
            status["version"] = match[1]
            result = _command(exe, ["--setting-sources", "", "auth", "status"], directory)
            account = json.loads(result.stdout)
        if result.returncode not in (0, 1) or not isinstance(account, dict) or type(account.get("loggedIn")) is not bool:
            raise ValueError("Invalid authentication response")
        method = account.get("authMethod")
        if method not in {"none", "claude.ai", "api_key", "api_key_helper", "oauth_token", "third_party"}:
            raise ValueError("Unknown authentication method")
        status["auth_method"] = method
        valid = (result.returncode == 0 and account["loggedIn"] and method == "claude.ai"
                 and account.get("apiProvider") in (None, "firstParty"))
        status["logged_in"] = valid
        if valid:
            status.update(account_key=_account_key(account), message="已登录 Claude 订阅。", login_pending=False)
        elif account["loggedIn"]:
            status["message"] = "当前 CLI 认证方式不是 Claude 订阅。请使用 Claude 订阅登录。"
        else:
            status["message"] = "Claude Code 已安装，等待订阅登录。"
    except (OSError, subprocess.SubprocessError, ValueError, TypeError):
        status["message"] = "无法读取 Claude Code CLI 的登录状态，请重新检测。"
    return status


def install_cli():
    with _install_lock:
        current = cli_status()
        if current["version"]:
            return current
        winget = shutil.which("winget.exe")
        if not winget:
            raise ValueError("未找到 Windows 程序包管理器。请安装 Microsoft「应用安装程序」，再重试。")
        try:
            with tempfile.TemporaryDirectory(prefix="arw-claude-install-") as temp:
                proc = _command(winget, ["install", "--source", "winget", "--id", "Anthropic.ClaudeCode",
                    "--exact", "--scope", "user", "--accept-source-agreements", "--accept-package-agreements",
                    "--disable-interactivity", "--silent"], temp, timeout=600)
            ready = cli_status()
            if ready["version"]:
                return ready
            raise ValueError(f"WinGet 未能安装可用的 Claude Code CLI（退出码 {proc.returncode}）。")
        except (OSError, subprocess.SubprocessError):
            raise ValueError("WinGet 未能完成 Claude Code 安装，请检查网络后重试。") from None


def login_cli():
    global _login_process
    status = cli_status()
    if status["logged_in"]:
        return status
    if not status["version"]:
        raise ValueError("请先安装 Claude Code CLI。")
    with _login_lock:
        if _login_process is None or _login_process.poll() is not None:
            # The official CLI owns both browser OAuth and any terminal fallback.
            # The workbench never receives its login URL, authorization code, or tokens.
            directory = Path(os.environ.get("SystemRoot", r"C:\Windows")) / "System32"
            _login_process = subprocess.Popen(
                [status["executable"], "--setting-sources", "", "auth", "login", "--claudeai"],
                cwd=directory, env=subscription_env(), close_fds=True,
                creationflags=getattr(subprocess, "CREATE_NEW_CONSOLE", 0),
            )
    return {**status, "login_pending": True, "message": "请在浏览器完成 Claude 授权；如需输入验证码，请回到官方 CLI 窗口。"}


def _windows(report):
    data = report.get("rate_limits")
    rows = data.get("limits") if isinstance(data, dict) else None
    windows = []
    for row in rows if isinstance(rows, list) else ():
        if not isinstance(row, dict):
            continue
        percent = row.get("percent")
        if type(percent) not in (float, int) or not 0 <= percent <= 100:
            continue
        kind = row.get("kind")
        if not isinstance(kind, str) or not kind.strip():
            continue
        title = {"session": "5 小时", "weekly_all": "7 天", "weekly_scoped": "7 天"}.get(kind, kind)
        scope = row.get("scope") or {}
        if isinstance(scope, dict):
            for item in ("model", "surface"):
                obj = scope.get(item)
                if isinstance(obj, dict) and isinstance(obj.get("display_name"), str) and obj["display_name"]:
                    title += " · " + obj["display_name"][:100]
        reset = row.get("resets_at")
        try:
            stamp = datetime.fromisoformat(reset) if isinstance(reset, str) else None
            reset = stamp.isoformat() if stamp and stamp.tzinfo else None
        except ValueError:
            reset = None
        windows.append({"label": title[:220], "used_percent": percent, "resets_at": reset})
    return windows


def quota_for_cli(status):
    """Send only control packets; unknown protocols cannot turn a button click into inference."""
    base = {"source": "Claude Code CLI /usage", "scope": "CLI 订阅账号", "value": None,
            "windows": [], "observed_at": None, "state": "unavailable", "account_key": status.get("account_key")}
    if status.get("logged_in") is not True or not status.get("executable"):
        return {**base, "reason": "需要先用 Claude Code CLI 登录订阅。"}
    if not status.get("account_key"):
        return {**base, "account_changed": True, "reason": "CLI 未提供可确认的订阅账号标识。"}
    packets = ({"type":"control_request", "request_id":key, "request":{"subtype":command}}
               for key, command in (("init","initialize"), ("usage","get_usage")))
    windows = []
    reason = "CLI 尚未返回可显示的订阅额度窗口。"
    try:
        with tempfile.TemporaryDirectory(prefix="arw-claude-usage-") as temp:
            proc = _command(status["executable"], ["-p", "--setting-sources", "",
                "--input-format", "stream-json", "--output-format", "stream-json", "--verbose",
                "--no-session-persistence", "--strict-mcp-config", "--mcp-config", '{"mcpServers":{}}',
                "--tools", "", "--no-chrome"], temp,
                input_text="".join(json.dumps(p) + "\n" for p in packets), timeout=20)
        if proc.returncode:
            raise ValueError("Usage unavailable")
        results = {}
        for line in proc.stdout.splitlines():
            packet = json.loads(line)
            if packet.get("type") == "control_response":
                value = packet.get("response") or {}
                if value.get("subtype") == "success":
                    results[value.get("request_id")] = value.get("response")
        if not isinstance(results.get("usage"), dict):
            raise ValueError("Unsupported usage control")
        windows = _windows(results["usage"])
    except (OSError, subprocess.SubprocessError, ValueError, TypeError, AttributeError):
        reason = "Claude Code CLI 未返回额度报告。"
    # The SDK initialize packet exposes an organization display name, while auth
    # status can expose its ID. Check even on a failed/empty read so that an old
    # sample cannot carry over to an account that signed out during the query.
    current = cli_status(status["executable"])
    if not current["logged_in"] or current["account_key"] != status.get("account_key"):
        return {**base, "account_changed": True, "reason": "CLI 用量查询未确认相同订阅账号，请重新检测。"}
    if not windows:
        return {**base, "reason": reason}
    return {**base, "windows": windows, "value": windows[0]["used_percent"], "state": "observed",
            "observed_at": datetime.now(timezone.utc).isoformat()}
