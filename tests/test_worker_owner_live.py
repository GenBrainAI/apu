"""N6 real worker/harness environment scan, for a trusted plain-pod run."""
import os
from pathlib import Path
import time
import pytest
from apuq.cli.secrets import Secret
from t4_harness import live, ok, start, add_goal, wait_goals


def clean_text(probe, owner, owner_path):
    return ('APU_TOKEN_FILE' not in probe.reveal() and owner_path not in probe.reveal()
            and owner.reveal() not in probe.reveal())


def clean_proc(pid, leaf, owner, owner_path):
    # Only processes launched by this test's worker; never dump a proc environment.
    probe = Secret(Path(f'/proc/{pid}/{leaf}').read_bytes().decode('latin1'))
    return clean_text(probe, owner, owner_path)


@pytest.mark.live
@pytest.mark.skipif(not Path('/proc/self/environ').exists(), reason='Linux proc environment check')
def test_real_worker_and_harness_exclude_owner_and_authenticate(live, monkeypatch):
    from apuq.cli import local, secrets
    root, agent = live
    owner = secrets.read_token('owner')
    owner_path = str(root / 'owner')
    pid_file, finish = root / 'harness.pid', root / 'finish'
    stubs = root / 'bin'
    stubs.mkdir()
    stub = stubs / 'claude'
    stub.write_text('#!/usr/bin/env python3\nimport os,json,time\nfrom pathlib import Path\n'
        + f'Path({str(pid_file)!r}).write_text(str(os.getpid()))\n'
        + f'while not Path({str(finish)!r}).exists(): time.sleep(.05)\n'
        + 'print(json.dumps({"result":json.dumps({"response":"identity authenticated", "followups":[], "compaction":None})}))\n')
    stub.chmod(0o755)
    monkeypatch.setenv('PATH', str(stubs) + ':' + os.environ.get('PATH', os.defpath))
    agent.write_text(agent.read_text().replace('harness: {name: echo}', 'harness: {name: claude-code}'))
    ref = add_goal(root)
    start(agent)
    ok(wait_goals('in_progress', 1) == [ref], 'worker identity authenticates and claims its queue')
    deadline = time.monotonic() + 15
    while not pid_file.exists():
        ok(time.monotonic() < deadline, 'harness must reach its environment probe')
        time.sleep(.05)
    worker_pid = local.read_presence('stocks', 'stocks-w1')['pid']
    harness_pid = int(pid_file.read_text())  # read-only probe, never signal this number
    for pid in (worker_pid, harness_pid):
        for leaf in ('environ', 'cmdline'):
            ok(clean_proc(pid, leaf, owner, owner_path), 'worker/harness proc data excludes owner value and reference')
    # Synthetic known-negative, with no copy or dump of the actual owner credential.
    ok(not clean_text(Secret('synthetic-owner-path'), Secret('synthetic-value'), 'synthetic-owner-path'),
       'scan control detects a forbidden path')
    ok(not clean_text(Secret('synthetic-value'), Secret('synthetic-value'), 'synthetic-owner-path'),
       'scan control detects a forbidden value')
    finish.touch()
    ok(wait_goals('testing', 1) == [ref], 'worker still submits using its own identity')
