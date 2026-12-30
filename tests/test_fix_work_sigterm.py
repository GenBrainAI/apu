"""fix-loop work-sigterm (G082): a goal that apu work stops by SIGTERM still has its work dir removed.

apu work runs each goal in a child (`python -m apu.work`) and stops it with stop_child: SIGTERM to its process
group, then SIGKILL after 3 s. That happens on a task timeout, a lost lease, a refused heartbeat and an output
overflow. Python does not unwind `finally` on an unhandled SIGTERM, so run()'s cleanup of its temp work dir was
skipped. Here a `claude` stub sleeps, the task times out, and stop_child
stops the child: no apu-echoer-* may remain under the temp root.
"""

from __future__ import annotations

import os
import subprocess
import tempfile
import time
from pathlib import Path
import sys
import unittest

# W-COLLECT: POSIX only (process groups, SIGTERM, os.geteuid in a skip mark below that runs at import), so on
# Windows the module skips itself here instead of erroring at collection.
if sys.platform == 'win32':
    raise unittest.SkipTest('POSIX only: process groups, SIGTERM and os.geteuid')

import pytest
import yaml

from apu import work
from quiet_env import QuietEnv, quiet_start

# os.waitid exists on Linux and on macOS from Python 3.13; without it apu work refuses at start
# (tests/test_work_darwin_needs_waitid.py) and execute() refuses as the backstop, so this cannot run.
needs_waitid = pytest.mark.skipif(not hasattr(os, "waitid"), reason="needs os.waitid (Python 3.13+ on macOS); "
                                   "apu work refuses without it, see test_work_darwin_needs_waitid")


GIT_ENV = QuietEnv({**os.environ, "GIT_AUTHOR_NAME": "t", "GIT_AUTHOR_EMAIL": "t@t", "GIT_COMMITTER_NAME": "t", "GIT_COMMITTER_EMAIL": "t@t"})


def spec_with_repo(tmp: Path) -> dict:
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


@pytest.fixture
def temp_root(tmp_path, monkeypatch) -> Path:
    root = tmp_path / "tmproot"
    root.mkdir()
    monkeypatch.setenv("APU_CACHE", str(tmp_path / "cache"))
    monkeypatch.setenv("TMPDIR", str(root))  # the goal's child inherits it
    monkeypatch.setattr(tempfile, "tempdir", str(root))
    return root


@needs_waitid
def test_a_goal_stopped_by_sigterm_leaves_no_work_dir(tmp_path, temp_root, monkeypatch):
    # A `claude` that marks that it started (so the work dir exists), then sleeps until it is stopped.
    stubs = tmp_path / "bin"
    stubs.mkdir()
    mark = tmp_path / "claude-started"
    (stubs / "claude").write_text(f'#!/bin/sh\ntouch "{mark}"\nexec sleep 60\n')
    (stubs / "claude").chmod(0o755)
    monkeypatch.setenv("PATH", f"{stubs}{os.pathsep}{os.environ['PATH']}")
    goal = {"ref": "Q:1", "worker": "w/1", "lease_expires": time.time() + 3600}
    with pytest.raises(work.WorkError, match="timed out"):
        work.execute(spec_with_repo(tmp_path), tmp_path, None, "hi", None, goal, heartbeat=3600, timeout=5)
    assert mark.exists(), "the stub never started: the child failed before its work dir was in use"
    assert sorted(p.name for p in temp_root.glob("apu-echoer-*")) == []


@pytest.mark.skipif(os.geteuid() == 0, reason="root removes a read-only directory anyway")
def test_a_work_dir_that_cannot_be_removed_is_said_on_stderr(tmp_path, temp_root, monkeypatch, capsys):
    # team-apuq's N2 on apu#24: a failed removal must not look like a successful one.
    from apu import cli, harness

    def leave_a_locked_dir(self, prompt, workdir, *args, **kwargs):
        locked = workdir / "locked"
        locked.mkdir()
        (locked / "f").write_text("x")
        locked.chmod(0o500)  # its entry cannot be unlinked
        return "ok"
    monkeypatch.setattr(harness.EchoHarness, "run", leave_a_locked_dir)
    spec = tmp_path / "agent.yaml"
    spec.write_text(yaml.safe_dump({**spec_with_repo(tmp_path), "harness": {"name": "echo"}}))
    try:
        assert cli.main(["run", str(spec), "--prompt", "hi"]) == 0
        err = capsys.readouterr().err
        [left] = temp_root.glob("apu-echoer-*")
        diagnostic_ok = bool(f"workdir {left} not removed: " in err)
        assert diagnostic_ok, 'diagnostic check failed: tests/test_fix_work_sigterm.py:81'
    finally:
        for locked in temp_root.glob("apu-echoer-*/locked"):
            locked.chmod(0o700)
