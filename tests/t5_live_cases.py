"""T5 live CLI acceptance; needs a trusted server host."""
import json
import pytest
import os
import signal
import subprocess
import sys
import time
from urllib.parse import quote

from quiet_env import quiet, quiet_start
from t4_harness import live, ok, run, start, add_goal, slow_agent, wait_goals, owner_call
from t5_live import release


@pytest.mark.live
def test_echo_limit_worker_exit_6_reason_limit(live, monkeypatch):
    root, agent = live
    ref = add_goal(root)
    monkeypatch.setenv('APU_ECHO_RESULT', 'limit')
    result = run('worker', 'start', '--queue', 'stocks', '--agent', str(agent))
    ok(result.returncode == 6, 'echo usage limit exits 6')
    ok('because:' in result.stderr and 'retry_after=' in result.stderr
       and '; run this after then' in result.stderr, 'limit diagnostic carries retry and next action')
    _, detail = release(ref, 'limit', 'the agent could not start: harness echo: usage limit reached')
    ok(bool(detail.get('retry_after')), 'limit release includes reset time')
    logs = run('goal', 'logs', ref)
    ok(logs.returncode == 0 and 'reason_code=limit' in logs.stdout, 'goal logs renders limit reason')


@pytest.mark.live
def test_echo_error_worker_exit_1_harness_error(live, monkeypatch):
    root, agent = live
    ref = add_goal(root)
    monkeypatch.setenv('APU_ECHO_RESULT', 'error')
    result = run('worker', 'start', '--queue', 'stocks', '--agent', str(agent))
    ok(result.returncode == 1, 'echo failure exits 1')
    from apuq.cli import local
    release(ref, 'harness_error', 'the agent could not start: harness echo: run failed',
            local=lambda: (local.read_presence('stocks', 'stocks-w1') or {}).get('last_error'))


@pytest.mark.live
def test_worker_stop_releases_reason_stopped(live, monkeypatch):
    from apuq.cli import local
    root, agent = live
    refs = [add_goal(root, 'slow goal') for _ in range(2)]
    start(slow_agent(root, agent, monkeypatch), count=2)
    ok(set(wait_goals('in_progress', 2)) == set(refs), 'workers hold both goals before stop')
    ok(run('worker', 'stop').returncode == 0, 'busy workers stop')
    for ref in refs:
        release(ref, 'stopped', 'the worker was stopped')
    for name in ('stocks-w1', 'stocks-w2'):
        record = local.read_presence('stocks', name)
        ok(record['state'] == 'stopped' and record['exit_code'] == 130, 'stop recorded as 130')


@pytest.mark.live
def test_foreground_ctrl_c_children_130_counted_as_0(live, monkeypatch):
    root, agent = live
    ref = add_goal(root, 'slow goal')
    agent = slow_agent(root, agent, monkeypatch)
    with quiet_start():
        child = subprocess.Popen([sys.executable, '-m', 'apu.cli', 'worker', 'start', '--queue',
            'stocks', '--agent', str(agent)], stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True)
    try:
        ok(wait_goals('in_progress', 1) == [ref], 'foreground child holds goal before Ctrl-C')
        child.send_signal(signal.SIGINT)  # owned, unreaped Popen created above
        child.communicate(timeout=25)
        ok(child.returncode == 130, 'foreground Ctrl-C exits 130 after child cleanup')
        release(ref, 'stopped', 'the worker was stopped')
    finally:
        if child.poll() is None:
            child.terminate()
        child.communicate(timeout=25)
