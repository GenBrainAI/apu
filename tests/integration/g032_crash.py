#!/usr/bin/env python3
"""Real HTTP/APU CLI crash/reclaim fixture; deterministic model, no live model call.

The supported create_app lease_seconds option shortens leases to three wall-clock
seconds. No SQLite mutation, injected clock, or privileged process control is used.
Known-negative: the second core cannot claim before expiry; stale generation cannot
commit after reclaim. The killed worker's harness ends with it, unasked, and never publishes; the survivor publishes
one response and one child, retained across a real queue restart. A second crash
phase holds a validated /input response in test-only HTTP middleware: the killed
core must invoke no model, and a new core must invoke exactly once after natural
expiry. A SIGINT phase confirms orderly release without publication or new claims.
"""
from __future__ import annotations
import argparse
import hashlib
import json
import os
from pathlib import Path
import secrets
import signal
import socket
import subprocess
import sys
import tempfile
import time
import urllib.error
import urllib.request
from g032_joint import APU_ROOT, APUQ_HEAD, command, protected
from g032_lifeline import GRACE_SECONDS as LIFELINE_GRACE

LIFELINE = Path(__file__).with_name('g032_lifeline.py')

QUEUE_HEAD = APUQ_HEAD
ACCEPTANCE = [{'check': 'response persisted'}, {'check': 'stale generation refused', 'known_negative': True}]


