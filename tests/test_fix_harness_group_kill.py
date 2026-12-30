"""fix-loop harness-group r2 (team-apuq's measured NIT on apu#26 @5ec096a, and what it implies).

5ec096a starts `claude` in its own session, so signals aimed at apu's process group no longer reach it:
- `apu work`: stop_child's SIGKILL fallback (killpg of the goal child's group) bypasses the goal child's own cleanup,
  and claude and what it started are orphaned and keep running (they died on main, sharing the goal's group);
- `apu run`: a terminal hangup (SIGHUP to apu's group) kills apu without cleanup and leaves claude running; a
  SIGTERM to apu alone did that on main too.
In each case claude and what it started must be gone within the grace.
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
import yaml

from apu import work, harness
from cooperative_group_fixture import alive, cooperative_stub, request_stop
from quiet_env import QuietEnv, quiet_start

ROOT = Path(__file__).resolve().parent.parent
GIT_ENV = QuietEnv({**os.environ, "GIT_AUTHOR_NAME": "t", "GIT_AUTHOR_EMAIL": "t@t", "GIT_COMMITTER_NAME": "t", "GIT_COMMITTER_EMAIL": "t@t"})
pytestmark = pytest.mark.skipif(sys.platform == "win32", reason="POSIX process groups and signals")
# os.waitid exists on Linux and on macOS from Python 3.13; without it apu work refuses at start
# (tests/test_work_darwin_needs_waitid.py) and execute() refuses as the backstop, so this cannot run.
needs_waitid = pytest.mark.skipif(not hasattr(os, "waitid"), reason="needs os.waitid (Python 3.13+ on macOS); "
                                   "apu work refuses without it, see test_work_darwin_needs_waitid")



def spec_dict(tmp: Path) -> dict:
    src = tmp / "r-src"
    src.mkdir()
    (src / "README").write_text("r\n")
    with quiet_start():
        for cmd in (["init", "-q", "-b", "main"], ["add", "."], ["commit", "-q", "-m", "init"]):
            subprocess.run(["git", *cmd], cwd=src, check=True, env=GIT_ENV)
    bare = tmp / "r.git"
    with quiet_start():
        subprocess.run(["git", "clone", "-q", "--bare", str(src), str(bare)], check=True)
    return {"name": "echoer", "model": {"provider": "anthropic", "id": "claude-opus-5-5"},
            "harness": {"name": "claude-code"}, "repos": [{"url": bare.as_uri(), "ref": "main"}]}


def gone_within(pids: list[int], seconds: float) -> list[int]:
    deadline = time.monotonic() + seconds
    while time.monotonic() < deadline and any(alive(p) for p in pids):
        time.sleep(0.05)
    return [p for p in pids if alive(p)]


def read_pid(path: Path, timeout: float = 30) -> int:
    deadline = time.monotonic() + timeout
    while not (path.exists() and path.read_text().strip()) and time.monotonic() < deadline:
        time.sleep(0.05)
    return int(path.read_text())


def claude_stub(tmp: Path) -> Path:
    return cooperative_stub(tmp, grandchild=True)


def cleanup(proc, *observed_pids):
    request_stop(proc._apu_test_root)
    proc.wait(timeout=120)


@needs_waitid
def test_stop_child_sigkill_fallback_also_ends_claude_and_what_it_started(tmp_path, monkeypatch):
    # The goal child is stopped (SIGSTOP) so it cannot handle stop_child's SIGTERM: stop_child must fall back to
    # SIGKILL after its 3 s grace, which is the path team-apuq measured.
    monkeypatch.setenv("PATH", f"{claude_stub(tmp_path)}{os.pathsep}{os.environ['PATH']}")
    monkeypatch.setenv("TMPDIR", str(tmp_path))
    monkeypatch.setenv("APU_CACHE", str(tmp_path / "cache"))
    goal = {"ref": "Q:1", "worker": "w/1", "lease_expires": time.time() + 3600}
    outcome: list[BaseException] = []

    spec = spec_dict(tmp_path)
    owned = []
    real_popen = subprocess.Popen

    def capture_goal(*args, **kwargs):
        proc = real_popen(*args, **kwargs)  # launch: the real Popen, passing through the argv apu itself launches
        if args[0][:3] == [sys.executable, '-m', 'apu.work']:
            owned.append(proc)
        return proc

    monkeypatch.setattr(work.subprocess, 'Popen', capture_goal)

    def drive():
        try:
            work.execute(spec, tmp_path, None, "hi", None, goal, heartbeat=3600, timeout=8)
        except BaseException as exc:  # noqa: BLE001  the timeout WorkError is expected
            outcome.append(exc)
    worker = threading.Thread(target=drive)
    worker.start()
    claude = grand = 0
    try:
        claude, grand = read_pid(tmp_path / "claude.pid"), read_pid(tmp_path / "grandchild.pid")
        assert owned, "goal Popen was not captured"
        assert os.getpgid(claude) == owned[0].pid, "harness must inherit the held anchor group"
        assert owned[0].poll() is None, "goal exited before stop"
        try:
            owned[0].send_signal(signal.SIGSTOP)  # the goal child hangs before the timeout
        except ProcessLookupError:
            pytest.fail("the goal child ended before it could be stopped: the fallback path was not exercised")
        worker.join(timeout=30)
        assert not worker.is_alive()
        assert owned[0].returncode == -signal.SIGKILL, "SIGKILL fallback was not exercised"
        assert outcome and isinstance(outcome[0], work.WorkError) and "timed out" in str(outcome[0])
        assert gone_within([claude, grand], 10) == [], "claude or its grandchild outlived stop_child's SIGKILL"
        # The worker's group-file setting is for the goal child only: claude never sees it.
        assert (tmp_path / "claude-group-env").read_text().strip() == "unset"
    finally:
        request_stop(tmp_path)
        if worker.is_alive():
            if owned:
                owned[0].send_signal(signal.SIGCONT)
            worker.join(timeout=120)
        assert not worker.is_alive()


@pytest.mark.parametrize("how", ["SIGHUP to apu's process group (a terminal hangup)", "SIGTERM to apu alone"])
def test_apu_run_stopped_by_hangup_or_sigterm_ends_claude_and_what_it_started(tmp_path, how):
    stubs = claude_stub(tmp_path)
    spec = tmp_path / "agent.yaml"
    spec.write_text(yaml.safe_dump(spec_dict(tmp_path)))
    (tmp_path / "tmproot").mkdir()
    env = QuietEnv({**os.environ, "PATH": f"{stubs}{os.pathsep}{os.environ['PATH']}", "TMPDIR": str(tmp_path / "tmproot"),
                    "APU_CACHE": str(tmp_path / "cache"), "APU_HOME": str(tmp_path / "apu-home")})
    with quiet_start():
        apu = subprocess.Popen([sys.executable, "-m", "apu", "run", str(spec), "--prompt", "hi"], cwd=ROOT, env=env,
                               stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, start_new_session=True)
    apu._apu_test_root = tmp_path
    claude = grand = 0
    try:
        claude, grand = read_pid(tmp_path / "claude.pid"), read_pid(tmp_path / "grandchild.pid")
        if how.startswith("SIGHUP"):
            os.killpg(apu.pid, signal.SIGHUP)  # signal-owner: this test's own real Popen (the file patches Popen only in another test)
        else:
            apu.send_signal(signal.SIGTERM)
        apu.wait(timeout=15)
        assert gone_within([claude, grand], 10) == [], f"claude or its grandchild outlived apu ({how})"
        assert list((tmp_path / "tmproot").glob("apu-echoer-*")) == []
    finally:
        cleanup(apu, claude, grand)
