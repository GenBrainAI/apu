"""A-T4's first RED: worker grammar, pre-credential refusals and idle contract."""
import pytest
from apu import cli


def invoke(capsys, *words):
    try:
        code = cli.main(list(words))
    except SystemExit as exc:
        code = exc.code
    captured = capsys.readouterr()
    return code, captured.out, captured.err


def test_worker_start_help(capsys):
    code, out, err = invoke(capsys, 'worker', 'start', '--help')
    ok = code == 0 and all(flag in out for flag in ('--queue', '--agent', '--count', '--detach', '--idle-timeout'))
    assert ok, 'worker start help contract'


def test_non_tty_missing_queue_exit_2(capsys, monkeypatch):
    monkeypatch.setattr('sys.stdin.isatty', lambda: False)
    code, out, err = invoke(capsys, 'worker', 'start')
    ok = code == 2 and not out and '--queue' in err and 'because:' in err
    assert ok, 'missing queue must refuse before credential issue'


def test_agent_name_exit_3_file_hint(capsys, monkeypatch, tmp_path):
    monkeypatch.chdir(tmp_path)
    (tmp_path / 'stocks.yaml').write_text('name: stocks\nharness: echo\n')
    code, out, err = invoke(capsys, 'worker', 'start', '--queue', 'stocks', '--agent', 'stocks')
    ok = (code == 3 and not out and 'agent names resolve from P1; --agent takes a FILE in P0' in err
          and '--agent ./stocks.yaml' in err)
    assert ok, 'agent NAME must refuse with a FILE hint'


@pytest.mark.parametrize('verb', ['list', 'stop'])
def test_worker_management_help(capsys, verb):
    code, out, err = invoke(capsys, 'worker', verb, '--help')
    ok = code == 0 and '--queue' in out
    assert ok, 'worker management noun must be available'


def test_worker_idle_none_and_work_default():
    from apu.work import idle_timeout
    assert idle_timeout('none') is None
    assert idle_timeout('2.5') == 2.5
    with pytest.raises(ValueError):
        idle_timeout('-1')


def test_mixed_queue_exit_2_before_issue(capsys, monkeypatch, tmp_path):
    """The queue protocol must be refused before issuing any worker credential."""
    from apu import workers
    agent = tmp_path / 'agent.yaml'
    agent.write_text('name: worker\nmodel: {provider: echo, id: echo}\n'
                     'harness: {name: echo}\nrepos:\n  - url: https://example.invalid/repo.git\n')
    monkeypatch.setattr(workers, '_owner', lambda: (tmp_path, None))
    monkeypatch.setattr(workers.client, 'call_owner', lambda *a, **k: {'protocol': 'mixed'})
    issued = []
    monkeypatch.setattr(workers, '_issue', lambda *a, **k: issued.append(True))
    code, out, err = invoke(capsys, 'worker', 'start', '--queue', 'm', '--agent', str(agent))
    diagnostic_ok = bool(code == 2 and not out and 'mixed' in err)
    assert diagnostic_ok, 'mixed queue must be refused before credential issue'
    assert not issued
    assert not (tmp_path / 'workers').exists()


