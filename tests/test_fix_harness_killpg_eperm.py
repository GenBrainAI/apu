"""fix-loop harness-killpg-eperm: on macOS a group with no live member is a clean no-op, not a PermissionError.

cycle-7 Mac report (2026-11-21, macOS 27, Python 3.14.5): killpg of a process group whose members have all exited,
while the leader is still an unreaped zombie, fails with EPERM on macOS (Linux delivers it and returns 0).
apu/harness.py _signal_group caught only ProcessLookupError, so a SIGTERM, SIGHUP or Ctrl-C of `apu run`, with a
harness that exits inside the grace, ended in a PermissionError traceback and exit 1 instead of the clean stop
(exit 128+n). The max_seconds timer's group SIGKILL could hit it as well. secrev's triage:
seeds/secrev/cycle7-apu-killpg-eperm.md (board).

The macOS answer is reproduced on Linux with tests/macos_killpg_eperm (EPERM when every member of the target group
is a zombie, the real signal otherwise). Its own known-negative is the first test here.

The goal, on every platform: no group signal after a reap; a grandchild that ignores SIGTERM still dies; a group
whose members have all exited is a no-op; and an EPERM while the leader still runs is still raised.
"""
import importlib.util
import os
from pathlib import Path
import signal
import subprocess
import sys
import time

import pytest
import yaml

from apu import harness
from quiet_env import QuietEnv, quiet_start

ROOT = Path(__file__).resolve().parent.parent
STANDIN_DIR = Path(__file__).resolve().parent / "macos_killpg_eperm"
pytestmark = pytest.mark.skipif(sys.platform == "win32", reason="POSIX process groups and signals")
linux_proc = pytest.mark.skipif(not (sys.platform == "linux" and os.path.isdir("/proc")),
                                reason="the macOS stand-in reads /proc (Linux); macOS itself answers EPERM natively")
can_retain = pytest.mark.skipif(not harness._can_retain(), reason="needs os.waitid; the no-waitid path has its own test")


def _standin():
    spec = importlib.util.spec_from_file_location("macos_killpg_eperm_standin", STANDIN_DIR / "sitecustomize.py")
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def _state(pid):
    with open(f"/proc/{pid}/stat", "rb") as stat:
        return stat.read().rsplit(b")", 1)[1].split()[0]


def _exited_unreaped(seconds=10):
    """A leader in its own session that has exited and is still unreaped: its group holds only a zombie."""
    proc = subprocess.Popen([sys.executable, "-c", "pass"], start_new_session=True)
    deadline = time.monotonic() + seconds
    while _state(proc.pid) != b"Z":
        assert time.monotonic() < deadline, "the leader did not exit"
        time.sleep(0.02)
    return proc


def _use_standin(monkeypatch, grace=0.2):
    sent = []
    standin = _standin()

    def killpg(pgid, sig):
        sent.append(sig)
        return standin.killpg(pgid, sig)

    monkeypatch.setattr(harness.os, "killpg", killpg)
    monkeypatch.setattr(harness, "WORK_GROUP", False)
    monkeypatch.setattr(harness, "CHILD_GRACE", grace)
    return sent


@linux_proc
def test_the_standin_answers_as_macos_does():
    standin = _standin()
    proc = _exited_unreaped()
    try:
        with pytest.raises(PermissionError):
            standin.killpg(proc.pid, 0)  # a group of zombies only: macOS refuses
    finally:
        proc.wait()
    with pytest.raises(ProcessLookupError):
        standin.killpg(proc.pid, 0)  # reaped: the group is gone, as on every platform
    live = subprocess.Popen([sys.executable, "-c", "import time; time.sleep(30)"], start_new_session=True)
    try:
        delivered = standin.killpg(live.pid, 0)  # a live member: the real signal, unchanged
        diagnostic_ok = bool(delivered is None)
        assert diagnostic_ok, "the stand-in must pass a live group's signal through"
    finally:
        live.kill()
        live.wait()