def check_stale_claim(refusal):
    assert refusal['error'] == 'StaleClaim' and 'stale claim:' in refusal['detail']


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--apuq-source', required=True)
    parser.add_argument('--apuq-head', default=QUEUE_HEAD)
    args = parser.parse_args()
    assert len(args.apuq_head) == 40

    # The server and workers below run in their own sessions, so a wrapper's group kill cannot reach them: on the
    # wrapper's SIGTERM (a timeout) end through the finally below, which stops every one of them (secrev triage 8).
    # If the script is SIGKILLed instead, no finally runs: each child's lifeline shim sees its pipe close and stops it.
    # A TERM that lands between Popen and processes.append is held until the child is recorded, so the finally
    # below can still stop it (CSO NIT on apu #92). Blocking the signal instead would be inherited by the child.
    launching = {'now': False, 'held': False}

    def ended(*_):
        if launching['now']:
            launching['held'] = True
            return
        raise SystemExit(128 + signal.SIGTERM)

    signal.signal(signal.SIGTERM, ended)
    tokens = {name: secrets.token_urlsafe(48) for name in ('owner', 'w/1', 'w/2', 'w/3', 'verifier')}
    processes, streams = [], []
    started = time.monotonic()
    with tempfile.TemporaryDirectory(prefix='g032-crash-') as temporary:
        root = Path(temporary)
        root.chmod(0o700)
        try:
            source = root / 'queue-source'
            command(['git', 'clone', '--quiet', '--no-hardlinks', args.apuq_source, str(source)])
            command(['git', 'checkout', '--quiet', '--detach', args.apuq_head], cwd=source)
            assert command(['git', 'rev-parse', 'HEAD'], cwd=source) == args.apuq_head
            protected(root / 'hashes.json', json.dumps({'version': 1, 'identities': {
                name: hashlib.sha256(token.encode()).hexdigest() for name, token in tokens.items()}}))
            for name, token in tokens.items():
                protected(root / (name.replace('/', '-') + '.token'), token)
            with socket.socket() as sock:
                sock.bind(('127.0.0.1', 0))
                port = sock.getsockname()[1]
            base = f'http://127.0.0.1:{port}'

            def api(method, path, actor='owner', body=None, expected=200):
                req = urllib.request.Request(base + path, method=method,
                    headers={'Authorization': 'Bearer ' + tokens[actor], 'Content-Type': 'application/json'},
                    data=None if body is None else json.dumps(body).encode())
                try:
                    response = urllib.request.urlopen(req, timeout=10)
                except urllib.error.HTTPError as exc:
                    response = exc
                with response:
                    status, value = response.status, json.load(response)
                assert status == expected, f'{method} {path}: expected {expected}, got {status}'
                return value

            def launch(argv, cwd, env, name):
                stream = (root / (name + '.log')).open('w+')
                streams.append(stream)
                launching['now'] = True
                try:
                    # Through the lifeline shim, whose stdin pipe only this script writes: if the script ends
                    # without its finally (SIGKILL), the pipe hits EOF and the shim stops the child (11-18 residual).
                    proc = subprocess.Popen([sys.executable, '-I', str(LIFELINE), *argv], cwd=cwd, env=env,
                                            stdin=subprocess.PIPE, stdout=stream, stderr=subprocess.DEVNULL,
                                            start_new_session=True)
                    processes.append(proc)
                finally:
                    launching['now'] = False
                if launching['held']:
                    raise SystemExit(128 + signal.SIGTERM)
                return proc

            def wait_for(predicate, label, seconds=20):
                deadline = time.monotonic() + seconds
                while time.monotonic() < deadline:
                    try:
                        value = predicate()
                        if value:
                            return value
                    except (OSError, urllib.error.URLError):
                        pass
                    time.sleep(.05)
                raise AssertionError(label + ' timed out')

            def running(pid):
                # Observation only, no signal: absent, or a zombie its new parent has not reaped yet, is not running.
                state = subprocess.run(['ps', '-o', 'stat=', '-p', str(pid)], capture_output=True, text=True).stdout
                return bool(state.strip()) and not state.strip().startswith('Z')

            def stop(proc):
                # Closing the lifeline makes the shim TERM its child, wait its grace, then KILL it. If the shim
                # outlives that, its whole group is killed, never the shim alone, which would orphan the child
                # (CSO NIT 2 on 86494673): the shim is unreaped after the timed-out wait, so its group id is pinned.
                proc.stdin.close()
                try:
                    proc.wait(timeout=LIFELINE_GRACE + 5)
                except subprocess.TimeoutExpired:
                    os.killpg(proc.pid, signal.SIGKILL)  # signal-owner: launch()'s held shim, unreaped
                    proc.wait(timeout=5)

            server_file = root / 'server.py'
            server_file.write_text("""import asyncio, sys, time, uvicorn
from pathlib import Path
from apuq.http import create_app, load_tokens
app = create_app(sys.argv[1], load_tokens(sys.argv[2]), lease_seconds=3)
root = Path(sys.argv[1]).parent
@app.middleware('http')
async def hold_input_response(request, call_next):
    response = await call_next(request)
    armed = root / 'input-barrier-armed'
    if request.url.path.endswith('/input') and armed.exists() and response.status_code == 200:
        # The real handler validated the lease and assembled the input; hold only transport.
        (root / 'input-barrier-reached').touch()
        deadline = time.monotonic() + 10
        while armed.exists() and time.monotonic() < deadline:
            await asyncio.sleep(.02)
        if armed.exists():
            raise RuntimeError('test input barrier timed out')
    return response
uvicorn.run(app, host='127.0.0.1', port=int(sys.argv[3]), log_level='warning')
""")
            def start_server(index):
                proc = launch([sys.executable, str(server_file), str(root / 'queue.db'),
                               str(root / 'hashes.json'), str(port)], source,
                              {**os.environ, 'PYTHONPATH': str(source)}, 'server-' + str(index))
                wait_for(lambda: api('GET', '/whoami')['identity'] == 'owner', 'queue readiness')
                assert proc.poll() is None
                return proc
            server = start_server(0)
            api('POST', '/queues', body={'name': 'crash', 'apu_type': 'w', 'protocol': 'conversation'}, expected=201)
            api('POST', '/queues/crash/grants', body={'principal': 'verifier', 'right': 'verify'}, expected=201)
            history = [{'role': 'user', 'content': 'ORIGINAL: preserve BLUE choice'}]
            api('POST', '/queues/crash/conversations', body={'id': 'thread',
                'objective': 'Preserve BLUE', 'instructions': 'Keep original instruction',
                'context': {'required': 'BLUE context'}, 'messages': history}, expected=201)
            goal = api('POST', '/queues/crash/goals', body={'goal': 'recover crashed task',
                'conversation': 'crash:thread', 'context_refs': ['required'],
                'instructions': 'Do not lose BLUE', 'verifier': 'verifier', 'size': 'S',
                'acceptance': ACCEPTANCE}, expected=201)
            ref, convo = goal['ref'], '/queues/crash/conversations/thread'
            repo = root / 'fixture'
            command(['git', 'init', '--quiet', str(repo)])
            (repo / 'README').write_text('fixture\n')
            command(['git', 'add', 'README'], cwd=repo)
            command(['git', '-c', 'user.name=fixture', '-c', 'user.email=fixture@example.invalid',
                     'commit', '--quiet', '-m', 'fixture'], cwd=repo)
            spec = root / 'agent.yaml'
            spec.write_text(json.dumps({'name': 'crash', 'model': {'provider': 'anthropic', 'id': 'claude-test'},
                'harness': {'name': 'claude-code'}, 'repos': [{'url': repo.as_uri(), 'path': 'fixture'}]}))
            binaries = root / 'bin'
            binaries.mkdir()
            envelope = {'response': 'RECOVERED BLUE', 'compaction': None, 'followups': [{
                'queue': 'crash', 'goal': 'continue BLUE', 'instructions': 'Keep BLUE',
                'context_refs': ['required'], 'assignee': 'w/3', 'verifier': 'verifier',
                'size': 'S', 'acceptance': ACCEPTANCE}]}
            adapter = binaries / 'claude'
            adapter.write_text(f'#!{sys.executable}\nimport json, os, sys, time\nfrom pathlib import Path\n'
                + 'root = Path(' + repr(str(root)) + ')\nanswer = ' + repr(envelope) + '\n' + '''
core = os.environ['CRASH_FIXTURE_CORE']
with (root / (core + '.invoked')).open('a') as invocations:
    invocations.write('model entry\\n')
data = json.loads(sys.stdin.read().split('CONVERSATION INPUT:\\n', 1)[1])
assert data['revision'] == 0 and data['context'] == {'required': 'BLUE context'}
assert data['messages'] == [{'role': 'user', 'content': 'ORIGINAL: preserve BLUE choice'}]
(root / (core + '.started')).write_text(json.dumps({'pid': os.getpid(), 'pgid': os.getpgrp(), 'input': data}))
while not (root / (core + '.finish')).exists():
    if (root / (core + '.abort')).exists():
        (root / (core + '.aborted')).touch()
        sys.exit(0)
    time.sleep(.05)
print(json.dumps({'result': json.dumps(answer)}))
''')
            adapter.chmod(0o700)
            def core(number):
                (root / f'{number}.abort').unlink(missing_ok=True)
                (root / f'{number}.aborted').unlink(missing_ok=True)
                return launch([sys.executable, '-m', 'apu', 'work', str(spec), '--queue', base + '/queues/crash',
                    '--token-file', str(root / f'w-{number}.token'), '--max-tasks', '1', '--idle-timeout', '5',
                    '--poll-interval', '.05', '--heartbeat-interval', '.3', '--task-timeout', '30'], APU_ROOT,
                    {**os.environ, 'PYTHONPATH': str(APU_ROOT), 'PATH': str(binaries) + os.pathsep + os.environ.get('PATH',''),
                     'APU_HOME': str(root / f'home-{number}'), 'TMPDIR': str(root), 'CRASH_FIXTURE_CORE': str(number)},
                    f'worker-{number}')
            first = core(1)
            wait_for(lambda: (root / '1.started').exists(), 'first harness entry')
            first_trace = json.loads((root / '1.started').read_text())
            before = api('GET', '/goals/' + ref)
            assert before['worker'] == 'w/1' and before['state'] == 'in_progress'
            generation = before['claim_generation']
            assert api('POST', '/queues/crash/claim', 'w/2', {})['goal'] is None
            assert api('GET', convo)['revision'] == 0
            # Crash the owned worker (its own group, unreaped, so the id is pinned). The harness is not in that
            # group: since #86 it runs in the goal supervisor's group, and the supervisor kills that group when
            # the worker's life pipe closes. So the harness must end by itself, without being asked to abort.
            assert first_trace['pgid'] != first.pid, 'the harness ran in the worker group'
            os.killpg(first.pid, signal.SIGKILL)  # signal-owner: core() returns launch()'s held Popen, unreaped
            assert first.wait(timeout=5) == -signal.SIGKILL
            wait_for(lambda: not running(first_trace['pid']), 'crashed harness ended with its worker')
            assert not (root / '1.aborted').exists(), 'the crashed harness needed the abort file to end'
            latest = api('GET', '/goals/' + ref)
            expires = latest['lease_expires']
            assert api('GET', convo)['commits'] == []
            wait_for(lambda: time.time() > expires + .1, 'real lease expiry', seconds=8)
            second = core(2)
            wait_for(lambda: (root / '2.started').exists(), 'second harness entry')
            second_trace = json.loads((root / '2.started').read_text())
            reclaimed = api('GET', '/goals/' + ref)
            assert reclaimed['worker'] == 'w/2' and reclaimed['claim_generation'] > generation
            stale = {'commit_id': 'stale-crash-attempt', 'claim_generation': generation,
                     'expected_revision': 0, **envelope}
            refusal = api('POST', '/goals/' + ref + '/commit', 'w/1', stale, expected=409)
            check_stale_claim(refusal)
            assert api('GET', convo)['commits'] == []
            (root / '2.finish').touch()
            assert second.wait(timeout=30) == 0
            completed = api('GET', '/goals/' + ref)
            assert completed['state'] == 'testing' and completed['worker'] == 'w/2'
            receipt_path = '/goals/' + ref + '/commits/' + completed['evidence']['commit_id']
            receipt = api('GET', receipt_path, 'verifier')
            assert receipt['response'] == 'RECOVERED BLUE' and len(receipt['followups']) == 1
            assert receipt['claim_generation'] == reclaimed['claim_generation']
            conversation = api('GET', convo, 'verifier')
            assert conversation['revision'] == 1 and len(conversation['commits']) == 1
            assert conversation['revisions'][0]['messages'] == history
            assert conversation['revisions'][1]['messages'] == history + [{'role': 'user', 'content': 'recover crashed task'},
                {'role': 'assistant', 'content': 'RECOVERED BLUE'}]
            goals = api('GET', '/queues/crash/goals')['goals']
            assert len(goals) == 2
            child = next(g for g in goals if g['ref'] != ref)
            diagnostic_ok = bool(child['origin'] == ref and child['context_revision'] == 1)
            assert diagnostic_ok, 'diagnostic check failed: tests/integration/g032_crash.py:239'
            events = api('GET', '/goals/' + ref + '/log')['log']
            assert sum(e['event'] == 'lease_expired' for e in events) == 1
            assert sum(e['event'] == 'claim' for e in events) == 2
            assert sum(e['event'] == 'execution_committed' for e in events) == 1
            stop(server)
            server = start_server(1)
            assert api('GET', convo, 'verifier') == conversation
            assert api('GET', receipt_path, 'verifier') == receipt
            # Separate SIGINT phase: orderly interruption releases rather than waiting for expiry.
            api('POST', '/queues/crash/conversations', body={'id': 'interrupt',
                'objective': 'Preserve BLUE', 'instructions': 'Keep original instruction',
                'context': {'required': 'BLUE context'}, 'messages': history}, expected=201)
            interrupted_goal = api('POST', '/queues/crash/goals', body={'goal': 'interrupt active task',
                'conversation': 'crash:interrupt', 'context_refs': ['required'],
                'instructions': 'Do not lose BLUE', 'verifier': 'verifier', 'size': 'S',
                'acceptance': ACCEPTANCE}, expected=201)
            (root / '1.started').unlink()
            interrupted = core(1)
            wait_for(lambda: (root / '1.started').exists(), 'SIGINT harness entry')
            interrupt_trace = json.loads((root / '1.started').read_text())
            interrupt_ref = interrupted_goal['ref']
            active = api('GET', '/goals/' + interrupt_ref)
            assert active['worker'] == 'w/1' and active['state'] == 'in_progress'
            interrupted.send_signal(signal.SIGINT)
            assert interrupted.wait(timeout=10) != 0
            released = api('GET', '/goals/' + interrupt_ref)
            assert released['state'] == 'todo' and released['worker'] is None
            assert released['claim_generation'] == active['claim_generation']
            assert api('GET', '/queues/crash/conversations/interrupt')['commits'] == []
            interrupt_events = api('GET', '/goals/' + interrupt_ref + '/log')['log']
            assert sum(e['event'] == 'release' for e in interrupt_events) == 1
            assert sum(e['event'] == 'claim' for e in interrupt_events) == 1
            assert not any(e['event'] == 'lease_expired' for e in interrupt_events)
            time.sleep(.2)
            assert api('GET', '/goals/' + interrupt_ref) == released
            # Postclaim/preexecution crash: hold the real successful /input response.
            api('POST', '/goals/' + interrupt_ref + '/transition', body={
                'action': 'cancel', 'reason': 'completed SIGINT fixture; isolate preexecution phase'})
            api('POST', '/queues/crash/conversations', body={'id': 'preexecution',
                'objective': 'Preserve BLUE', 'instructions': 'Keep original instruction',
                'context': {'required': 'BLUE context'}, 'messages': history}, expected=201)
            pregoal = api('POST', '/queues/crash/goals', body={'goal': 'recover before execution',
                'conversation': 'crash:preexecution', 'context_refs': ['required'],
                'instructions': 'Do not lose BLUE', 'verifier': 'verifier', 'size': 'S',
                'acceptance': ACCEPTANCE}, expected=201)
            preref, prepath = pregoal['ref'], '/queues/crash/conversations/preexecution'
            baseline = (root / '1.invoked').read_text()
            (root / '1.started').unlink()
            armed = root / 'input-barrier-armed'
            armed.touch()
            preworker = core(1)
            wait_for(lambda: (root / 'input-barrier-reached').exists(), 'real input response barrier')
            preclaim = api('GET', '/goals/' + preref)
            assert preclaim['worker'] == 'w/1' and preclaim['state'] == 'in_progress'
            assert not (root / '1.started').exists()
            assert (root / '1.invoked').read_text() == baseline
            assert api('POST', '/queues/crash/claim', 'w/2', {})['goal'] is None
            assert api('GET', prepath)['revision'] == 0
            os.killpg(preworker.pid, signal.SIGKILL)  # signal-owner: core() returns launch()'s held Popen, unreaped
            assert preworker.wait(timeout=5) == -signal.SIGKILL
            armed.unlink()
            assert (root / '1.invoked').read_text() == baseline, 'model launched before input was delivered'
            assert api('GET', prepath)['commits'] == []
            wait_for(lambda: time.time() > preclaim['lease_expires'] + .1, 'preexecution natural expiry', seconds=8)
            (root / '2.started').unlink()
            (root / '2.finish').unlink()
            prior_survivor_invocations = (root / '2.invoked').read_text().count('model entry')
            survivor = core(2)
            wait_for(lambda: (root / '2.started').exists(), 'preexecution survivor harness entry')
            survivor_trace = json.loads((root / '2.started').read_text())
            pre_reclaimed = api('GET', '/goals/' + preref)
            assert pre_reclaimed['worker'] == 'w/2'
            assert pre_reclaimed['claim_generation'] > preclaim['claim_generation']
            assert survivor_trace['input']['messages'] == history
            pre_stale = {'commit_id': 'stale-preexecution', 'claim_generation': preclaim['claim_generation'],
                         'expected_revision': 0, **envelope}
            check_stale_claim(api('POST', '/goals/' + preref + '/commit', 'w/1', pre_stale,
                                  expected=409))
            (root / '2.finish').touch()
            assert survivor.wait(timeout=30) == 0
            assert (root / '2.invoked').read_text().count('model entry') == prior_survivor_invocations + 1
            precomplete = api('GET', '/goals/' + preref)
            pre_receipt_path = '/goals/' + preref + '/commits/' + precomplete['evidence']['commit_id']
            pre_receipt = api('GET', pre_receipt_path, 'verifier')
            prehistory = api('GET', prepath, 'verifier')
            assert prehistory['revision'] == 1 and len(prehistory['commits']) == 1
            assert prehistory['revisions'][0]['messages'] == history
            assert prehistory['revisions'][1]['messages'] == history + [{'role': 'user', 'content': 'recover before execution'},
                {'role': 'assistant', 'content': 'RECOVERED BLUE'}]
            assert pre_receipt['response'] == 'RECOVERED BLUE' and len(pre_receipt['followups']) == 1
            pre_events = api('GET', '/goals/' + preref + '/log')['log']
            assert sum(e['event'] == 'lease_expired' for e in pre_events) == 1
            assert sum(e['event'] == 'claim' for e in pre_events) == 2
            assert sum(e['event'] == 'execution_committed' for e in pre_events) == 1
            stop(server)
            server = start_server(2)
            assert api('GET', prepath, 'verifier') == prehistory
            assert api('GET', pre_receipt_path, 'verifier') == pre_receipt
            summary = {'result': 'pass', 'apuq_head': args.apuq_head,
                'apu_head': command(['git', 'rev-parse', 'HEAD'], cwd=APU_ROOT),
                'apu_tracked_changes': bool(command(['git', 'status', '--porcelain', '--untracked-files=no'], cwd=APU_ROOT)),
                'crash_phases': ['midexecution', 'postclaim/preexecution'],
                'preexecution': {'killed_core_model_executions': 0, 'survivor_model_executions': 1,
                    'old_generation': preclaim['claim_generation'], 'new_generation': pre_reclaimed['claim_generation'],
                    'natural_lease_expiry_events': 1, 'claims': 2, 'durable_responses': 1, 'durable_followups': 1,
                    'input_response_barrier': True, 'stale_generation_refused': True},
                'worker_killed': 'w/1', 'harness_ended_with_worker': True, 'reclaimed_by': 'w/2', 'old_generation': generation,
                'new_generation': reclaimed['claim_generation'], 'natural_expiry_seconds': 3,
                'claims': 2, 'lease_expiry_events': 1, 'durable_responses': 1, 'durable_followups': 1,
                'live_lease_claim_refused': True, 'stale_generation_commit_refused': True,
                'original_history_retained': True, 'queue_restarts': 2,
                'sigint_release_confirmed': True, 'sigint_new_claims': 0,
                'harness': 'deterministic fake Claude; not real model or external side-effect exactly-once proof',
                'seconds': round(time.monotonic() - started, 3)}
        finally:
            signal.signal(signal.SIGTERM, signal.SIG_IGN)  # a second TERM must not cut the cleanup short
            for number in (1, 2, 3):
                (root / f'{number}.abort').touch()
            for proc in processes:
                stop(proc)
            for stream in streams:
                stream.flush(); stream.seek(0)
                text = stream.read(); stream.close()
                diagnostic_ok = bool(all(token not in text for token in tokens.values()))
                assert diagnostic_ok, 'diagnostic check failed: tests/integration/g032_crash.py:362'
        print(json.dumps(summary, sort_keys=True))


if __name__ == '__main__':
    main()