def test_missing_presence_does_not_reissue_live_worker(monkeypatch, tmp_path):
    """A real held lock reserves the name; once released the same name is reusable."""
    import subprocess
    import sys
    from types import SimpleNamespace
    from apu import workers
    from apuq.cli import local
    from quiet_env import quiet_start

    script = ('import sys,time,os,fcntl; '
              'fd=os.open(sys.argv[1], os.O_RDWR|os.O_CREAT, 0o600); '
              'fcntl.lockf(fd, fcntl.LOCK_EX|fcntl.LOCK_NB); '
              'print("ready", flush=True); time.sleep(30)')
    with quiet_start():
        child = subprocess.Popen([sys.executable, '-c', script, str(tmp_path / 'stocks-w1.lock')],
                                 stdout=subprocess.PIPE, text=True)
    issued = []

    class Issued(Exception):
        pass

    def issue(_directory, _owner, _queue, identity, _protocol):
        issued.append(identity)
        raise Issued()

    monkeypatch.setattr(workers, 'agent_file', lambda _path: (tmp_path / 'agent.yaml', {}))
    monkeypatch.setattr(workers, '_owner', lambda: (tmp_path, None))
    monkeypatch.setattr(workers.client, 'call_owner', lambda *a, **k: {'protocol': 'goals'})
    monkeypatch.setattr(local, 'worker_dir', lambda *a, **k: tmp_path)
    monkeypatch.setattr(local, 'read_presence', lambda *a: None)
    monkeypatch.setattr(local, 'worker_running', lambda q, identity: local.lock_held(tmp_path / (identity + '.lock')))
    monkeypatch.setattr(workers, '_issue', issue)
    args = SimpleNamespace(queue='stocks', agent='agent.yaml', count=1, detach=True, idle_timeout=None)
    try:
        diagnostic_ok = bool(child.stdout.readline().strip() == 'ready')
        assert diagnostic_ok, 'owned lock child must be ready'
        with pytest.raises(Issued):
            workers.start(args)
        assert issued == ['stocks-w2'], 'a missing presence record must not rotate a live worker credential'
        child.terminate()  # this test holds the unreaped Popen it created; no pid from a file
        child.wait(timeout=5)
        issued.clear()
        with pytest.raises(Issued):
            workers.start(args)
        assert issued == ['stocks-w1'], 'the released lock must allow reuse'
    finally:
        if child.poll() is None:
            child.terminate()
        child.wait(timeout=5)
        child.stdout.close()


# End-to-end G01/G03/G07 run on the installed pin, with no mocked worker loop.
from t4_harness import (live, ok, run, start, owner_call, add_goal, wait_goals,
                        slow_agent, assert_released, mixed_store, checks_file)


def test_worker_identity_add_exit_4_one_refusal_row(live):
    root, agent = live
    start(agent)
    refused = run('goal', 'add', 'stocks', 'must not be queued', '--acceptance',
                  str(checks_file(root)), '--identity', 'stocks-w1')
    ok(refused.returncode == 4 and not refused.stdout, 'worker identity must not add a goal')
    ok('stocks-w1 has role worker (view, run); adding a goal needs write' in refused.stderr,
       'refusal must name the role and missing write right')
    rows = owner_call('/queues/stocks/refusals')['refusals']
    matches = [row for row in rows if row.get('identity') == 'stocks-w1' and row.get('op') == 'enqueue']
    ok(len(matches) == 1 and matches[0].get('code') == 403 and matches[0].get('reason') == 'missing_grant',
       'one rejected add must produce exactly one enqueue audit row')
    allowed = run('goal', 'list', 'stocks', '--identity', 'stocks-w1', '-q')
    ok(allowed.returncode == 0 and not allowed.stdout.strip(), 'worker may view its unchanged empty queue')


def test_unknown_identity_exit_4(live):
    result = run('goal', 'list', 'stocks', '--identity', 'nobody')
    ok(result.returncode == 4 and not result.stdout, 'unknown stored identity must be refused')
    # Q-T4's identity hint wording is changing; the exit and no-data boundary are stable.


def test_agent_name_refused_before_credentials(live):
    root, agent = live
    (root / 'stocks.yaml').write_text(agent.read_text())
    before = owner_call('/queues/stocks/credentials')['credentials']
    refused = run('worker', 'start', '--queue', 'stocks', '--agent', 'stocks', cwd=root)
    after = owner_call('/queues/stocks/credentials')['credentials']
    ok(refused.returncode == 3 and not refused.stdout and '--agent ./stocks.yaml' in refused.stderr,
       'agent NAME must refuse with its FILE hint')
    ok(before == after == [], 'agent NAME refusal must issue no credential')


def test_non_tty_missing_queue_before_credentials(live):
    root, agent = live
    before = owner_call('/queues/stocks/credentials')['credentials']
    refused = run('worker', 'start', '--agent', str(agent))
    after = owner_call('/queues/stocks/credentials')['credentials']
    ok(refused.returncode == 2 and not refused.stdout and '--queue' in refused.stderr,
       'non-TTY start without a queue must be a usage refusal')
    ok(before == after == [], 'missing queue refusal must issue no credential')