@linux_proc
@can_retain
def test_stop_group_of_a_group_with_no_live_member_is_a_clean_no_op(monkeypatch):
    sent = _use_standin(monkeypatch)
    proc = _exited_unreaped()
    harness._stop_group(proc)  # raised PermissionError on macOS: the apu run Ctrl-C traceback
    diagnostic_ok = bool(proc.returncode == 0)
    assert diagnostic_ok, "the leader must be reaped once its empty group is stopped"
    diagnostic_ok = bool(sent and sent[0] == signal.SIGTERM)
    assert diagnostic_ok, "the group must still be asked first"


@linux_proc
def test_stop_group_without_waitid_is_a_clean_no_op_and_signals_nothing_after_the_reap(monkeypatch):
    monkeypatch.setattr(harness, "_can_retain", lambda: False)  # macOS Python before 3.13
    sent = _use_standin(monkeypatch)
    proc = _exited_unreaped()
    harness._stop_group(proc)
    diagnostic_ok = bool(proc.returncode == 0)
    assert diagnostic_ok, "the leader must be reaped once its empty group is stopped"
    diagnostic_ok = bool(sent == [signal.SIGTERM])
    assert diagnostic_ok, "after the empty group's EPERM the leader is reaped, so no later group signal is sent"


@linux_proc
@pytest.mark.parametrize("retain", [True, False], ids=["waitid", "no-waitid"])
def test_the_timers_group_kill_of_an_empty_group_is_a_no_op(monkeypatch, retain):
    if retain and not harness._can_retain():
        pytest.skip("needs os.waitid")
    if not retain:
        monkeypatch.setattr(harness, "_can_retain", lambda: False)
    _use_standin(monkeypatch)
    proc = _exited_unreaped()
    try:
        harness._signal_group(proc, signal.SIGKILL)  # supervise's max_seconds stop() makes exactly this call
    finally:
        proc.wait()


@can_retain
@pytest.mark.parametrize("late", [0, 3])
def test_an_eperm_for_a_leader_whose_end_is_reported_a_moment_later_is_accepted(monkeypatch, late):
    # macOS answers EPERM for a leader that is ending, some milliseconds before waitid reports the end.
    proc = subprocess.Popen([sys.executable, "-c", "import sys; sys.stdin.read()"], stdin=subprocess.PIPE,
                            start_new_session=True)
    waitid, left = os.waitid, []

    def ending(pgid, sig):
        proc.stdin.close()
        waitid(os.P_PID, proc.pid, os.WEXITED | os.WNOWAIT)  # exited, retained
        left.extend(range(late))
        raise PermissionError(1, "Operation not permitted")

    monkeypatch.setattr(harness, "WORK_GROUP", False)
    try:
        monkeypatch.setattr(harness.os, "killpg", ending)
        monkeypatch.setattr(harness.os, "waitid", lambda *args: left.pop() and None if left else waitid(*args))
        harness._signal_group(proc, signal.SIGTERM)
        retained = proc.returncode is None
        assert retained, "the leader must be looked at, not reaped"
    finally:
        monkeypatch.undo()
        if proc.poll() is None:
            proc.kill()
        proc.wait()


def test_known_negative_an_eperm_while_the_leader_runs_is_still_raised(monkeypatch):
    # A refusal that does not come from an empty group must not be swallowed: here the leader is alive.
    def refuse(pgid, sig):
        raise PermissionError(1, "Operation not permitted")

    monkeypatch.setattr(harness.os, "killpg", refuse)
    monkeypatch.setattr(harness, "WORK_GROUP", False)
    proc = subprocess.Popen([sys.executable, "-c", "import time; time.sleep(30)"], start_new_session=True)
    try:
        with pytest.raises(PermissionError):
            harness._signal_group(proc, signal.SIGTERM)
        diagnostic_ok = bool(proc.returncode is None)
        assert diagnostic_ok, "a running leader must not be reaped by the refusal check"
    finally:
        proc.kill()
        proc.wait()


