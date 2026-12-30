"""A-T4/G04: refuse a tampered pid; stop releases live workers' locks."""
import json
import os
import subprocess
import sys
import time

import pytest

from quiet_env import quiet_start
from t4_harness import live, ok, run, start


def test_killed_worker_is_not_running_and_stop_is_harmless(live):
    """Hold the Popen that receives SIGKILL; never signal a pid read from a record."""
    from apuq.cli import client, local
    root, agent = live
    identity = 'stocks-killed'
    client.issue_worker('stocks', identity)
    live.remember_tokens()
    from apu.workercred import credential_pipe, worker_environment
    from apuq.cli import secrets
    credential_fd = credential_pipe(identity)
    try:
        with quiet_start():
            child = subprocess.Popen([sys.executable, '-m', 'apu.workerproc', '--queue', 'stocks',
                                      '--identity', identity, '--agent', str(agent),
                                      '--credential-fd', str(credential_fd)],
                                     env=worker_environment(secrets.read_token('owner')), pass_fds=(credential_fd,),
                                     stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
                                     start_new_session=True)
    finally:
        os.close(credential_fd)
    try:
        deadline = time.monotonic() + 10
        while True:
            record = local.read_presence('stocks', identity)
            if record and record.get('state') == 'running' and local.worker_running('stocks', identity):
                break
            ok(child.poll() is None and time.monotonic() < deadline, 'owned worker must hold its lock')
            time.sleep(.05)
        child.kill()  # the test created and still holds this unreaped Popen, one pid only
        child.wait(timeout=5)
        ok(not local.worker_running('stocks', identity), 'SIGKILL must release the worker lock')
        stopped = run('worker', 'stop', identity)
        ok(stopped.returncode == 0, 'stopping a dead worker must not signal a reused pid')
    finally:
        if child.poll() is None:
            child.terminate()
        child.wait(timeout=20)


def test_missing_lock_stop_exit_1(live):
    from apuq.cli import local
    root, agent = live
    identity = 'stocks-missing'
    with quiet_start():
        child = subprocess.Popen([sys.executable, '-c', 'import time; time.sleep(120)'])
    path = local.worker_dir('stocks', create=True) / (identity + '.json')
    try:
        local.write_presence('stocks', identity, dict(identity=identity, queue='stocks', pid=child.pid,
                             started_at=local.process_start(child.pid), state='running', last_error=None,
                             exit_code=None))
        result = run('worker', 'stop', identity)
        ok(result.returncode == 1 and identity + '.lock' in result.stderr,
           'a missing worker lock must be an error naming the path')
        ok(child.poll() is None, 'a missing lock must never authorize a signal')
        ok(not path.with_suffix('.lock').exists(), 'a probe must not create its missing lock')
    finally:
        path.unlink(missing_ok=True)
        if child.poll() is None:
            child.terminate()
        child.wait(timeout=5)


def test_stop_releases_worker_lock(live):
    root, agent = live
    start(agent)
    result = run('worker', 'stop', 'stocks-w1')
    ok(result.returncode == 0, 'worker stop must succeed')
    from apuq.cli import local
    ok(not local.worker_running('stocks', 'stocks-w1'), 'stop must wait for lock release')
    record = local.read_presence('stocks', 'stocks-w1')
    ok(record['state'] == 'stopped' and record['exit_code'] == 130, 'intentional stop must be recorded')


def test_changed_record_pid_refused(live):
    root, agent = live
    start(agent)
    from apuq.cli import local
    path = root / 'state' / 'workers' / 'stocks' / 'stocks-w1.json'
    original = path.read_text()
    with quiet_start():
        other = subprocess.Popen([sys.executable, '-c', 'import time; time.sleep(120)'])
    try:
        record = json.loads(original)
        record.update(pid=other.pid, started_at=local.process_start(other.pid))
        path.write_text(json.dumps(record))
        result = run('worker', 'stop', 'stocks-w1')
        ok(result.returncode != 0, 'tampered record must refuse stop')
        ok(other.poll() is None, 'unrelated process must remain alive')
        ok(local.worker_running('stocks', 'stocks-w1'), 'original worker must remain alive')
    finally:
        path.write_text(original)
        if other.poll() is None:
            other.terminate()
        other.wait(timeout=10)


@pytest.mark.parametrize('pid', [0, 1, -1])
def test_nonpositive_or_init_record_never_authorizes_stop(live, pid):
    from apuq.cli import local
    root, agent = live
    start(agent)
    path = root / 'state' / 'workers' / 'stocks' / 'stocks-w1.json'
    original = path.read_text()
    try:
        record = json.loads(original)
        record['pid'] = pid
        path.write_text(json.dumps(record))
        refused = run('worker', 'stop', 'stocks-w1')
        ok(refused.returncode == 1, 'pid <= 1 must never authorize worker stop')
        ok(local.worker_running('stocks', 'stocks-w1'), 'the live worker must remain running after refusal')
    finally:
        path.write_text(original)
