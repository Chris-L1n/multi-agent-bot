"""Build plugins/multi-agent-bot/bin/ (multi-agent-bot.exe + _internal/) from src/ (Windows; needs PyInstaller).

    python -m pip install pyinstaller
    python tools/build_plugin.py

The exe is built one-folder, not one-file: a one-file exe unpacks itself into %TEMP%\\_MEI* on every start and
leaves that folder behind whenever it is killed (hosts stop MCP servers and cancelled jobs that way).

Also writes codex.mcp.json: Codex 0.167 on Windows does not expand ${PLUGIN_ROOT} in MCP settings, so the
server is started through cmd.exe, which expands %USERPROFILE%, at the fixed path where Codex installs the
plugin (~/.codex/plugins/cache/<marketplace>/<plugin>/<version>/).
"""
import json
import shutil
import subprocess
import sys
import tempfile
import hashlib
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
SOURCE = ROOT / "src"
PLUGIN = ROOT / "plugins" / "multi-agent-bot"
TARGET = PLUGIN / "bin" / "multi-agent-bot.exe"


WAIT_MAX = 1500  # One team_wait call may block up to 25 minutes.


def bin_sha256(folder):
    """One hash over every file in the one-folder build (relative path + content)."""
    digest = hashlib.sha256()
    for path in sorted(p for p in folder.rglob("*") if p.is_file()):
        digest.update(path.relative_to(folder).as_posix().encode("utf-8") + b"\0")
        digest.update(hashlib.sha256(path.read_bytes()).digest())
    return digest.hexdigest()


def write_codex_mcp():
    from agent_team import VERSION
    for manifest in (PLUGIN / ".codex-plugin" / "plugin.json", PLUGIN / ".claude-plugin" / "plugin.json"):
        data = json.loads(manifest.read_text(encoding="utf-8"))
        if data["version"] != VERSION:
            raise SystemExit(f"{manifest} says {data['version']}, agent_team says {VERSION}")
    market = json.loads((ROOT / ".agents" / "plugins" / "marketplace.json").read_text(encoding="utf-8"))
    plugin = market["plugins"][0]["name"]
    exe = rf"%USERPROFILE%\.codex\plugins\cache\{market['name']}\{plugin}\{VERSION}\bin\{TARGET.name}"
    # Codex cuts a tool call at 300 s by default and progress notifications do not extend it, so the
    # plugin raises its own limit; team_wait stays below it.
    config = {"mcpServers": {"team": {"command": "cmd.exe", "args": ["/d", "/c", exe, "mcp", "--wait-max", str(WAIT_MAX)],
                                      "tool_timeout_sec": WAIT_MAX + 300}}}
    (PLUGIN / "codex.mcp.json").write_text(json.dumps(config, indent=2) + "\n", encoding="utf-8")


def main():
    sys.path.insert(0, str(SOURCE))
    write_codex_mcp()
    with tempfile.TemporaryDirectory(prefix="agent-team-build-") as work:
        work = Path(work)
        from agent_team import build_info
        manifest = build_info.source_manifest(ROOT)
        metadata = work / '_build_info.json'
        metadata.write_text(json.dumps(manifest, indent=2) + '\n', encoding='utf-8')
        entry = work / "agent_team_entry.py"
        entry.write_text("import sys\nfrom agent_team.__main__ import main\nsys.exit(main())\n", encoding="utf-8")
        subprocess.run([sys.executable, "-m", "PyInstaller", "--noconfirm", "--onedir", "--console",
                        "--name", "multi-agent-bot", "--paths", str(SOURCE), "--collect-submodules", "agent_team",
                        "--collect-submodules", "workbench",
                        "--add-data", str(metadata) + ";agent_team",
                        "--distpath", str(work / "dist"), "--workpath", str(work / "build"),
                        "--specpath", str(work), str(entry)], check=True, cwd=SOURCE)
        shutil.rmtree(TARGET.parent, ignore_errors=True)
        shutil.copytree(work / "dist" / "multi-agent-bot", TARGET.parent)
        receipt = {**manifest, 'exe_sha256': hashlib.sha256(TARGET.read_bytes()).hexdigest(),
                   'bin_sha256': bin_sha256(TARGET.parent)}
        (PLUGIN / 'build-info.json').write_text(json.dumps(receipt, indent=2) + '\n', encoding='utf-8')
    print(TARGET, TARGET.stat().st_size)


if __name__ == "__main__":
    main()
