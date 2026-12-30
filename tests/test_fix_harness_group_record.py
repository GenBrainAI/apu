"""fix-loop harness-group r3.

(1) When the goal group is SIGKILLed from outside, the worker's stop_child finds the goal child already dead, and at
    8b61764 it killed the recorded harness group only on its own SIGKILL fallback: claude's group survived (it died
    at 1956a6c, when it shared the goal's group). stop_child must kill the recorded group on every path.
(2) So that this never signals a reused process group, the harness removes its group record once it has reaped its
    own group: a normal finish, or a stop, leaves no record behind.
"""

from __future__ import annotations

import os
import signal
import subprocess
import sys
import threading
import time
from pathlib import Path

import pytest

from apu import harness, work
from cooperative_group_fixture import alive, cooperative_stub, request_stop

GIT_ENV = {**os.environ, "GIT_AUTHOR_NAME": "t", "GIT_AUTHOR_EMAIL": "t@t", "GIT_COMMITTER_NAME": "t", "GIT_COMMITTER_EMAIL": "t@t"}
pytestmark = pytest.mark.skipif(sys.platform == "win32", reason="POSIX process groups and signals")
# os.waitid exists on Linux and on macOS from Python 3.13; without it apu work refuses at start
# (tests/test_work_darwin_needs_waitid.py) and execute() refuses as the backstop, so this cannot run.
needs_waitid = pytest.mark.skipif(not hasattr(os, "waitid"), reason="needs os.waitid (Python 3.13+ on macOS); "
                                   "apu work refuses without it, see test_work_darwin_needs_waitid")

ANSWER = """echo '{"type": "result", "is_error": false, "result": "ok"}'"""
SPEC = {"name": "x", "model": {"provider": "anthropic", "id": "claude-opus-5-5"}, "repos": []}


def spec_with_repo(tmp: Path) -> dict:
    src = tmp / "r-src"
    src.mkdir()
    (src / "README").write_text("r\n")
    for cmd in (["init", "-q", "-b", "main"], ["add", "."], ["commit", "-q", "-m", "init"]):
        subprocess.run(["git", *cmd], cwd=src, check=True, env=GIT_ENV)
    bare = tmp / "r.git"
    subprocess.run(["git", "clone", "-q", "--bare", str(src), str(bare)], check=True)
    return {**SPEC, "name": "echoer", "harness": {"name": "claude-code"}, "repos": [{"url": bare.as_uri(), "ref": "main"}]}


def read_pid(path: Path, timeout: float = 30) -> int:
    deadline = time.monotonic() + timeout
    while not (path.exists() and path.read_text().strip()) and time.monotonic() < deadline:
        time.sleep(0.05)
    pid = int(path.read_text())
    assert pid > 1, "invalid fixture process ID"
    return pid


def stub(tmp: Path, body: str) -> Path:
    stubs = tmp / "bin"
    stubs.mkdir()
    (stubs / "claude").write_text("#!/bin/sh\n" + body + "\n")
    (stubs / "claude").chmod(0o755)
    return stubs


@needs_waitid
def test_goal_group_sigkilled_from_outside_then_stop_child_ends_claude_and_its_grandchild(tmp_path, monkeypatch):
    monkeypatch.setenv("PATH", f"{cooperative_stub(tmp_path, grandchild=True)}{os.pathsep}{os.environ['PATH']}")
    monkeypatch.setenv("TMPDIR", str(tmp_path))
    monkeypatch.setenv("APU_CACHE", str(tmp_path / "cache"))
    goal = {"ref": "Q:1", "worker": "w/1", "lease_expires": time.time() + 3600}
    outcome: list[BaseException] = []

    def drive():
        try:
            work.execute(spec_with_repo(tmp_path), tmp_path, None, "hi", None, goal, heartbeat=3600, timeout=60)
        except BaseException as exc:  # noqa: BLE001  the WorkError for the killed child is expected
            outcome.append(exc)
    owned, created = [], threading.Event()
    real_popen = subprocess.Popen
    def capture_goal(*args, **kwargs):
        proc = real_popen(*args, **kwargs)  # launch: the real Popen, passing through the argv apu itself launches
        if args and args[0][:3] == [sys.executable, '-m', 'apu.work'] and kwargs.get('start_new_session'):
            owned.append(proc)
            created.set()
        return proc
    monkeypatch.setattr(subprocess, 'Popen', capture_goal)
    worker = threading.Thread(target=drive, daemon=True)
    worker.start()
    try:
        assert created.wait(timeout=120) and len(owned) == 1, 'owned goal process was not observed'
        goal_proc = owned[0]
        claude, grand = read_pid(tmp_path / "claude.pid"), read_pid(tmp_path / "grandchild.pid")
        assert read_pid(tmp_path / 'parent.pid') == goal_proc.pid, 'fixture parent is not the owned goal'
        assert os.getpgid(claude) == goal_proc.pid, 'harness must inherit held anchor group before fault'
        # Deliberate crash of our owned goal, not teardown or a marker-derived
        # group signal. Its harness is already in a separate session.
        goal_proc.kill()
        worker.join(timeout=30)
        assert not worker.is_alive()
        assert goal_proc.returncode == -signal.SIGKILL, 'owned goal did not receive the intended fault'
        assert outcome and isinstance(outcome[0], work.WorkError), outcome
        deadline = time.monotonic() + 3
        while time.monotonic() < deadline and (alive(claude) or alive(grand)):
            time.sleep(0.05)
        assert not alive(claude) and not alive(grand), "claude or its grandchild outlived the goal group's SIGKILL"
    finally:
        request_stop(tmp_path)
        worker.join(timeout=120)
        assert not worker.is_alive(), 'worker did not finish cooperative fixture cleanup'


def test_a_normal_finish_leaves_no_group_record(tmp_path, monkeypatch):
    record = tmp_path / "harness-group"
    monkeypatch.setenv(harness.GROUP_FILE_ENV, str(record))
    stubs = stub(tmp_path, ANSWER)
    monkeypatch.setenv("PATH", f"{stubs}{os.pathsep}{os.environ['PATH']}")
    assert harness.ClaudeCodeHarness().run("p", tmp_path, SPEC, tmp_path / ".mcp.json") == "ok"
    assert not record.exists(), "the harness group record outlived the reaped harness"


def test_a_stopped_harness_leaves_no_group_record(tmp_path, monkeypatch):
    from harness_deadline_fixture import observed_deadline, stub as deadline_stub
    record = tmp_path / "harness-group"
    monkeypatch.setenv(harness.GROUP_FILE_ENV, str(record))
    monkeypatch.setenv("PATH", f"{deadline_stub(tmp_path)}{os.pathsep}{os.environ['PATH']}")
    h = harness.ClaudeCodeHarness()
    h.max_seconds = 1
    with observed_deadline(tmp_path, monkeypatch) as scene:
        with pytest.raises(harness.HarnessError, match="max_seconds"):
            h.run("p", tmp_path, SPEC, tmp_path / ".mcp.json")
        scene.assert_clean()
        assert not record.exists(), "the harness group record outlived the stopped harness"