_LEADER_WITH_MEMBER = r'''
import subprocess, sys
subprocess.Popen([sys.executable, "-c", "import sys, time; sys.stdout.write('m\\n'); sys.stdout.flush(); time.sleep(3)"])
'''


@linux_proc
@pytest.mark.parametrize("retain", [True, False], ids=["waitid", "no-waitid"])
def test_pinned_an_eperm_once_the_leader_has_exited_is_accepted_even_with_a_member_left(monkeypatch, retain):
    # The chosen rule (ceo 2026-11-21): EPERM counts as "group over" only while the leader is our exited,
    # unreaped zombie. A member the kernel would not let us signal (another uid) cannot be killed by apu whatever
    # it does with the errno, and macOS gives no portable way to list a group's members, so this is accepted, not
    # raised; research.md records the limit. The member here exits by itself after 3 s.
    if retain and not harness._can_retain():
        pytest.skip("needs os.waitid")
    if not retain:
        monkeypatch.setattr(harness, "_can_retain", lambda: False)

    def refuse(pgid, sig):
        raise PermissionError(1, "Operation not permitted")

    monkeypatch.setattr(harness, "WORK_GROUP", False)
    proc = subprocess.Popen([sys.executable, "-c", _LEADER_WITH_MEMBER], stdout=subprocess.PIPE, start_new_session=True)
    try:
        diagnostic_ok = bool(proc.stdout.readline() == b"m\n")
        assert diagnostic_ok, "setup: the member must have started"
        deadline = time.monotonic() + 10
        while _state(proc.pid) != b"Z":
            assert time.monotonic() < deadline, "setup: the leader did not exit"
            time.sleep(0.02)
        monkeypatch.setattr(harness.os, "killpg", refuse)
        harness._signal_group(proc, signal.SIGKILL)  # accepted: the leader has exited
    finally:
        proc.stdout.close()
        proc.wait()


@linux_proc
@pytest.mark.parametrize("retain", [True, False], ids=["waitid", "no-waitid"])
def test_a_term_ignoring_grandchild_still_dies_under_the_standin(monkeypatch, retain):
    import test_harness_signal_group_reaped as reaped
    if retain and not harness._can_retain():
        pytest.skip("needs os.waitid")
    if not retain:
        monkeypatch.setattr(harness, "_can_retain", lambda: False)
    sent = _use_standin(monkeypatch, grace=1.0)
    gone = reaped._group_gone_after_stop(monkeypatch)  # a live member: killpg is delivered, never EPERM
    assert gone, "a grandchild that ignores SIGTERM must not outlive _stop_group"
    diagnostic_ok = bool(signal.SIGKILL in sent)
    assert diagnostic_ok, "the group SIGKILL must still be sent, not skipped"


def _spec(tmp: Path) -> Path:
    env = QuietEnv({**os.environ, "GIT_AUTHOR_NAME": "t", "GIT_AUTHOR_EMAIL": "t@t", "GIT_COMMITTER_NAME": "t",
                    "GIT_COMMITTER_EMAIL": "t@t"})
    src = tmp / "r-src"
    src.mkdir()
    (src / "README").write_text("r\n")
    with quiet_start():
        for cmd in (["init", "-q", "-b", "main"], ["add", "."], ["commit", "-q", "-m", "init"]):
            subprocess.run(["git", *cmd], cwd=src, check=True, env=env)
    bare = tmp / "r.git"
    with quiet_start():
        subprocess.run(["git", "clone", "-q", "--bare", str(src), str(bare)], check=True)
    spec = tmp / "agent.yaml"
    spec.write_text(yaml.safe_dump({"name": "echoer", "model": {"provider": "anthropic", "id": "claude-opus-5-5"},
                                    "harness": {"name": "claude-code"}, "repos": [{"url": bare.as_uri(), "ref": "main"}]}))
    return spec


