"""Host identity and process/round transitions, using isolated synthetic data."""
import json
import os
import re
from pathlib import Path

import pytest

from agent_team import config, history, jobs, runner, server, timeline


@pytest.mark.parametrize('provider', ['codex', 'claude'])
def test_exact_lookup_does_not_open_other_project_chats(tmp_path, monkeypatch, provider):
    project = tmp_path / 'project'
    project.mkdir()
    if provider == 'codex':
        folder = Path(os.environ['CODEX_HOME']) / 'sessions'
        def conversation(key):
            return folder / f'rollout-{key}.jsonl', [
                {'type': 'session_meta', 'payload': {'id': key, 'cwd': str(project), 'source': 'cli'}},
                {'type': 'response_item', 'payload': {'type': 'message', 'role': 'user',
                                                      'content': [{'type': 'input_text', 'text': key}]}}]
    else:
        folder = Path(os.environ['CLAUDE_CONFIG_DIR']) / 'projects' / re.sub('[^A-Za-z0-9-]', '-', str(project))
        def conversation(key):
            return folder / f'{key}.jsonl', [{'type': 'user', 'sessionId': key, 'cwd': str(project),
                                              'message': {'role': 'user', 'content': key}}]
    folder.mkdir(parents=True)
    for key in ('wanted', 'unrelated'):
        path, rows = conversation(key)
        path.write_text('\n'.join(map(json.dumps, rows)) + '\n', encoding='utf-8')
    original = history.pc._rows
    def guarded(path, *args, **kwargs):
        assert 'unrelated' not in path.name, 'unrelated transcript was opened'
        return original(path, *args, **kwargs)
    monkeypatch.setattr(history.pc, '_rows', guarded)
    identity, handoff = history.bind(project, {'provider': provider, 'id': 'wanted'})
    assert handoff['status'] == 'bound'
    assert history.handoff(project, lead=identity)['messages'][0]['text'] == 'wanted'


def test_codex_mcp_per_call_thread_id_selects_actual_chat(tmp_path, monkeypatch):
    monkeypatch.setattr(server, '_NESTED', False)
    monkeypatch.setattr(jobs, 'spawn', lambda *args: None)
    seen = []
    def bind(project, lead):
        seen.append(lead)
        return lead, {'status': 'bound'}
    monkeypatch.setattr(history, 'bind', bind)
    tool = {'name': 'team_start', 'arguments': {'project': str(tmp_path), 'task': 'synthetic'},
            '_meta': {'threadId': 'actual-thread'}}
    result = server.handle({'id': 1, 'method': 'tools/call', 'params': tool})['result']
    assert not result.get('isError') and seen == [{'provider': 'codex', 'id': 'actual-thread'}]


def test_instruction_received_while_revision_is_queued_gets_new_round(tmp_path, monkeypatch):
    monkeypatch.setattr(jobs, 'spawn', lambda *_: None)
    state = jobs.create(tmp_path, {'instructions': 'synthetic', 'mode': 'work'}, config.DEFAULT)
    state.update(status='failed', round=1)
    jobs.save(tmp_path, state)
    (jobs.job_dir(tmp_path, state['id']) / 'role-closed').write_text('worker', encoding='utf-8')
    args = {'project': str(tmp_path), 'job_id': state['id']}
    server.team_revise({**args, 'instructions': 'fix'})
    assert server.team_steer({**args, 'instructions': 'also verify'})['instruction']['round'] == 2


def test_claude_uses_per_call_id_after_clear(tmp_path, monkeypatch):
    monkeypatch.setenv('CLAUDE_CODE_SESSION_ID', 'before-clear')
    monkeypatch.setenv('CODEX_THREAD_ID', 'inherited-from-parent')
    desc = {'provider': 'claude', 'id': 'catalog', 'native_id': 'after-clear'}
    monkeypatch.setattr(history, 'bound_session', lambda project, lead: (desc, tmp_path / 'synthetic.jsonl'))
    identity, handoff = history.bind(tmp_path)
    assert identity is None
    assert handoff['status'] == 'unavailable' and 'current' in handoff['reason'].lower()
    identity, handoff = history.bind(tmp_path, {'provider': 'claude', 'id': 'after-clear'})
    assert identity['id'] == 'after-clear' and handoff['status'] == 'bound'


