"""Synthetic projects only; no host accounts or real conversation files."""
import json
import os
import subprocess
import sys
import threading
import time
from pathlib import Path

import pytest

from agent_team import config, history, jobs, runner, server, store


@pytest.fixture
def project(tmp_path, monkeypatch):
    root = tmp_path / 'project'
    root.mkdir()
    monkeypatch.setenv('AGENT_TEAM_HOME', str(tmp_path / 'home'))
    monkeypatch.setenv('CODEX_HOME', str(tmp_path / 'codex'))
    monkeypatch.setenv('CLAUDE_CONFIG_DIR', str(tmp_path / 'claude'))
    monkeypatch.delenv('CODEX_THREAD_ID', raising=False)
    monkeypatch.delenv('CLAUDE_SESSION_ID', raising=False)
    monkeypatch.setattr(server, '_NESTED', False)
    return root


def invoke(name, **args):
    reply = server.handle({'jsonrpc': '2.0', 'id': 1, 'method': 'tools/call',
                           'params': {'name': name, 'arguments': args}})['result']
    assert not reply.get('isError'), reply
    return json.loads(reply['content'][0]['text'])


def test_no_handoff_without_identity_or_when_bound_session_disappears(project, monkeypatch):
    desc = {'id': 'other', 'provider': 'codex', 'project': str(project)}
    monkeypatch.setattr(history, 'sessions', lambda p: [(desc, project / 'other.jsonl')])
    monkeypatch.setattr(history, 'session_messages', lambda *a: pytest.fail('wrong session read'))
    assert history.handoff(project) is None
    assert history.handoff(project, lead={'id': 'missing', 'provider': 'codex'}) is None
    assert history.handoff(project, lead={'id': 'other', 'provider': 'claude'}) is None


@pytest.mark.parametrize('ending', ['success', 'failure', 'cancel'])
def test_wait_reports_measured_changes_for_every_terminal(project, monkeypatch, ending):
    def execute(*args, **kwargs):
        (project / 'result.txt').write_text('measured change', encoding='utf-8')
        if ending == 'failure':
            raise RuntimeError('synthetic failure')
        if ending == 'cancel':
            raise runner.Stopped()
        return {'summary': 'ok', 'verification': 'synthetic', 'thread_id': 'own'}
    monkeypatch.setattr(runner, '_call', execute)
    monkeypatch.setattr(jobs, 'spawn', lambda p, j: runner.run_job(p, j))
    start = invoke('team_start', project=str(project), task='synthetic', review=False)
    reply = invoke('team_wait', project=str(project), job_id=start['job_id'], seconds=1)
    assert reply['status'] == {'success': 'awaiting_lead', 'failure': 'failed', 'cancel': 'cancelled'}[ending]
    assert reply['changes']['status'] == 'measured'
    assert reply['changes']['files'][0]['path'] == 'result.txt'
    assert reply['changes']['files'][0]['after_sha256']
    assert Path(reply['evidence'][0]['path']).is_file()


def test_spawn_failure_is_waitable_and_retryable(project, monkeypatch):
    monkeypatch.setattr(jobs, 'spawn', lambda *a: (_ for _ in ()).throw(OSError('synthetic launch failure')))
    first = invoke('team_start', project=str(project), task='t', review=False)
    reply = invoke('team_wait', project=str(project), job_id=first['job_id'], seconds=1)
    assert reply['status'] == 'failed' and reply['changes']['status'] == 'measured'
    assert invoke('team_start', project=str(project), task='retry')['job_id'] != first['job_id']


def test_start_and_revise_share_project_reservation(project, monkeypatch):
    monkeypatch.setattr(jobs, 'spawn', lambda *a: None)
    old = jobs.create(project, {'instructions': 'old'}, config.DEFAULT)
    old['status'] = 'failed'
    jobs.save(project, old)
    invoke('team_start', project=str(project), task='active')
    with pytest.raises(ValueError, match='still running'):
        server.team_revise({'project': str(project), 'job_id': old['id'], 'instructions': 'retry'})


