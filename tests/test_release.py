import json
import os
from pathlib import Path
import subprocess
import sys

from agent_team import VERSION, build_info, jobs

ROOT = Path(__file__).resolve().parents[1]


def test_real_process_smoke_with_synthetic_clients(tmp_path):
    output = tmp_path / 'results.json'
    proc = subprocess.run([sys.executable, str(ROOT / 'tools/release_smoke.py'), 'synthetic', '--output', str(output)],
                          cwd=ROOT, capture_output=True, text=True, timeout=120)
    assert proc.returncode == 0, proc.stdout + proc.stderr
    result = json.loads(output.read_text(encoding='utf-8'))
    assert result['passed'] == 8 and result['real_host_tested'] is False
    assert {row['provider'] for row in result['cases']} == {'claude', 'codex'}


def test_fingerprint_detects_source_change_without_git(tmp_path):
    (tmp_path / 'src').mkdir()
    code = tmp_path / 'src' / 'a.py'
    code.write_text('a=1\n', encoding='utf-8')
    before = build_info.source_manifest(tmp_path)
    code.write_text('a=2\n', encoding='utf-8')
    assert before['source_sha256'] != build_info.source_manifest(tmp_path)['source_sha256']
    assert not (tmp_path / '.git').exists()


def test_verify_accepts_windows_checkouts_and_detects_file_set_changes(tmp_path, monkeypatch):
    texts = {'src/task.py': b'x = 1\ny = 2\n', 'README.md': b'agent\nteam\n',
             'plugins/multi-agent-bot/codex.mcp.json': b'{\n}\n'}
    for name, content in texts.items():
        path = tmp_path / name
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_bytes(content)
    reference = build_info.source_manifest(tmp_path)
    monkeypatch.setattr(build_info, 'current', lambda: reference)
    for name, content in texts.items():
        (tmp_path / name).write_bytes(content.replace(b'\n', b'\r\n'))
    result = build_info.verify(tmp_path)
    assert result['matches'] and result['expected'] == result['actual']
    assert reference['format_version'] == 2
    for variant in (b'x = 1\ry = 2\n', b'x = 2\ny = 2\n', b'x = 1\ny = 2',
                    b'\xef\xbb\xbfx = 1\ny = 2\n'):
        (tmp_path / 'src/task.py').write_bytes(variant)
        assert build_info.verify(tmp_path)['different_files'] == ['src/task.py']
    (tmp_path / 'src/task.py').write_bytes(texts['src/task.py'])
    (tmp_path / 'src/new.py').write_bytes(b'')
    (tmp_path / 'README.md').unlink()
    assert build_info.verify(tmp_path)['different_files'] == ['README.md', 'src/new.py']


def test_release_versions_agree():
    for name in ('.claude-plugin', '.codex-plugin'):
        assert json.loads((ROOT / 'plugins/multi-agent-bot' / name / 'plugin.json').read_text(encoding='utf-8'))['version'] == VERSION
    config = json.loads((ROOT / 'plugins/multi-agent-bot/codex.mcp.json').read_text())
    assert VERSION in config['mcpServers']['team']['args'][2]


def test_spawn_preserves_hidden_window_flags(tmp_path, monkeypatch):
    if os.name != 'nt':
        return
    from agent_team import config
    state = jobs.create(tmp_path, {'instructions': 'flags'}, config.DEFAULT)
    seen = []
    class Proc:
        pid = 1234567
    def popen(args, **kwargs):
        seen.append(kwargs['creationflags'])
        return Proc()
    monkeypatch.setattr(jobs.subprocess, 'Popen', popen)
    jobs.spawn(tmp_path, state['id'])
    assert seen[0] & subprocess.CREATE_NEW_PROCESS_GROUP
    assert seen[0] & subprocess.CREATE_NO_WINDOW
    assert not seen[0] & subprocess.DETACHED_PROCESS