@pytest.mark.parametrize('key', ['CLAUDE_CODE_SESSION_ID', 'CODEX_THREAD_ID'])
def test_mcp_without_per_call_identity_never_reads_chat_from_launch_environment(tmp_path, monkeypatch, key):
    monkeypatch.setenv(key, 'startup-id')
    monkeypatch.setattr(server, '_NESTED', False)
    monkeypatch.setattr(jobs, 'spawn', lambda *args: None)
    monkeypatch.setattr(history, 'bound_session', lambda *args: pytest.fail('startup-only binding read history'))
    call = {'name': 'team_start', 'arguments': {'project': str(tmp_path), 'task': 'synthetic'}}
    response = server.handle({'id': 1, 'method': 'tools/call', 'params': call})['result']
    assert not response.get('isError')
    handoff = json.loads(response['content'][0]['text'])['handoff']
    assert handoff['status'] == 'unavailable' and 'current' in handoff['reason'].lower()


def test_finish_only_reads_the_exact_currently_bound_file(tmp_path, monkeypatch):
    original = tmp_path / 'stale.jsonl'
    original.write_text('{}', encoding='utf-8')
    monkeypatch.setattr(history, 'sessions', lambda project: [])
    monkeypatch.setattr(history, '_claude_messages', lambda *a, **kw: pytest.fail('opened stale path'))
    state = {'lead': {'provider': 'claude', 'id': 'old', 'path': str(original)}}
    assert timeline._lead_rows(tmp_path, state) == []


def test_abandoned_initial_reservation_is_waitable_and_releases_project(tmp_path, monkeypatch):
    saved = jobs.create(tmp_path, {'instructions': 'test'}, config.DEFAULT)
    assert saved['launch_owner'] == os.getpid()
    monkeypatch.setattr(jobs, 'alive', lambda pid: False)
    reported = server.team_wait({'project': str(tmp_path), 'job_id': saved['id'], 'seconds': 1})
    assert reported['status'] == 'failed' and reported['changes']['status'] == 'unknown'
    jobs.assert_idle(tmp_path)


def test_relaunch_failure_reports_its_actual_status(tmp_path, monkeypatch):
    def fail(*_):
        raise OSError('synthetic spawn failure')
    monkeypatch.setattr(jobs, 'spawn', fail)
    args = {'project': str(tmp_path), 'task': 'synthetic', 'review': False}
    started = server.team_start(args)
    revised = server.team_revise({'project': str(tmp_path), 'job_id': started['job_id'],
                                  'instructions': 'retry'})
    assert revised['status'] == 'failed'
    final = server.team_wait({'project': str(tmp_path), 'job_id': started['job_id'], 'seconds': 1})
    assert final['status'] == 'failed' and 'synthetic spawn failure' in final['error']


@pytest.mark.parametrize('ending', ['failure', 'cancel'])
def test_partial_revision_has_stable_round_and_cumulative_changes(tmp_path, monkeypatch, ending):
    project = tmp_path / 'synthetic-project'
    project.mkdir()
    runs = []
    def role(project, *args, **kwargs):
        runs.append(None)
        if len(runs) == 1:
            (Path(project) / 'first.txt').write_text('success', encoding='utf-8')
            return {'summary': 'complete', 'verification': 'test'}
        (Path(project) / 'second.txt').write_text('partial', encoding='utf-8')
        if ending == 'cancel':
            raise runner.Stopped()
        raise RuntimeError('synthetic failed call')
    monkeypatch.setattr(runner, '_call', role)
    monkeypatch.setattr(jobs, 'spawn', runner.run_job)
    start = server.team_start({'project': str(project), 'task': 'synthetic', 'review': False})
    key = {'project': str(project), 'job_id': start['job_id']}
    server.team_revise({**key, 'instructions': 'second round'})
    (project / 'afterwards.txt').write_text('after job', encoding='utf-8')
    report = server.team_wait({**key, 'seconds': 1})
    assert report['status'] == ('failed' if ending == 'failure' else 'cancelled')
    assert {f['path'] for f in report['changes']['files']} == {'first.txt', 'second.txt'}
    assert {f['path'] for f in report['result']['changed_files']} == {'second.txt'}


