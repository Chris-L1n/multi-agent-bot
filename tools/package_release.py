"""Make the zip to share: only release files, checked for this computer's personal traces.

Copying the folder directly would also copy `.workbench/` (job records and the lead's conversation archive)
and `__pycache__/` (compiled files that contain local paths). This tool leaves those out, checks that the exe
was built from exactly these sources, and refuses to write the zip if any file contains this computer's
user name, home folder or computer name.

    python tools/package_release.py                      # dist/multi-agent-bot-<version>.zip
    python tools/package_release.py --forbid "my name"   # also refuse other strings
"""
import argparse
import hashlib
import json
import os
import re
import sys
import zipfile
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "src"))
sys.dont_write_bytecode = True

SKIP_DIRS = {".git", ".workbench", "__pycache__", ".venv", "venv", "build", "dist", ".pytest_cache", ".idea", ".vscode"}
SKIP_SUFFIXES = (".pyc", ".pyo", ".spec", ".tmp", ".log")


def release_files():
    files = []
    for path in sorted(ROOT.rglob("*")):
        relative = path.relative_to(ROOT)
        if any(part in SKIP_DIRS for part in relative.parts) or not path.is_file():
            continue
        if path.name.endswith(SKIP_SUFFIXES):
            continue
        files.append(path)
    return files


def personal_patterns(extra=()):
    home = str(Path.home())
    words = {os.environ.get("USERNAME", ""), os.environ.get("USER", ""), os.environ.get("COMPUTERNAME", ""),
             Path(home).name}
    literal = {home, home.replace("\\", "/"), home.replace("\\", "\\\\")}
    patterns = [re.compile(re.escape(text), re.I) for text in literal if len(text) > 3]
    # Short names are matched as whole words so they do not hit inside hashes or other identifiers.
    patterns += [re.compile(r"(?<![0-9A-Za-z])" + re.escape(w) + r"(?![0-9A-Za-z])", re.I) for w in words if len(w) >= 3]
    patterns += [re.compile(re.escape(text), re.I) for text in extra if text]
    return patterns


def _texts(data):
    yield data.decode("utf-8", "ignore")
    yield data.decode("utf-16-le", "ignore")


def _exe_entries(path):
    """Decompressed contents of a PyInstaller exe, when PyInstaller is installed; else None."""
    try:
        import marshal
        import tempfile
        from PyInstaller.archive.readers import CArchiveReader, ZlibArchiveReader
    except ImportError:
        return None
    entries = []
    archive = CArchiveReader(str(path))
    for name in archive.toc:
        data = archive.extract(name)
        if data is None:
            continue
        if name.startswith("PYZ"):
            with tempfile.NamedTemporaryFile(delete=False, suffix=".pyz") as stream:
                stream.write(data)
            try:
                inner = ZlibArchiveReader(stream.name)
                for module in inner.toc:
                    code = inner.extract(module)
                    entries.append(("PYZ:" + module, code if isinstance(code, (bytes, bytearray)) else marshal.dumps(code)))
            finally:
                os.unlink(stream.name)
        else:
            entries.append((name, data))
    return entries


def scan(files, patterns):
    hits, notes = [], []
    for path in files:
        data = path.read_bytes()
        chunks = [(path.relative_to(ROOT).as_posix(), data)]
        if path.suffix.lower() == ".exe":
            inner = _exe_entries(path)
            if inner is None:
                notes.append(f"{path.name}: PyInstaller not installed, scanned without decompressing")
            else:
                chunks += [(f"{path.relative_to(ROOT).as_posix()}!{n}", d) for n, d in inner]
        for name, blob in chunks:
            for text in _texts(blob):
                for pattern in patterns:
                    if pattern.search(text):
                        hits.append({"file": name, "pattern": pattern.pattern})
                        break
    unique = {(h["file"], h["pattern"]): h for h in hits}
    return list(unique.values()), notes


def check_build():
    from agent_team import build_info
    receipt_path = ROOT / "plugins/multi-agent-bot/build-info.json"
    receipt = json.loads(receipt_path.read_text(encoding="utf-8"))
    exe = ROOT / "plugins/multi-agent-bot/bin/multi-agent-bot.exe"
    problems = []
    if hashlib.sha256(exe.read_bytes()).hexdigest() != receipt.get("exe_sha256"):
        problems.append("bin/multi-agent-bot.exe is not the exe recorded in build-info.json")
    from build_plugin import bin_sha256
    if bin_sha256(exe.parent) != receipt.get("bin_sha256"):
        problems.append("bin/ (exe + _internal) is not the build recorded in build-info.json")
    current = build_info.source_manifest(ROOT)
    if current["source_sha256"] != receipt.get("source_sha256"):
        changed = [p for p in sorted(set(current["files"]) | set(receipt["files"]))
                   if current["files"].get(p) != receipt["files"].get(p)]
        problems.append("sources changed since the exe was built: " + ", ".join(changed[:20]))
    return receipt, problems


def main():
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("--forbid", action="append", default=[], help="another string that must not appear")
    parser.add_argument("--output", type=Path, help="zip path (default dist/multi-agent-bot-<version>.zip)")
    options = parser.parse_args()
    receipt, problems = check_build()
    if problems:
        print("Rebuild first (python tools/build_plugin.py):\n- " + "\n- ".join(problems), file=sys.stderr)
        return 1
    files = release_files()
    hits, notes = scan(files, personal_patterns(options.forbid))
    for note in notes:
        print("note:", note, file=sys.stderr)
    if hits:
        print("Personal traces found; no zip written:", file=sys.stderr)
        for hit in hits[:50]:
            print(f"  {hit['file']}  ({hit['pattern']})", file=sys.stderr)
        return 1
    output = options.output or ROOT / "dist" / f"multi-agent-bot-{receipt['version']}.zip"
    output.parent.mkdir(parents=True, exist_ok=True)
    with zipfile.ZipFile(output, "w", zipfile.ZIP_DEFLATED) as archive:
        for path in files:
            archive.write(path, "multi-agent-bot/" + path.relative_to(ROOT).as_posix())
    print(json.dumps({"zip": str(output), "files": len(files), "version": receipt["version"],
                      "source_sha256": receipt["source_sha256"]}, indent=2))
    return 0


if __name__ == "__main__":
    sys.exit(main())
