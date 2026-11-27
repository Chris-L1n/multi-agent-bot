"""Synthetic process smoke; never calls a real model, account, history, or installed plugin.

python tools/release_smoke.py synthetic --output docs/release-process-results.json
The real-host release gate is documented in docs/release-smoke.md.
"""
import argparse
import json
import os
from pathlib import Path
import subprocess
import sys
import tempfile
import time
import uuid

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / 'src'))


def client(provider, args):
    """A real child process emitting synthetic official-CLI-shaped events."""
    raw = sys.stdin.read()
    material = json.loads(raw.split('Input (JSON):\n', 1)[-1])
    project = Path.cwd()
    def arg(name, default=None):
        return args[args.index(name) + 1] if name in args else default
    resume = 'resume' in args or '--resume' in args
    sid = (arg('resume') if provider == 'codex' else arg('--resume') or arg('--session-id')) or 'synthetic-codex'
    def emit(row):
        print(json.dumps(row), flush=True)
    calls = project / '.workbench' / 'client-calls.jsonl'
    with calls.open('a', encoding='utf-8') as stream:
        stream.write(json.dumps({'pid': os.getpid(), 'provider': provider, 'session': sid, 'resume': resume,
                                 'live_instructions': material.get('live_instructions', []), 'args': args}) + '\n')
    if provider == 'codex':
        emit({'type': 'thread.started', 'thread_id': sid, 'model': 'synthetic-model'})
        emit({'type': 'turn.started'})
    else:
        emit({'type': 'system', 'subtype': 'init', 'session_id': sid})
        emit({'type': 'assistant', 'message': {'model': 'synthetic-model',
              'content': [{'type': 'text', 'text': 'synthetic process received prompt'}]}})
    ending = material['task']
    (project / 'result.txt').write_text('blue' if material.get('live_instructions') else 'red', encoding='utf-8')
    (project / '.workbench' / 'client-entered').write_text('ready', encoding='utf-8')
    if ending in ('cancel', 'steer') and not resume:
        time.sleep(45)  # Runner must interrupt; never wait for this natural finish.
    if ending == 'failure':
        return 7
    payload = {'summary': 'synthetic child completed', 'verification': 'result.txt written by real child process',
               'open_issues': [], 'rebuttals': []}
    if provider == 'codex':
        emit({'type': 'item.completed', 'item': {'type': 'agent_message', 'text': json.dumps(payload)}})
        emit({'type': 'turn.completed'})
    else:
        emit({'type': 'result', 'subtype': 'success', 'is_error': False, 'session_id': sid,
              'structured_output': payload})
    return 0


def synthetic_runner(project, job_id):
    from agent_team import runner
    from workbench import codex, claude_cli
    # Only these synthetic adapters replace discovery/auth. Production CLI construction,
    # JSON streams, cancellation, resume, job state, file measurement and wait remain real.
    codex.executable = lambda _: 'synthetic-codex'
    claude_cli.claude_install.find_cli = lambda: 'synthetic-claude'
    claude_cli.claude_install.cli_status = lambda *a, **k: {'logged_in': True}
    original = subprocess.Popen
    def launch(args, **kw):
        if args[0] in ('synthetic-codex', 'synthetic-claude'):
            provider = args[0].split('-')[1]
            kw['cwd'] = project
            args = [sys.executable, str(Path(__file__).resolve()), 'client', provider, *args[1:]]
        return original(args, **kw)
    subprocess.Popen = launch
    runner.run_job(project, job_id)


def case(project, provider, ending):
    from agent_team import jobs, server
    # This is a synthetic harness, not a nested production team. No real client is reachable.
    server._NESTED = False
    jobs._command = lambda: [sys.executable, str(Path(__file__).resolve())]
    def call(name, **args):
        response = server.handle({'id': 1, 'method': 'tools/call', 'params': {'name': name,
                                 'arguments': {'project': str(project), **args}}})['result']
        if response.get('isError'):
            raise AssertionError(response)
        return json.loads(response['content'][0]['text'])
    start = call('team_start', task=ending, review=False,
                 team={'worker': {'provider': provider, 'model': 'synthetic-model'}})
    job_id = start['job_id']
    if ending in ('cancel', 'steer'):
        deadline = time.monotonic() + 20
        while not (project / '.workbench' / 'client-entered').exists():
            if time.monotonic() > deadline:
                raise AssertionError('synthetic child did not start')
            time.sleep(.1)
        if ending == 'cancel':
            call('team_cancel', job_id=job_id)
        else:
            response = call('team_steer', job_id=job_id, instructions='use blue')
            assert response['instruction']['status'] == 'queued'
    deadline = time.monotonic() + 25
    while True:
        result = call('team_wait', job_id=job_id, seconds=1)
        if result['status'] not in jobs.ACTIVE:
            break
        if time.monotonic() > deadline:
            call('team_cancel', job_id=job_id)
            raise AssertionError('smoke deadline exceeded')
    expected = {'success': 'awaiting_lead', 'steer': 'awaiting_lead', 'failure': 'failed', 'cancel': 'cancelled'}[ending]
    assert result['status'] == expected, result
    assert result['changes']['status'] == 'measured', result
    assert result['changes']['files'][0]['path'] == 'result.txt', result
    assert all(Path(item['path']).exists() for item in result['evidence'])
    calls = [json.loads(line) for line in (project / '.workbench' / 'client-calls.jsonl').read_text().splitlines()]
    if ending == 'steer':
        assert result['round'] == 1 and result['instructions'][0]['status'] == 'delivered', result
        assert len(calls) == 2 and calls[1]['resume'] and calls[0]['session'] == calls[1]['session'], calls
        assert (project / 'result.txt').read_text() == 'blue'
    return {'provider': provider, 'case': ending, 'status': result['status'], 'round': result['round'],
            'changes': result['changes'], 'instructions': result['instructions'], 'child_calls': len(calls),
            'same_session': len({c['session'] for c in calls}) == 1,
            'level': 'real runner and synthetic CLI processes; normal MCP tool dispatch; no real host/model'}


def main():
    if sys.argv[1] == 'client':
        return client(sys.argv[2], sys.argv[3:])
    if sys.argv[1] == 'run-job':
        synthetic_runner(sys.argv[2], sys.argv[3])
        return 0
    parser = argparse.ArgumentParser()
    parser.add_argument('mode', choices=['synthetic'])
    parser.add_argument('--output', required=True)
    args = parser.parse_args()
    rows = []
    with tempfile.TemporaryDirectory(prefix='at-smoke-') as temporary:
        base = Path(temporary)
        for key, name in [('CODEX_HOME', 'codex'), ('CLAUDE_CONFIG_DIR', 'claude'),
                          ('AGENT_TEAM_HOME', 'home'), ('AGENT_REVIEW_OWNED_SESSIONS', 'owned.json')]:
            os.environ[key] = str(base / name)
        for key in ('CODEX_THREAD_ID', 'CLAUDE_SESSION_ID'):
            os.environ.pop(key, None)
        for provider in ('codex', 'claude'):
            for ending in ('success', 'failure', 'cancel', 'steer'):
                project = base / (provider + '-' + ending)
                project.mkdir()
                rows.append(case(project, provider, ending))
                print(provider, ending, rows[-1]['status'], flush=True)
    report = {'cases': rows, 'passed': len(rows), 'real_host_tested': False,
              'command': 'python tools/release_smoke.py synthetic --output ' + args.output}
    Path(args.output).write_text(json.dumps(report, ensure_ascii=False, indent=2) + '\n', encoding='utf-8')
    return 0


if __name__ == '__main__':
    sys.exit(main())