@pytest.mark.parametrize('entry', ['start', 'mixed_start_revise'])
def test_atomic_start_across_processes(project, entry):
    old = jobs.create(project, {'instructions': 'retry'}, config.DEFAULT)
    old['status'] = 'failed'
    jobs.save(project, old)
    script = """import json,sys,time
from agent_team import jobs,server
jobs.spawn=lambda *a: time.sleep(.2)
try:
 if sys.argv[2] == 'start':
  result=server.team_start({'project':sys.argv[1], 'task':'race'})
 else:
  result=server.team_revise({'project':sys.argv[1], 'job_id':sys.argv[2], 'instructions':'retry'})
 print(json.dumps(result))
except ValueError as e:
 print(json.dumps({'busy':str(e)}))
time.sleep(2)  # Keep launch owner alive during competing checks.
"""
    env = dict(os.environ, PYTHONPATH=str(Path(__file__).resolve().parents[1] / 'src'))
    actions = ['start'] * 4 if entry == 'start' else [old['id'], 'start', old['id'], 'start']
    children = [subprocess.Popen([sys.executable, '-c', script, str(project), action], env=env,
                                stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True) for action in actions]
    outputs = []
    for child in children:
        out, err = child.communicate(timeout=30)
        assert child.returncode == 0, err
        outputs.append(json.loads(out))
    assert sum('job_id' in o for o in outputs) == 1, outputs
    assert sum('busy' in o for o in outputs) == 3, outputs


@pytest.mark.parametrize('provider', ['codex', 'claude'])
def test_steer_interrupts_and_resumes_same_round(project, monkeypatch, provider):
    from workbench import codex, claude_cli
    entered = threading.Event()
    resumed = []

    def execute(session, material, stop, publish):
        publish('session', {'id': session.get('id') or 'synthetic-thread'})
        if not session.get('resume'):
            entered.set()
            assert stop.wait(10), 'steering must interrupt, not wait for natural completion'
            raise RuntimeError('interrupted')
        resumed.append((dict(session), material))
        publish('message', 'adopting correction')
        (project / 'corrected.txt').write_text('blue', encoding='utf-8')
        return {'summary': 'blue', 'verification': 'synthetic', 'thread_id': session['id']}

    def codex_call(p, model, effort, prompt, schema, stop, **kw):
        return execute(kw['session'], prompt, stop, codex._publish)

    def claude_call(request, stop, system, material, schema, **kw):
        return execute(request['session'], json.dumps(material), stop, claude_cli._publish)

    monkeypatch.setattr(codex, 'run_schema', codex_call)
    monkeypatch.setattr(claude_cli, '_execute', claude_call)
    monkeypatch.setattr(jobs, 'spawn', lambda *a: None)
    start = invoke('team_start', project=str(project), task='red', review=False,
                   team={'worker': {'provider': provider, 'model': 'synthetic'}})
    thread = threading.Thread(target=runner.run_job, args=(project, start['job_id']))
    thread.start()
    try:
        assert entered.wait(10)
        queued = invoke('team_steer', project=str(project), job_id=start['job_id'], instructions='use blue')
        assert queued['instruction']['status'] == 'queued'
    finally:
        thread.join(15)
    assert not thread.is_alive()
    reply = invoke('team_wait', project=str(project), job_id=start['job_id'], seconds=1)
    assert reply['status'] == 'awaiting_lead' and reply['round'] == 1, reply
    assert reply['instructions'][0]['status'] == 'delivered'
    assert 'use blue' in resumed[0][1]
    assert resumed[0][0]['resume'] is True


def test_old_job_unknown_changes_and_cancel_rejects_steer(project):
    state = jobs.create(project, {'instructions': 'old'}, config.DEFAULT)
    state['status'] = 'cancelled'
    jobs.save(project, state)
    reply = invoke('team_wait', project=str(project), job_id=state['id'], seconds=1)
    assert reply['changes']['status'] == 'unknown'
    with pytest.raises(ValueError):
        server.team_steer({'project': str(project), 'job_id': state['id'], 'instructions': 'late'})


def test_binding_uses_native_identity_and_never_latest(project, monkeypatch):
    from test_agent_team import write_log
    home = Path(os.environ['CODEX_HOME']) / 'sessions'
    def conversation(name, text):
        return write_log(home / ('rollout-' + name + '.jsonl'), [
            {'type': 'session_meta', 'payload': {'id': name, 'cwd': str(project), 'source': 'cli'}},
            {'type': 'response_item', 'payload': {'type': 'message', 'role': 'user',
             'content': [{'type': 'input_text', 'text': text}]}}])
    first = conversation('host-id', 'real host')
    conversation('newer', 'other chat')
    monkeypatch.setenv('CODEX_THREAD_ID', 'newer')
    missing_identity, missing_status = history.bind(project)
    assert missing_identity is None and missing_status['status'] == 'unavailable'
    identity, status = history.bind(project, {'provider': 'codex', 'id': 'host-id'})
    assert identity == {'provider': 'codex', 'id': 'host-id'} and status['status'] == 'bound'
    assert history.handoff(project, lead=identity)['messages'][0]['text'] == 'real host'
    first.unlink()
    assert history.handoff(project, lead=identity) is None


