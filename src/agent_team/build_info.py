"""Content-addressed release identity, verifiable without Git."""
import hashlib
import json
import sys
from pathlib import Path

FORMAT_VERSION = 2


def source_manifest(root):
    root = Path(root).resolve()
    paths = set()
    for directory in ('src', 'tests', 'tools'):
        paths.update((root / directory).rglob('*.py'))
    paths.update((root / 'plugins/multi-agent-bot/skills').rglob('*.md'))
    for name in ('README.md', 'AGENTS.md', 'plugins/multi-agent-bot/.claude-plugin/plugin.json',
                 'plugins/multi-agent-bot/.codex-plugin/plugin.json', 'plugins/multi-agent-bot/.mcp.json',
                 'plugins/multi-agent-bot/codex.mcp.json', '.agents/plugins/marketplace.json',
                 '.claude-plugin/marketplace.json', 'docs/release-smoke.md'):
        paths.add(root / name)
    # Every selected input is source, Markdown or JSON. Normalize only the CRLF pair:
    # encoding, BOM, standalone CR, whitespace and the presence of a final newline matter.
    files = {p.relative_to(root).as_posix(): hashlib.sha256(p.read_bytes().replace(b'\r\n', b'\n')).hexdigest()
             for p in sorted(paths) if p.is_file()}
    index = {'format_version': FORMAT_VERSION, 'files': files}
    digest = hashlib.sha256(json.dumps(index, sort_keys=True, separators=(',', ':')).encode('utf-8')).hexdigest()
    from . import VERSION
    return {'version': VERSION, 'algorithm': 'sha256', **index, 'source_sha256': digest,
            'normalization': 'All selected text files: CRLF to LF; preserve every other byte.',
            'scope': 'src/tests/tools Python, skills, manifests, README, AGENTS and release-smoke guide',
            'spawn_flags': 'CREATE_NEW_PROCESS_GROUP | CREATE_NO_WINDOW'}


def current():
    if getattr(sys, 'frozen', False):
        return json.loads((Path(__file__).parent / '_build_info.json').read_text(encoding='utf-8'))
    return source_manifest(Path(__file__).resolve().parents[2])


def verify(root):
    expected, actual = current(), source_manifest(root)
    files = expected['files']
    differences = [p for p in sorted(set(files) | set(actual['files'])) if files.get(p) != actual['files'].get(p)]
    return {'matches': not differences and expected['source_sha256'] == actual['source_sha256'],
            'format_version': actual['format_version'], 'expected': expected['source_sha256'],
            'actual': actual['source_sha256'], 'different_files': differences}
