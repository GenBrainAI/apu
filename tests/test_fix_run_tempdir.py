"""fix-loop run-tempdir: `apu run` without --workdir removes the temp work dir it created.

The work dir apu creates (`apu-<name>-*` under the temp root) is gone after the run: on success, on an error
after it was made, and on Ctrl-C. A --workdir the user names is theirs and stays (the known-negative).
"""

from __future__ import annotations

import os
import subprocess
import sys
import tempfile
from pathlib import Path

import pytest
import yaml

from apu import cli, harness
from quiet_env import QuietEnv, quiet, quiet_start

ROOT = Path(__file__).resolve().parent.parent
GIT_ENV = QuietEnv({**os.environ, "GIT_AUTHOR_NAME": "t", "GIT_AUTHOR_EMAIL": "t@t", "GIT_COMMITTER_NAME": "t", "GIT_COMMITTER_EMAIL": "t@t"})


def spec_with_repo(tmp: Path) -> Path:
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
                                    "harness": {"name": "echo"}, "repos": [{"url": bare.as_uri(), "ref": "main"}]}))
    return path


def left(root: Path) -> list[str]:
    return sorted(p.name for p in root.glob("apu-echoer-*"))


@pytest.fixture
def temp_root(tmp_path, monkeypatch) -> Path:
    root = tmp_path / "tmproot"
    root.mkdir()
    monkeypatch.setenv("APU_CACHE", str(tmp_path / "cache"))
    monkeypatch.setenv("TMPDIR", str(root))
    monkeypatch.setattr(tempfile, "tempdir", str(root))
    return root


def test_cli_run_leaves_no_work_dir(tmp_path, temp_root):
    # The user's entry: `python -m apu run` in its own process, with TMPDIR as the temp root.
    spec = spec_with_repo(tmp_path)
    env = QuietEnv({**os.environ, "TMPDIR": str(temp_root), "APU_CACHE": str(tmp_path / "cache"),
                    "APU_HOME": str(tmp_path / "apu-home")})
    with quiet_start():
        proc = quiet(subprocess.run([sys.executable, "-m", "apu", "run", str(spec), "--prompt", "hi"], cwd=ROOT,
                                    env=env, capture_output=True, text=True, timeout=120))
    diagnostic_ok = bool(proc.returncode == 0)
    assert diagnostic_ok, 'diagnostic check failed: tests/test_fix_run_tempdir.py:59'
    diagnostic_ok = bool(f"workdir {temp_root}/apu-echoer-" in proc.stderr)
    assert diagnostic_ok, 'diagnostic check failed: tests/test_fix_run_tempdir.py:60'  # the run did make its own temp work dir
    assert left(temp_root) == []


def test_error_after_the_work_dir_exists_leaves_no_work_dir(tmp_path, temp_root, monkeypatch, capsys):
    def boom(self, *args, **kwargs):
        raise harness.HarnessError("echo: forced failure")
    monkeypatch.setattr(harness.EchoHarness, "run", boom)
    assert cli.main(["run", str(spec_with_repo(tmp_path)), "--prompt", "hi"]) == 1
    diagnostic_ok = bool("echo: forced failure" in capsys.readouterr().err)
    assert diagnostic_ok, 'diagnostic check failed: tests/test_fix_run_tempdir.py:69'
    assert left(temp_root) == []


def test_ctrl_c_leaves_no_work_dir(tmp_path, temp_root, monkeypatch):
    def interrupted(self, *args, **kwargs):
        raise KeyboardInterrupt
    monkeypatch.setattr(harness.EchoHarness, "run", interrupted)
    # run-ctrl-c (2026-11-21): a Ctrl-C of apu run ends as exit 130 with one line, no longer as an escaping
    # KeyboardInterrupt; the work dir must still be gone.
    diagnostic_ok = bool(cli.main(["run", str(spec_with_repo(tmp_path)), "--prompt", "hi"]) == 130)
    assert diagnostic_ok, "a Ctrl-C of apu run must return 130"
    assert left(temp_root) == []


def test_known_negative_a_named_workdir_stays(tmp_path, temp_root):
    work = tmp_path / "mine"
    assert cli.main(["run", str(spec_with_repo(tmp_path)), "--prompt", "hi", "--workdir", str(work)]) == 0
    assert (work / "r" / "README").read_text() == "r\n"  # the user's dir and its checkout are untouched
    assert left(temp_root) == []