def test_unknown_measurements_are_not_empty_success(project, monkeypatch):
    from agent_team import evidence
    (project / 'large.bin').write_bytes(b'12345')
    monkeypatch.setattr(evidence, 'FILE_BYTES', 4)
    before = evidence.snapshot(project)
    report = evidence.measure(project, before)
    assert report['status'] == 'partial' and report['unknown']
    assert report['files'][0]['change'] == 'unknown'


def test_measurement_failure_cannot_reuse_previous_round_success(project, monkeypatch):
    from agent_team import evidence
    state = jobs.create(project, {'instructions': 't'}, config.DEFAULT)
    store.write_json(jobs.job_dir(project, state['id']) / 'baseline.json', evidence.snapshot(project))
    state.update(status='failed', changes={'status': 'measured', 'files': []})
    monkeypatch.setattr(evidence, 'snapshot', lambda *a: (_ for _ in ()).throw(OSError('unreadable')))
    evidence.finalize(project, state)
    assert state['changes']['status'] == 'unknown' and 'unreadable' in state['evidence_error']


def test_artifact_limits_and_persistence_after_finish(project, monkeypatch):
    from agent_team import evidence
    state = jobs.create(project, {'instructions': 'synthetic'}, config.DEFAULT)
    state['status'] = 'awaiting_lead'
    jobs.save(project, state)
    receipt = evidence.put(project, state['id'], 'test-output.txt', '3 passed')
    with pytest.raises(ValueError):
        evidence.put(project, state['id'], '../outside.txt', 'no')
    monkeypatch.setattr(evidence, 'ARTIFACT_BYTES', 2)
    with pytest.raises(ValueError):
        evidence.put(project, state['id'], 'oversize.txt', '123')
    invoke('team_finish', project=str(project), job_id=state['id'])
    listed = invoke('team_evidence', project=str(project), job_id=state['id'])
    assert Path(listed['artifacts'][0]['path']).read_text() == '3 passed'
    assert listed['artifacts'][0]['uri'] == receipt['uri']


def test_screenshot_survives_real_browser_close_and_finish(project):
    from agent_team import browser
    if not browser.find_browser():
        pytest.skip('Edge/Chrome is not installed')
    (project / 'index.html').write_text('<h1>Synthetic evidence</h1>', encoding='utf-8')
    state = jobs.create(project, {'instructions': 'page'}, config.DEFAULT)
    state['status'] = 'awaiting_lead'
    jobs.save(project, state)
    session = browser._Session(project, state['id'])
    try:
        session.run('browser_open', {'target': 'index.html'})
        shot = session.run('browser_screenshot', {})
    finally:
        if session.browser:
            session.browser.close()
    invoke('team_finish', project=str(project), job_id=state['id'])
    assert Path(shot['path']).read_bytes().startswith(b'\xff\xd8')
    assert invoke('team_evidence', project=str(project), job_id=state['id'])['artifacts']


def test_cancel_before_worker_and_register_failure_return_results(project, monkeypatch):
    monkeypatch.setattr(jobs, 'spawn', lambda *a: None)
    start = invoke('team_start', project=str(project), task='early', review=False)
    invoke('team_steer', project=str(project), job_id=start['job_id'], instructions='queued before cancel')
    invoke('team_cancel', project=str(project), job_id=start['job_id'])
    result = invoke('team_wait', project=str(project), job_id=start['job_id'], seconds=1)
    assert result['status'] == 'cancelled' and result['changes']['status'] == 'measured'
    assert result['instructions'][0]['status'] == 'cancelled'
    start = invoke('team_start', project=str(project), task='register failure', review=False)
    monkeypatch.setattr(jobs, 'register_runner', lambda: (_ for _ in ()).throw(OSError('register failure')))
    runner.run_job(project, start['job_id'])
    result = invoke('team_wait', project=str(project), job_id=start['job_id'], seconds=1)
    assert result['status'] == 'failed' and result['changes']['status'] == 'measured'
