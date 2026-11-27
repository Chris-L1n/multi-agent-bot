import json
import runpy
from pathlib import Path

import pytest


smoke = runpy.run_path(str(Path(__file__).resolve().parents[1] / 'tools' / 'host_result_smoke.py'))


def fixture(tmp_path, host):
    rows, events = [], []
    for ending, status in smoke['STATUSES'].items():
        project = tmp_path / ending
        project.mkdir()
        job = 'smoke-' + ending
        folder = project / '.workbench' / 'jobs' / job / 'evidence'
        folder.mkdir(parents=True)
        evidence = []
        for name in ('result.json', 'changes.json', 'changes.diff'):
            path = folder / name
            path.touch()
            evidence.append({'name': name, 'path': str(path)})
        paths = [] if ending == 'failure' else ['note.txt']
        rows.append({'case': ending, 'job_id': job, 'project': str(project), 'paths': paths})
        body = {'job_id': job, 'status': status, 'changes': {'status': 'measured',
                'files': [{'path': p} for p in paths]}, 'evidence': evidence}
        args = {'job_id': job, 'project': str(project)}
        content = [{'type': 'text', 'text': json.dumps(body)}]
        if host == 'codex':
            events.append({'type': 'item.completed', 'item': {'type': 'mcp_tool_call', 'server': 'release_team',
                           'tool': 'team_wait', 'arguments': args, 'status': 'completed', 'result': {'content': content}}})
        else:
            events.append({'type': 'assistant', 'message': {'content': [{'type': 'tool_use', 'id': job,
                           'name': 'mcp__release_team__team_wait', 'input': args}]}})
            events.append({'type': 'user', 'message': {'content': [{'type': 'tool_result', 'tool_use_id': job,
                           'content': content}]}})
    return rows, events


@pytest.mark.parametrize('host', ['codex', 'claude'])
def test_real_tool_results_required(tmp_path, host):
    rows, events = fixture(tmp_path, host)
    verify = smoke['verify']
    assert len(verify(host, rows, events)) == 3
    with pytest.raises(ValueError):
        verify(host, rows, events[:-1] + [{'type': 'result', 'result': 'all passed'}])
    if host == 'codex':
        events[0]['item']['result']['isError'] = True
    else:
        events[1]['message']['content'][0]['is_error'] = True
    with pytest.raises(ValueError):
        verify(host, rows, events)


def test_claude_wrong_tool_call_id_is_rejected(tmp_path):
    rows, events = fixture(tmp_path, 'claude')
    events[-1]['message']['content'][0]['tool_use_id'] = 'unrelated'
    with pytest.raises(ValueError):
        smoke['verify']('claude', rows, events)


def test_cross_project_result_rejected(tmp_path):
    rows, events = fixture(tmp_path, 'codex')
    events[0]['item']['arguments']['project'] = rows[1]['project']
    with pytest.raises(ValueError):
        smoke['verify']('codex', rows, events)


@pytest.mark.parametrize('omit', [None, 'team_start', 'team_cancel', 'write_diff'])
def test_exercise_must_prove_start_and_cancel_after_write(tmp_path, omit):
    specs = smoke['make_fixtures'](tmp_path / 'exercise', 'gpt-6-astra')
    rows, waits = fixture(tmp_path, 'codex')
    calls = []
    for row, wait in zip(rows, waits):
        case, job = row['case'], row['job_id']
        args = specs[case]
        project = Path(args['project'])
        (project / 'note.txt').write_text(smoke['NOTES'][case], encoding='utf-8')
        current_job = Path(row['project']) / '.workbench' / 'jobs' / job
        folder = project / '.workbench' / 'jobs' / job
        folder.parent.mkdir(parents=True)
        current_job.rename(folder)
        body = json.loads(wait['item']['result']['content'][0]['text'])
        for item in body['evidence']:
            item['path'] = str(folder / 'evidence' / item['name'])
        selection = {'project': str(project), 'job_id': job}
        if case != 'cancel' or omit != 'team_start':
            calls.append(('team_start', args, {'status': 'queued', 'job_id': job}))
        if case == 'cancel':
            if omit != 'write_diff':
                calls.append(('team_diff', selection, {'job_id': job, 'files': [{'path': 'note.txt', 'change': 'modified'}]}))
            if omit != 'team_cancel':
                calls.append(('team_cancel', selection, {'status': 'working', 'job_id': job}))
        calls.append(('team_wait', selection, body))
    if omit is None:
        assert len(smoke['exercise_results'](specs, calls)) == 3
    else:
        with pytest.raises(ValueError):
            smoke['exercise_results'](specs, calls)


def test_exercise_refuses_existing_directory(tmp_path):
    with pytest.raises(FileExistsError):
        smoke['make_fixtures'](tmp_path, 'any')


def test_retry_only_projects_with_no_start_receipt_and_no_job_directory(tmp_path):
    specs = smoke['make_fixtures'](tmp_path / 'fixture', 'any')
    calls = [('team_start', specs['success'], {'job_id': 'smoke-success', 'status': 'queued'})]
    (Path(specs['failure']['project']) / '.workbench/jobs/inflight').mkdir(parents=True)
    assert list(smoke['unstarted'](specs, calls)) == ['cancel']


def test_only_fresh_exercise_root_gets_workspace_write(tmp_path):
    owned = tmp_path / 'exercise' / 'owned-sessions.json'
    for file, root, sandbox in ((None, tmp_path, 'read-only'), (owned, owned.parent, 'workspace-write')):
        cmd = smoke['host_command']('codex', 'codex', tmp_path / 'fixture.exe', tmp_path, ('team_wait',), file)
        assert cmd[cmd.index('-s') + 1] == sandbox
        assert cmd[cmd.index('-C') + 1] == str(root)


def test_native_receipts_reject_host_shell_execution():
    event = {'type': 'item.completed', 'item': {'type': 'command_execution'}}
    with pytest.raises(ValueError):
        list(smoke['native_calls']('codex', [event], ('team_start',)))


def test_claude_discovery_and_identical_replay_are_not_extra_receipts(tmp_path):
    rows, events = fixture(tmp_path, 'claude')
    discover = {'type': 'assistant', 'message': {'content': [
        {'type': 'tool_use', 'name': 'ToolSearch', 'id': 'discovery', 'input': {'query': 'team_wait'}}]}}
    discovered = {'type': 'user', 'message': {'content': [
        {'type': 'tool_result', 'tool_use_id': 'discovery', 'content': 'tool listed'}]}}
    replay = [discover, discovered, events[0], events[0], events[1], events[0], events[1], *events[2:]]
    assert len(smoke['verify']('claude', rows, replay)) == 3
    with pytest.raises(ValueError):
        smoke['verify']('claude', rows, [discover, discovered])


def test_claude_forbids_unrelated_tool_and_conflicting_replay(tmp_path):
    rows, events = fixture(tmp_path, 'claude')
    diff = {'type': 'assistant', 'message': {'content': [
        {'type': 'tool_use', 'name': 'mcp__release_team__team_wait', 'id': 'smoke-success',
         'input': {'project': 'wrong'}}]}}
    with pytest.raises(ValueError):
        smoke['verify']('claude', rows, [events[0], diff, *events[1:]])
    diff['message']['content'][0]['name'] = 'Bash'
    with pytest.raises(ValueError):
        smoke['verify']('claude', rows, [diff, *events])