@pytest.mark.parametrize('live', ['mixed'], indirect=True)
def test_mixed_queue_exit_2(live):
    root, agent = live
    before = owner_call('/queues/stocks/credentials')['credentials']
    refused = run('worker', 'start', '--queue', 'stocks', '--agent', str(agent), '--detach')
    after = owner_call('/queues/stocks/credentials')['credentials']
    ok(refused.returncode == 2 and not refused.stdout and 'mixed' in refused.stderr,
       'migrated mixed queue must refuse worker start')
    ok(before == after == [], 'mixed refusal must issue no credential')
    ok(not (root / 'state' / 'workers').exists(), 'mixed refusal must spawn no worker')


def test_mixed_fixture_derives_protocol(tmp_path):
    from apuq import SQLiteStore
    path = tmp_path / 'legacy.db'
    mixed_store(path)
    store = SQLiteStore(str(path))
    try:
        ok(store.get_queue('stocks').protocol == 'mixed', 'offline fixture must genuinely migrate to mixed')
    finally:
        store.close()


def test_start_two_detached_list_add_third(live):
    root, agent = live
    first = start(agent, 2)
    ok(set(first.stdout.split()) == {'stocks-w1', 'stocks-w2'}, 'first start must name w1 and w2')
    listed = run('worker', 'list')
    ok(listed.returncode == 0 and all(name in listed.stdout for name in ('stocks-w1', 'stocks-w2')),
       'list must show both workers')
    ok(listed.stdout.count('running') >= 2, 'both listed workers must hold their lock')
    third = start(agent)
    ok(third.stdout.split() == ['stocks-w3'], 'next start must add w3')
    identities = run('worker', 'list', '-q')
    ok(identities.returncode == 0 and set(identities.stdout.split()) == {'stocks-w1', 'stocks-w2', 'stocks-w3'},
       'quiet worker list must show all three allocated identities')


def test_detached_idle_60s_still_running(live):
    import time
    root, agent = live
    start(agent)
    time.sleep(61)
    from apuq.cli import local
    ok(local.worker_running('stocks', 'stocks-w1'), 'default detached idle must exceed 60 seconds')
    ref = add_goal(root)
    ok(wait_goals('testing', 1) == [ref], 'the idle worker must then serve the newly added goal')


def test_reissue_replaces_token_file(live):
    import stat
    from apuq.cli.secrets import Secret
    from apuq.cli import client, local
    from apuq.cli.out import CliError
    root, agent = live
    start(agent)
    path = root / 'owner.stocks-w1'
    first = Secret(path.read_text().strip())
    inode = path.stat().st_ino
    ok(run('worker', 'stop').returncode == 0, 'first worker must stop')
    again = start(agent)
    ok(again.stdout.split() == ['stocks-w1'], 'restart must reuse first free identity')
    replaced = (path.read_text().strip() != first.reveal() and path.stat().st_ino != inode
                and stat.S_IMODE(path.stat().st_mode) == 0o600 and not path.is_symlink())
    ok(replaced, 'reissued credential must replace private token file')
    with pytest.raises(CliError) as refusal:
        client.call_owner(local.local_dir(), '/queues/stocks', token=first)
    ok(refusal.value.code == 4, 'old worker bearer must be revoked on reissue')
    allowed = run('goal', 'list', 'stocks', '--identity', 'stocks-w1')
    ok(allowed.returncode == 0, 'the replacement worker bearer must remain usable')


def test_stop_releases_goals(live, monkeypatch):
    """Stopping two busy workers must release both claims before reporting success."""
    import time
    root, agent = live
    slow = slow_agent(root, agent, monkeypatch)
    refs = [add_goal(root, f'slow task {index}') for index in range(2)]
    start(slow, 2)
    ok(set(wait_goals('in_progress', 2)) == set(refs), 'both workers must hold a task')
    began = time.monotonic()
    stopped = run('worker', 'stop')
    ok(stopped.returncode == 0, 'stop must finish after releasing both worker locks')
    ok(time.monotonic() - began <= 20, 'all worker locks must be released within 20 seconds')
    running = run('goal', 'list', 'stocks', '--state', 'in_progress', '-q')
    ready = run('goal', 'list', 'stocks', '--state', 'todo', '-q')
    ok(running.returncode == 0 and not running.stdout.strip(), 'stop must leave no active claims')
    ok(ready.returncode == 0 and len(ready.stdout.splitlines()) == 2, 'both tasks must return to todo')
    assert_released(refs)
