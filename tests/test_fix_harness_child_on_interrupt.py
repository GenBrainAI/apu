"""fix-loop work-sigterm: an interrupted apu stops its harness child before cleanup.

When SIGINT reaches only the apu process (not its process group), KeyboardInterrupt left ClaudeCodeHarness.run with
the `claude` child neither killed nor waited for. run()'s finally then removed the work dir under a live child, and
the child outlived apu. The child must be terminated and reaped, within a bound, before apu exits.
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
from cooperative_group_fixture import alive, cooperative_stub, request_stop
from quiet_env import QuietEnv, quiet_start

ROOT = Path(__file__).resolve().parent.parent
GIT_ENV = QuietEnv({**os.environ, "GIT_AUTHOR_NAME": "t", "GIT_AUTHOR_EMAIL": "t@t", "GIT_COMMITTER_NAME": "t", "GIT_COMMITTER_EMAIL": "t@t"})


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


STUBS = {
    "stops on SIGTERM": 'exec sleep 60',
    "ignores SIGTERM (killed after the grace)": "trap '' TERM\nwhile :; do sleep 0.1; done",
}


@pytest.mark.skipif(sys.platform == "win32", reason="POSIX signals")
@pytest.mark.parametrize("behaviour", list(STUBS))
@pytest.mark.parametrize("runner_sigint", [signal.SIG_DFL, signal.SIG_IGN], ids=["runner-default", "runner-ignored"])
def test_sigint_to_apu_alone_stops_and_reaps_the_harness_child(tmp_path, behaviour, runner_sigint):
    # runner-ignored: a runner that ignores SIGINT (nohup, a background job in a non-interactive shell, some CI).
    # Before the preexec reset in the helper, apu inherited SIG_IGN and ran on until the 15 s wait expired.
    previous = signal.signal(signal.SIGINT, runner_sigint)
    try:
        _sigint_alone_stops_child(tmp_path, behaviour)
    finally:
        signal.signal(signal.SIGINT, previous)


def _sigint_alone_stops_child(tmp_path, behaviour):
    stubs = cooperative_stub(tmp_path, stubborn=behaviour.startswith('ignores'))
    pidfile = tmp_path / 'claude.pid'
    root = tmp_path / "tmproot"
    root.mkdir()
    env = QuietEnv({**os.environ, "PATH": f"{stubs}{os.pathsep}{os.environ['PATH']}", "TMPDIR": str(root),
                    "APU_CACHE": str(tmp_path / "cache"), "APU_HOME": str(tmp_path / "apu-home")})
    # The apu under test gets SIGINT's default disposition whatever the runner passed on: an ignored SIGINT is
    # inherited through exec, and then Python never raises KeyboardInterrupt, so apu ignores the signal and runs on.
    with quiet_start():
        apu = subprocess.Popen([sys.executable, "-m", "apu", "run", str(spec_file(tmp_path)), "--prompt", "hi"], cwd=ROOT,
                               env=env, stdout=subprocess.DEVNULL, stderr=subprocess.PIPE, start_new_session=True,
                               preexec_fn=lambda: signal.signal(signal.SIGINT, signal.SIG_DFL))
    child = None
    try:
        deadline = time.monotonic() + 30
        while not (pidfile.exists() and pidfile.read_text().strip()) and time.monotonic() < deadline:
            time.sleep(0.05)
        child = int(pidfile.read_text())
        apu.send_signal(signal.SIGINT)  # apu only, not its process group
        apu.wait(timeout=15)
        diagnostic_ok = bool(not alive(child))
        assert diagnostic_ok, 'diagnostic check failed: tests/test_fix_harness_child_on_interrupt.py:74'
        assert list(root.glob("apu-echoer-*")) == []
    finally:
        request_stop(tmp_path)
        apu.wait(timeout=120)
