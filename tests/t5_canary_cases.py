import pytest
# The two live canary cases run on a compatible plain-user host.
from t4_harness import live



def assert_canary_only_in_created_goal(events, canary):
    """G03/#157: only the owner's original goal field is exempt from leak checks."""
    from t4_harness import ok
    created = [event for event in events if event.get('event') == 'created']
    ok(len(created) == 1 and created[0].get('detail', {}).get('goal') == canary,
       'known-negative: raw log retains the canary in created.goal')
    ok(any(event.get('event') == 'claim' for event in events)
       and any(event.get('event') == 'release' for event in events),
       'the raw log must include claim and release events')
    for event in events:
        checked = {**event, 'detail': dict(event.get('detail', {}))}
        if event.get('event') == 'created':
            checked['detail'].pop('goal', None)
        ok(canary not in str(checked), 'canary leaked outside created.goal')


def assert_rendered_canary_only_in_created(events, text, canary):
    from t4_harness import ok
    lines = text.splitlines()
    ok(len(lines) == len(events), 'rendered log must include every event')
    for event, line in zip(events, lines):
        columns = line.split(' ', 3)
        ok(len(columns) >= 3 and columns[2] == event['event'], 'rendered event order must match raw log')
        if event['event'] != 'created':
            ok(canary not in line, 'rendered later event contains canary')


@pytest.mark.live
@pytest.mark.parametrize('harness', ['echo', 'claude-code'])
def test_live_release_canary_stays_local(live, monkeypatch, harness):
    import secrets
    from apuq.cli import local
    from t4_harness import ok, run, add_goal
    from t5_live import release
    root, agent = live
    canary = 'canary-' + secrets.token_hex(8)
    ref = add_goal(root, canary)
    if harness == 'echo':
        monkeypatch.setenv('APU_ECHO_RESULT', 'error')
    else:
        import os
        stubs = root / 'bin'
        stubs.mkdir()
        stub = stubs / 'claude'
        stub.write_text('#!/bin/sh\nprintf "%s\\n" ' + canary + ' >&2\nexit 1\n')
        stub.chmod(0o755)
        monkeypatch.setenv('PATH', str(stubs) + ':' + os.defpath)
        agent.write_text(agent.read_text().replace('harness: {name: echo}', 'harness: {name: claude-code}'))
    result = run('worker', 'start', '--queue', 'stocks', '--agent', str(agent))
    ok(result.returncode == 1, 'failed harness exits 1')
    events, detail = release(ref, 'harness_error', 'the agent could not start: ' + {
        'echo': 'harness echo: run failed', 'claude-code': 'harness claude-code: exit 1, no JSON answer'}[harness])
    assert_canary_only_in_created_goal(events, canary)
    rendered = run('goal', 'logs', ref)
    ok(rendered.returncode == 0, 'goal logs must succeed')
    assert_rendered_canary_only_in_created(events, rendered.stdout, canary)
    if harness == 'claude-code':
        record = local.read_presence('stocks', 'stocks-w1')
        ok(canary in result.stderr, 'known-negative finds stderr excerpt locally')
        ok(canary in record['last_error']['message'], 'local presence preserves bounded excerpt')
        # Detached workers write the same stderr to a private log; rerun a second goal detached.
        second = add_goal(root, canary)
        # Released goals return to todo and the oldest is claimed first: close the first goal so the
        # detached worker can only claim `second`.
        from t4_harness import owner_call
        from urllib.parse import quote
        owner_call('/goals/' + quote(ref, safe='') + '/transition', method='POST',
                   body={'action': 'cancel', 'reason': 'canary: first run checked'})
        from t4_harness import start
        start(agent)
        import time
        deadline = time.monotonic() + 15
        while True:
            record = local.read_presence('stocks', 'stocks-w1')
            if record and record['state'] == 'failed': break
            ok(time.monotonic() < deadline, 'detached failure is recorded')
            time.sleep(.05)
        # The first goal went back to todo after its release and is older, so claim_next gives it
        # out again; then `second` is never claimed. Name that instead of a bare release count.
        first_log = owner_call('/goals/' + quote(ref, safe='') + '/log')['log']
        ok(sum(e.get('event') == 'claim' for e in first_log) == 1,
           'the detached worker must work the second goal, not re-claim the first')
        log = local.worker_dir('stocks') / 'stocks-w1.log'
        ok(log.stat().st_mode & 0o777 == 0o600, 'local worker log is private')
        ok(canary in log.read_text(), 'known-negative finds canary in local worker log')
        events, _ = release(second, 'harness_error', 'the agent could not start: harness claude-code: exit 1, no JSON answer')
        assert_canary_only_in_created_goal(events, canary)