@pytest.mark.parametrize("how", ["SIGTERM", "SIGHUP", "SIGINT"])
def test_apu_run_stopped_by_a_signal_stops_cleanly_not_with_a_permission_traceback(tmp_path, how):
    # The user's path: `apu run` with a harness that exits inside the grace, stopped by SIGTERM. On macOS the
    # group SIGKILL after the grace meets a zombie-only group; on Linux the stand-in answers as macOS does.
    from cooperative_group_fixture import alive, cooperative_stub, request_stop
    stubs = cooperative_stub(tmp_path, grandchild=True)
    spec = _spec(tmp_path)
    (tmp_path / "tmproot").mkdir()
    log = tmp_path / "apu.log"
    path = os.pathsep.join([str(STANDIN_DIR), str(ROOT), os.environ.get("PYTHONPATH", "")])
    env = QuietEnv({**os.environ, "PATH": f"{stubs}{os.pathsep}{os.environ['PATH']}", "TMPDIR": str(tmp_path / "tmproot"),
                    "APU_CACHE": str(tmp_path / "cache"), "APU_HOME": str(tmp_path / "apu-home"), "PYTHONPATH": path,
                    "APU_EPERM_STANDIN_LOG": str(tmp_path / "eperm.log")})
    sig = getattr(signal, how)
    with open(log, "wb") as sink:
        with quiet_start():
            apu = subprocess.Popen([sys.executable, "-m", "apu", "run", str(spec), "--prompt", "hi"], cwd=ROOT, env=env,
                                   stdout=subprocess.DEVNULL, stderr=sink, start_new_session=True)
    try:
        deadline = time.monotonic() + 30
        while not ((tmp_path / "claude.pid").exists() and (tmp_path / "grandchild.pid").exists()):
            assert time.monotonic() < deadline, "the harness stub did not start"
            time.sleep(0.05)
        claude = int((tmp_path / "claude.pid").read_text())
        grand = int((tmp_path / "grandchild.pid").read_text())
        apu.send_signal(sig)
        code = apu.wait(timeout=30)
        text = log.read_text(errors="replace")
        diagnostic_ok = bool("PermissionError" not in text)
        assert diagnostic_ok, "apu run must stop without a PermissionError"
        if sys.platform == "linux":
            refusals = (tmp_path / "eperm.log").read_text() if (tmp_path / "eperm.log").exists() else ""
            diagnostic_ok = bool(refusals.strip())
            assert diagnostic_ok, "the macOS answer (EPERM for a group with no live member) was never given"
        if how == "SIGINT":
            # run-ctrl-c (ceo 2026-11-21, after this file's stage-2 ACCEPT): a Ctrl-C of `apu run` exits 130 with one
            # line. Until then this branch pinned "ends by KeyboardInterrupt as on Linux"; that Linux behaviour is
            # what run-ctrl-c changes, so the expectation moves with it.
            diagnostic_ok = bool(code == 130 and "Traceback" not in text and "KeyboardInterrupt" not in text)
            assert diagnostic_ok, "apu run stopped by SIGINT must exit 130 without a traceback"
        else:
            diagnostic_ok = bool(code == 128 + sig and "Traceback" not in text)
            assert diagnostic_ok, "apu run stopped by SIGTERM or SIGHUP must exit 128+n without a traceback"
        deadline = time.monotonic() + 10
        while any(alive(p) for p in (claude, grand)) and time.monotonic() < deadline:
            time.sleep(0.05)
        diagnostic_ok = bool(not any(alive(p) for p in (claude, grand)))
        assert diagnostic_ok, "the harness and what it started must be gone"
    finally:
        request_stop(tmp_path)
        if apu.poll() is None:
            apu.terminate()
        apu.wait(timeout=60)
