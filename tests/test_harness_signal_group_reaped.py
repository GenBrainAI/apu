"""harness._signal_group never group-signals a reaped child (CSO NIT on the signal-guard follow-up, harness.py:35).

Once a child is reaped its pid, and so its process-group id, may belong to another process. The guard's
`signal-owner` reason at harness.py's killpg must hold inside _signal_group itself, not only because every
caller happens to pass an unreaped Popen. The killpg spy sends nothing.
"""
import signal
import subprocess
import sys

import pytest

from apu import harness


def _spy(monkeypatch):
    calls = []
    monkeypatch.setattr(harness.os, "killpg", lambda pid, sig: calls.append((pid, sig)))
    monkeypatch.setattr(harness, "WORK_GROUP", False)
    return calls


def test_a_reaped_child_is_never_group_signalled(monkeypatch):
    proc = subprocess.Popen([sys.executable, "-c", "pass"], start_new_session=True)
    proc.wait()
    calls = _spy(monkeypatch)
    harness._signal_group(proc, signal.SIGTERM)
    harness._signal_group(proc, signal.SIGKILL)
    never_signalled = bool(calls == [])
    assert never_signalled, "a reaped child's group must not be signalled"


def test_the_killpg_spy_sees_an_unreaped_child(monkeypatch):
    proc = subprocess.Popen([sys.executable, "-c", "import time; time.sleep(60)"], start_new_session=True)
    try:
        calls = _spy(monkeypatch)
        harness._signal_group(proc, signal.SIGTERM)
        seen_once = bool(calls == [(proc.pid, signal.SIGTERM)])
        assert seen_once, "the spy must see the unreaped child's group"
    finally:
        proc.kill()
        proc.wait()


# The reaped check must not cost the group cleanup: a leader that exits on SIGTERM inside the grace period, with a
# grandchild that ignores SIGTERM, still gets its group SIGKILLed by _stop_group (folding the check alone, with
# wait() reaping the leader in the grace, let that grandchild run on). The grandchild holds the stdout pipe, so EOF
# on it shows every member is gone; it exits by itself after 5 s, so a failing run leaves nothing behind.
_LEADER = r'''
import os, signal, subprocess, sys, time
subprocess.Popen([sys.executable, "-c",
    "import signal, sys, time; signal.signal(signal.SIGTERM, signal.SIG_IGN); sys.stdout.write('g\\n'); sys.stdout.flush(); time.sleep(5)"])
signal.signal(signal.SIGTERM, lambda *a: os._exit(0))
sys.stdout.write("l\n"); sys.stdout.flush()
time.sleep(30)
'''


def _group_gone_after_stop(monkeypatch):
    import select
    monkeypatch.setattr(harness, "WORK_GROUP", False)
    monkeypatch.setattr(harness, "CHILD_GRACE", 1.0)
    proc = subprocess.Popen([sys.executable, "-c", _LEADER], stdout=subprocess.PIPE, start_new_session=True)
    try:
        ready = sorted([proc.stdout.readline(), proc.stdout.readline()])
        harness._stop_group(proc)
        readable, _, _ = select.select([proc.stdout], [], [], 1.5)
        return bool(ready == [b"g\n", b"l\n"] and readable and proc.stdout.read() == b"")
    finally:
        proc.stdout.close()


def test_stop_group_kills_a_term_ignoring_grandchild_after_its_leader_exits(monkeypatch):
    gone = _group_gone_after_stop(monkeypatch)
    assert gone, "a grandchild that ignores SIGTERM must not outlive _stop_group"


def test_stop_group_kills_it_without_waitid_too(monkeypatch):
    monkeypatch.setattr(harness, "_can_retain", lambda: False)  # a Python without os.waitid (macOS before 3.13)
    gone = _group_gone_after_stop(monkeypatch)
    assert gone, "without waitid, a grandchild that ignores SIGTERM must not outlive _stop_group"


def test_without_waitid_no_group_is_signalled_after_the_reap(monkeypatch):
    # CSO-CHANGES on 027f21c: a group id is reserved only while a member lives, so once the leader is reaped an
    # empty group's number can belong to a new session leader. Without os.waitid, _stop_group must still send
    # every group signal before its reap. The leader exits at once; the spy records whether it was reaped yet.
    monkeypatch.setattr(harness, "_can_retain", lambda: False)
    monkeypatch.setattr(harness, "WORK_GROUP", False)
    monkeypatch.setattr(harness, "CHILD_GRACE", 0.3)
    proc = subprocess.Popen([sys.executable, "-c", "pass"], start_new_session=True)
    seen = []
    monkeypatch.setattr(harness.os, "killpg", lambda pid, sig: seen.append((sig, proc.returncode)))
    harness._stop_group(proc)
    before_reap = bool(seen and all(returncode is None for _, returncode in seen))
    assert before_reap, "without waitid, every group signal must precede the reap"


