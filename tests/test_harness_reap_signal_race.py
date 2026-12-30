"""No thread signals the harness group after any thread has reaped its leader (secrev on apu #99).

supervise()'s timer thread checks returncode and then signals the group, while the main thread reaps the leader.
Between that check and the signal the main thread could reap, and the pid, so the group id, could then belong to
another process. The interleaving is forced here: a killpg spy, called by the timer thread after its returncode
check, releases the child (which waits for that), then holds the timer thread until the leader is reaped or 3 s
pass, and records which came first. Whether the leader is reaped is read from its Popen (returncode), so the test
needs no os.waitid and runs on a Python without it (CSO BLOCKING 2 on a0bdea1b). The spy sends nothing.
"""
import os
import subprocess
import sys
import threading
import time

import pytest

from apu import harness

_CHILD = ("import os, sys, time; sys.stdout.write('x'); sys.stdout.flush(); release = sys.argv[1]\n"
          "deadline = time.monotonic() + 30\n"
          "while not os.path.exists(release) and time.monotonic() < deadline:\n"
          "    time.sleep(0.01)\n")


def _recording_popen(made):
    real = subprocess.Popen

    class Recording(real):
        def __init__(self, *args, **kwargs):
            super().__init__(*args, **kwargs)
            made.append(self)
    return Recording


@pytest.mark.parametrize("retain", [
    pytest.param(True, id="waitid", marks=pytest.mark.skipif(not harness._can_retain(), reason="needs os.waitid")),
    pytest.param(False, id="no-waitid"),
])
def test_the_timer_never_signals_a_group_whose_leader_was_reaped(tmp_path, monkeypatch, retain):
    if not retain:
        monkeypatch.setattr(harness, "_can_retain", lambda: False)
    monkeypatch.setattr(harness, "WORK_GROUP", False)
    release = tmp_path / "release"
    made, order = [], []
    monkeypatch.setattr(harness.subprocess, "Popen", _recording_popen(made))

    def spy(pid, sig):
        if threading.current_thread() is threading.main_thread():
            return                              # _stop_group's own signals, after the run; not the race
        release.write_text("go")                # the child may exit now; at main the main thread then reaps it
        proc = made[0]
        deadline = time.monotonic() + 3.0
        while time.monotonic() < deadline and proc.returncode is None:
            time.sleep(0.01)
        order.append("after-reap" if proc.returncode is not None else "before-reap")

    monkeypatch.setattr(harness.os, "killpg", spy)
    adapter = harness.ClaudeCodeHarness()
    adapter.max_seconds = 0.2
    with pytest.raises(harness.HarnessError):
        adapter.supervise([sys.executable, "-c", _CHILD, str(release)], tmp_path, dict(os.environ), None)
    signalled_before_reap = bool(order and all(when == "before-reap" for when in order))
    assert signalled_before_reap, "a group signal went out after its leader was reaped"


def test_a_timer_after_the_reap_does_not_mark_a_finished_run_stopped(tmp_path, monkeypatch):
    # CSO NIT 6 on a0bdea1b: the timer firing between _reap and timer.cancel() must not set `stopped`, or a run
    # that finished reports "stopped after max_seconds". The reap is held until the timer thread has run.
    monkeypatch.setattr(harness, "WORK_GROUP", False)
    real_reap = harness._reap

    def reap_then_let_the_timer_fire(proc):
        returncode = real_reap(proc)
        deadline = time.monotonic() + 5.0
        while time.monotonic() < deadline and any(
                isinstance(t, threading.Timer) and t.is_alive() for t in threading.enumerate()):
            time.sleep(0.01)
        return returncode

    monkeypatch.setattr(harness, "_reap", reap_then_let_the_timer_fire)
    adapter = harness.ClaudeCodeHarness()
    adapter.max_seconds = 0.5
    stdout, _, returncode = adapter.supervise([sys.executable, "-c", "print('done')"], tmp_path, dict(os.environ), None)
    finished = bool(returncode == 0 and stdout.strip() == "done")
    assert finished, "a run that finished must not be reported as stopped"