@pytest.mark.parametrize('status', ['awaiting_lead', 'failed', 'cancelled', 'finished'])
def test_cancel_after_terminal_reports_no_request_and_preserves_marker(tmp_path, status, monkeypatch):
    monkeypatch.setattr(server, '_NESTED', False)
    state = jobs.create(tmp_path, {'instructions': 'synthetic'}, config.DEFAULT)
    state['status'] = status
    jobs.save(tmp_path, state)
    marker = jobs.job_dir(tmp_path, state['id']) / 'cancel'
    if status == 'cancelled':
        marker.write_text('earlier request', encoding='utf-8')
    call = {'name': 'team_cancel', 'arguments': {'project': str(tmp_path), 'job_id': state['id']}}
    result = server.handle({'id': 1, 'method': 'tools/call', 'params': call})['result']
    assert not result.get('isError')
    response = json.loads(result['content'][0]['text'])
    assert response['status'] == status and response['already_terminal'] and not response['requested']
    if status == 'cancelled':
        assert marker.read_text(encoding='utf-8') == 'earlier request'
    else:
        assert not marker.exists()


def test_active_cancel_is_requested_and_returns_measured_changes(tmp_path, monkeypatch):
    monkeypatch.setattr(jobs, 'spawn', lambda *_: None)
    start = server.team_start({'project': str(tmp_path), 'task': 'synthetic', 'review': False})
    (tmp_path / 'partial.txt').write_text('partial change', encoding='utf-8')
    key = {'project': str(tmp_path), 'job_id': start['job_id']}
    response = server.team_cancel(key)
    assert response['requested'] and not response['already_terminal']
    result = server.team_wait({**key, 'seconds': 1})
    assert result['status'] == 'cancelled' and result['changes']['status'] == 'measured'
    assert [row['path'] for row in result['changes']['files']] == ['partial.txt']


def test_claude_print_mode_handoff_during_first_mcp_tool_call(tmp_path):
    project = tmp_path / 'fresh-project'
    project.mkdir()
    session_id = '241462cb-6552-46b7-a4d9-bebfb594e2ac'
    bucket = re.sub('[^A-Za-z0-9-]', '-', str(project))
    path = Path(os.environ['CLAUDE_CONFIG_DIR']) / 'projects' / bucket / f'{session_id}.jsonl'
    path.parent.mkdir(parents=True)
    meta = {'sessionId': session_id, 'cwd': str(project), 'isSidechain': False}
    rows = [{'type': 'session-owner', 'sessionId': session_id},
            {**meta, 'type': 'user', 'turnOrigin': 'sdk',
             'message': {'role': 'user', 'content': 'Synthetic user marker at startup'}},
            {**meta, 'type': 'user', 'turnOrigin': 'task_notification',
             'message': {'role': 'user', 'content': 'Exclude this synthetic notification'}},
            {**meta, 'type': 'assistant', 'message': {'role': 'assistant', 'content': [
                {'type': 'tool_use', 'name': 'team_start', 'input': {}}]}}]
    path.write_text('\n'.join(map(json.dumps, rows)) + '\n', encoding='utf-8')
    identity, status = history.bind(project, {'provider': 'claude', 'id': session_id})
    assert status['status'] == 'bound'
    data = history.handoff(project, lead=identity)
    assert [m['text'] for m in data['messages'] if m['speaker'] == 'user'] == ['Synthetic user marker at startup']