@pytest.mark.skipif(not harness._can_retain(), reason="needs os.waitid; macOS Python before 3.13 has none, and test_without_waitid_no_group_is_signalled_after_the_reap covers that path")
def test_a_leader_reaped_behind_popen_is_not_group_signalled(monkeypatch):
    # CSO NIT at ef5e644: if something other than this Popen reaps the leader, waitid raises ChildProcessError and
    # returncode is still None. _wait_unreaped must poll() then (CPython sets returncode on ECHILD), so the group
    # SIGKILL that follows sees a reaped leader and is not sent.
    import os
    monkeypatch.setattr(harness, "WORK_GROUP", False)
    monkeypatch.setattr(harness, "CHILD_GRACE", 0.3)
    proc = subprocess.Popen([sys.executable, "-c", "pass"], start_new_session=True)
    os.waitpid(proc.pid, 0)  # reaped behind Popen's back: proc.returncode stays None
    sent = []
    monkeypatch.setattr(harness.os, "killpg", lambda pid, sig: sent.append(sig))
    harness._stop_group(proc)
    no_kill_after_reap = bool(signal.SIGKILL not in sent)
    assert no_kill_after_reap, "a leader reaped behind Popen must not have its group SIGKILLed"


@pytest.mark.skipif(not harness._can_retain(), reason="needs os.waitid; macOS Python before 3.13 has none, and test_without_waitid_no_group_is_signalled_after_the_reap covers that path")
def test_a_leader_reaped_behind_popen_gets_no_first_term(monkeypatch):
    # ceo after #99: a leader reaped behind its Popen before _stop_group starts (returncode still None) must not get
    # even the first group SIGTERM: its pid, and so its group id, may already belong to another process.
    import os
    monkeypatch.setattr(harness, "WORK_GROUP", False)
    monkeypatch.setattr(harness, "CHILD_GRACE", 0.3)
    proc = subprocess.Popen([sys.executable, "-c", "pass"], start_new_session=True)
    os.waitpid(proc.pid, 0)  # reaped behind Popen's back: proc.returncode stays None
    sent = []
    monkeypatch.setattr(harness.os, "killpg", lambda pid, sig: sent.append(sig))
    harness._stop_group(proc)
    no_signal_after_reap = bool(sent == [])
    assert no_signal_after_reap, "a leader reaped behind Popen must get no group signal at all"


_EXITED_LEADER = r'''
import subprocess, sys
subprocess.Popen([sys.executable, "-c",
    "import signal, sys, time; signal.signal(signal.SIGTERM, signal.SIG_IGN); sys.stdout.write('g\\n'); sys.stdout.flush(); time.sleep(5)"])
sys.stdout.write("l\n"); sys.stdout.flush()
'''


@pytest.mark.skipif(not harness._can_retain(), reason="needs os.waitid; macOS Python before 3.13 has none, and test_without_waitid_no_group_is_signalled_after_the_reap covers that path")
def test_an_exited_unreaped_leader_still_gets_its_group_stopped(monkeypatch):
    # Known-negative for the first-TERM check: a leader that has exited but is not reaped (a zombie) still holds its
    # group id, and its group may hold a TERM-ignoring member. Checking with proc.poll() would reap it and skip the
    # group kill; the check must not reap.
    import os
    import select
    import time
    monkeypatch.setattr(harness, "WORK_GROUP", False)
    monkeypatch.setattr(harness, "CHILD_GRACE", 0.5)
    proc = subprocess.Popen([sys.executable, "-c", _EXITED_LEADER], stdout=subprocess.PIPE, start_new_session=True)
    try:
        ready = sorted([proc.stdout.readline(), proc.stdout.readline()])
        deadline = time.monotonic() + 10
        while os.waitid(os.P_PID, proc.pid, os.WEXITED | os.WNOHANG | os.WNOWAIT) is None:
            if time.monotonic() > deadline:
                break
            time.sleep(0.02)                    # wait for the leader to exit, without reaping it
        harness._stop_group(proc)
        readable, _, _ = select.select([proc.stdout], [], [], 1.5)
        gone = bool(ready == [b"g\n", b"l\n"] and readable and proc.stdout.read() == b"")
    finally:
        proc.stdout.close()
    assert gone, "an exited leader's TERM-ignoring group member must not outlive _stop_group"


def test_a_second_ctrl_c_during_the_first_term_still_kills_and_reaps(monkeypatch):
    # CSO NIT 4 on a0bdea1b: an interrupt while the first SIGTERM is being sent must not skip the group SIGKILL or the
    # reap. The first TERM raises KeyboardInterrupt here; the SIGKILL is real and reaches this test's own child.
    monkeypatch.setattr(harness, "WORK_GROUP", False)
    monkeypatch.setattr(harness, "CHILD_GRACE", 0.3)
    real_signal_group = harness._signal_group
    sent = []

    def interrupted_term(proc, sig):
        sent.append(sig)
        if sig == signal.SIGTERM:
            raise KeyboardInterrupt
        real_signal_group(proc, sig)

    monkeypatch.setattr(harness, "_signal_group", interrupted_term)
    proc = subprocess.Popen([sys.executable, "-c", "import time; time.sleep(30)"], start_new_session=True)
    try:
        with pytest.raises(KeyboardInterrupt):
            harness._stop_group(proc)
        killed_and_reaped = bool(signal.SIGKILL in sent and proc.returncode is not None)
    finally:
        if proc.returncode is None:
            proc.kill()
            proc.wait()
    assert killed_and_reaped, "an interrupted first SIGTERM must still be followed by the SIGKILL and the reap"
