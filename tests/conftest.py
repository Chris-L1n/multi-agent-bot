import sys
from pathlib import Path
import pytest

SOURCE = Path(__file__).resolve().parents[1] / "src"
sys.path.insert(0, str(SOURCE))


@pytest.fixture(autouse=True)
def isolated_host_data(tmp_path, monkeypatch):
    """No test may discover the developer's real accounts, history or job registry."""
    for key, name in [('AGENT_TEAM_HOME', 'team'), ('CODEX_HOME', 'codex'),
                      ('CLAUDE_CONFIG_DIR', 'claude'), ('AGENT_REVIEW_OWNED_SESSIONS', 'owned.json')]:
        monkeypatch.setenv(key, str(tmp_path / name))
    monkeypatch.delenv('CODEX_THREAD_ID', raising=False)
    monkeypatch.delenv('CLAUDE_SESSION_ID', raising=False)
    monkeypatch.delenv('CLAUDE_CODE_SESSION_ID', raising=False)
