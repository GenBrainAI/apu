"""G082 item 2 GUARD (not failing-first: it passes on main 9dcd9ff and locks the construction in place).

"A --workdir is never removed" holds for `apu work` by construction: the worker has no --workdir option, and
work._execute calls run() without a workdir, so run() always owns (and removes) its own temp dir. The rule that
a named --workdir stays is run()'s, tested by tests/test_fix_run_tempdir.py for `apu run`. If either half
changes, the named-dir rule must be re-checked for `apu work`, so this test fails first.
"""
import io
import json
import signal
from types import SimpleNamespace

import pytest

from apu import cli, work, harness
import apu.run


def test_apu_work_has_no_workdir_option(capsys, monkeypatch):
    reached = []
    monkeypatch.setattr(work, "work", lambda *args: reached.append(True))
    with pytest.raises(SystemExit) as exc:
        cli.main(["work", "agent.yaml", "--queue", "http://127.0.0.1:1/queues/q", "--token-file", "t",
                  "--workdir", "/tmp/never-used"])
    assert exc.value.code == 2
    captured = capsys.readouterr()
    # T9/G03: the old commands' parser errors name their values (token-shaped runs redacted) and end with try:.
    diagnostic_ok = "unrecognized arguments" in captured.err and "try: apu work --help" in captured.err.splitlines()
    assert diagnostic_ok, "the parser must name the rejected option and how to get usage help"
    assert not reached, "a rejected workdir reached the worker"


def test_execute_passes_no_workdir_to_run(monkeypatch, tmp_path):
    calls = []

    def fake_run(*args, **kwargs):
        calls.append((args, kwargs))
        return SimpleNamespace(answer="a", seconds=0.0, first_token=0.0, cache_lines=[])

    monkeypatch.setattr(apu.run, "run", fake_run)
    monkeypatch.setattr("sys.stdin", io.StringIO(json.dumps(
        {"spec": {"name": "x"}, "prompt": "p", "harness": None, "base": str(tmp_path)})))
    monkeypatch.setattr(work.os, 'getpid', lambda: 900000002)
    monkeypatch.setattr(work.os, 'getpgrp', lambda: 900000002)
    monkeypatch.setattr(work.os, 'getsid', lambda pid: 900000002)
    monkeypatch.setattr('sys.argv', ['apu.work', '41', '42'])
    monkeypatch.setattr(work.os, 'write', lambda *args: None)
    monkeypatch.setattr(work.os, 'close', lambda *args: None)
    monkeypatch.setattr(work.threading, 'Thread', lambda **kw: SimpleNamespace(start=lambda: None))
    monkeypatch.setattr(harness, 'WORK_GROUP', False)
    def completed():
        raise InterruptedError()
    monkeypatch.setattr(signal, 'pause', completed)
    old = signal.getsignal(signal.SIGTERM)
    try:
        with pytest.raises(InterruptedError):
            work._execute()
    finally:
        signal.signal(signal.SIGTERM, old)
    (args, kwargs), = calls
    assert len(args) <= 3 and "workdir" not in kwargs, (args, kwargs)
