"""G08: a complete lifecycle journey and a scanner with injected-leak controls."""
import subprocess

import pytest

from quiet_env import quiet
from t4_harness import (live, ok, run, start, add_goal, wait_goals, slow_agent,
                        checks_file, assert_released)


@pytest.mark.parametrize('leak', ['output', 'state'])
def test_canary_scanner_known_negative(tmp_path, leak):
    from apuq.cli.secrets import Secret
    from t4_harness import scan_tokens
    tokens = [Secret('owner_' * 12), Secret('worker_' * 12)]
    state = tmp_path / 'state'
    state.mkdir(mode=0o700)
    record = state / 'presence.json'
    record.write_text('{}')
    output = quiet(subprocess.CompletedProcess([], 0, '', ''))
    ok(scan_tokens(tokens, [output], [record]), 'positive control must be clean')
    for index, token in enumerate(tokens):
        control = tmp_path / f'token-control-{index}'
        control.touch(mode=0o600)
        control.write_text(token.reveal())
        ok(token.reveal().encode() in control.read_bytes(), 'control must find each token in its own file')
    if leak == 'output':
        output.stderr = tokens[0].reveal()
    else:
        record.write_text(tokens[1].reveal())
    ok(not scan_tokens(tokens, [output], [record]), 'scanner must reject a deliberately injected token')


def test_issued_tokens_never_printed_or_logged(live, monkeypatch):
    from t4_harness import scan_tokens
    root, agent = live
    first = start(agent, count=2)
    ok(set(first.stdout.split()) == {'stocks-w1', 'stocks-w2'}, 'journey must create two workers')
    third = start(agent)
    ok(third.stdout.split() == ['stocks-w3'], 'journey must add the third identity')
    listed = run('worker', 'list')
    ok(listed.returncode == 0 and listed.stdout.count('running') == 3, 'all three workers must be listed')
    refused = run('goal', 'add', 'stocks', 'refused', '--acceptance', str(checks_file(root)), '--identity', 'stocks-w1')
    ok(refused.returncode == 4, 'canary journey must include a missing-write refusal')
    unknown = run('goal', 'list', 'stocks', '--identity', 'nobody')
    ok(unknown.returncode == 4, 'canary journey must include an unknown-identity refusal')
    import time
    time.sleep(61)
    echo = add_goal(root, 'serve after the idle interval')
    ok(wait_goals('testing', 1) == [echo], 'a worker must serve the goal after idling over 60 seconds')
    ok(run('worker', 'stop').returncode == 0, 'idle workers must stop')
    refs = [add_goal(root, f'slow canary task {index}') for index in range(2)]
    start(slow_agent(root, agent, monkeypatch), count=2)
    ok(set(wait_goals('in_progress', 2)) == set(refs), 'two reissued workers must hold the tasks')
    ok(run('worker', 'stop').returncode == 0, 'busy workers must stop')
    assert_released(refs)
    # Include startup, issuance, reissuance, errors, releases and fixture shutdown output.
    live.close()
    ok(len(live.tokens) >= 6, 'owner, three worker identities and reissued tokens must all be scanned')
    state = [path for path in (root / 'state').rglob('*') if path.is_file()]
    ok(scan_tokens(live.tokens, live.outputs, state), 'no issued token may appear in any output, log or state file')
    ok(len(live.controls) == len(live.tokens) and all(live.controls),
       'known-negative must find every issued token in its own file at issue time')
