"""fix-loop harness-group.

N1: the claude-code harness stopped only its direct child, so a process that child started (a tool, an MCP
server) survived when apu was interrupted alone, and when max_seconds killed the run. The harness child now runs
in its own session, and stopping it signals the whole group.
N2: a second Ctrl-C during the CHILD_GRACE wait raised out of the wait before the kill, so a child that ignores
SIGTERM survived. The kill now runs however the wait ends.
"""

from __future__ import annotations

import os
import signal
import subprocess
import sys
import time
from pathlib import Path

import pytest
import yaml

from apu import harness
from cooperative_group_fixture import alive, cooperative_stub, request_stop
from quiet_env import QuietEnv, quiet_start

ROOT = Path(__file__).resolve().parent.parent
GIT_ENV = QuietEnv({**os.environ, "GIT_AUTHOR_NAME": "t", "GIT_AUTHOR_EMAIL": "t@t", "GIT_COMMITTER_NAME": "t", "GIT_COMMITTER_EMAIL": "t@t"})
pytestmark = pytest.mark.skipif(sys.platform == "win32", reason="POSIX process groups and signals")


def spec_file(tmp: Path) -> Path:
    src = tmp / "r-src"
    src.mkdir()
    (src / "README").write_text("r\n")
    with quiet_start():
        for cmd in (["init", "-q", "-b", "main"], ["add", "."], ["commit", "-q", "-m", "init"]):
            subprocess.run(["git", *cmd], cwd=src, check=True, env=GIT_ENV)
    bare = tmp / "r.git"
    with quiet_start():
        subprocess.run(["git", "clone", "-q", "--bare", str(src), str(bare)], check=True)
    path = tmp / "agent.yaml"
    path.write_text(yaml.safe_dump({"name": "echoer", "model": {"provider": "anthropic", "id": "claude-opus-5-5"},
                                    "harness": {"name": "claude-code"}, "repos": [{"url": bare.as_uri(), "ref": "main"}]}))
    return path


def gone_within(pids: list[int], seconds: float = 10) -> list[int]:
    deadline = time.monotonic() + seconds
    while time.monotonic() < deadline and any(alive(pid) for pid in pids):
        time.sleep(0.05)
    return [pid for pid in pids if alive(pid)]


def harness_grace() -> float:
    return getattr(harness, "CHILD_GRACE", 2.0)


def stub(tmp: Path, body: str) -> Path:
    stubs = tmp / "bin"
    stubs.mkdir()
    (stubs / "claude").write_text("#!/bin/sh\n" + body + "\n")
    (stubs / "claude").chmod(0o755)
    return stubs


def wait_for(path: Path, timeout: float = 30) -> str:
    deadline = time.monotonic() + timeout
    while not (path.exists() and path.read_text().strip()) and time.monotonic() < deadline:
        time.sleep(0.05)
    return path.read_text().strip()


def start_apu(tmp: Path, stubs: Path, *, observe_grace=False) -> subprocess.Popen:
    env = QuietEnv({**os.environ, "PATH": f"{stubs}{os.pathsep}{os.environ['PATH']}", "TMPDIR": str(tmp / "tmproot"),
                    "APU_CACHE": str(tmp / "cache"), "APU_HOME": str(tmp / "apu-home")})
    (tmp / "tmproot").mkdir()
    # SIGINT default in apu whatever the runner ignores: an inherited SIG_IGN would keep apu running past the 15 s wait.
    spec = spec_file(tmp)
    command = ([sys.executable, str(Path(__file__).with_name('cleanup_wait_driver.py')), str(tmp), str(spec)]
               if observe_grace else [sys.executable, "-m", "apu", "run", str(spec), "--prompt", "hi"])
    with quiet_start():
        proc = subprocess.Popen(command, cwd=ROOT,  # launch: this interpreter running apu or its cleanup driver
                                env=env, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, start_new_session=True,
                                preexec_fn=lambda: signal.signal(signal.SIGINT, signal.SIG_DFL))
    proc._apu_test_root = tmp
    return proc


def cleanup(apu: subprocess.Popen, *pids: int) -> None:
    # Marker values are observations only; even a reused PID cannot be signalled
    # by teardown. The root was attached when this launcher was created here.
    request_stop(apu._apu_test_root)
    apu.wait(timeout=120)


def test_n1_sigint_to_apu_alone_also_stops_what_the_harness_child_started(tmp_path):
    grand = tmp_path / "grandchild.pid"
    apu = start_apu(tmp_path, cooperative_stub(tmp_path, grandchild=True))
    pid = 0
    try:
        pid = int(wait_for(grand))
        apu.send_signal(signal.SIGINT)  # apu only
        apu.wait(timeout=15)
        assert gone_within([pid]) == [], "a process the harness child started outlived the interrupted apu"
    finally:
        cleanup(apu, pid)


def test_n2_a_second_ctrl_c_during_the_grace_still_kills_the_child(tmp_path):
    # Real CLI/harness/child. The driver records entry to proc.wait(CHILD_GRACE)
    # and holds that call until the second SIGINT; no duration guesses its phase.
    child = tmp_path / "claude.pid"
    apu = start_apu(tmp_path, cooperative_stub(tmp_path, stubborn=True), observe_grace=True)
    pid = 0
    try:
        pid = int(wait_for(child, 120))
        observed = int(wait_for(tmp_path / 'input-wait-entered', 120))
        assert observed == pid, 'first interrupt did not reach the owned harness read'
        apu.send_signal(signal.SIGINT)
        if (tmp_path / 'hold-cleanup').exists():
            wait_for(tmp_path / 'cleanup-pending', 120)
            (tmp_path / 'allow-cleanup').write_text('observed')
        wait_for(tmp_path / 'grace-entered', 120)
        apu.send_signal(signal.SIGINT)
        apu.wait(timeout=120)  # watchdog only; no assertion about elapsed speed
        assert (tmp_path / 'grace-interrupted').is_file(), 'second interrupt missed the cleanup wait'
        # Correct cleanup reaps this direct child before CLI exit, so no death
        # delay or /proc polling interval is needed after that exit evidence.
        try:
            os.kill(pid, 0)  # this run's owned PID, interpreted in its namespace
        except ProcessLookupError:
            reaped = True
        else:
            reaped = False
        assert reaped, 'child was not reaped after interruption of the cleanup wait'
    finally:
        cleanup(apu, pid)


def test_n1_max_seconds_also_stops_what_the_harness_child_started(tmp_path, monkeypatch):
    from harness_deadline_fixture import observed_deadline, stub as deadline_stub
    monkeypatch.setenv("PATH", f"{deadline_stub(tmp_path)}{os.pathsep}{os.environ['PATH']}")
    h = harness.ClaudeCodeHarness()
    h.max_seconds = 1
    spec = {"name": "x", "model": {"provider": "anthropic", "id": "claude-opus-5-5"}, "repos": []}
    # Fire the live deadline at the stdout-read boundary, after the real child
    # and grandchild exist and hold that pipe. No elapsed-time proxy for cleanup.
    with observed_deadline(tmp_path, monkeypatch) as scene:
        with pytest.raises(harness.HarnessError, match="max_seconds"):
            h.run("p", tmp_path, spec, tmp_path / ".mcp.json")
        scene.assert_clean()
