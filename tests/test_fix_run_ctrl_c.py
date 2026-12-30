"""fix-loop run-ctrl-c: Ctrl-C of `apu run` stops the harness group and exits 130 with one line, no traceback.

Found in the harness-killpg-eperm fix-loop (stage 2, round 2; ceo accepted it 2026-11-21): `apu run` turns SIGHUP
and SIGTERM into exit 128+n (cli.py), but had no KeyboardInterrupt handler, so a Ctrl-C stopped the harness group
(supervise's finally) and then ended in a Python traceback and death by SIGINT, on Linux and macOS alike. `apu work`
already answers a Ctrl-C with one line and 130.

Known-negative: a harness and grandchild that ignore SIGTERM and SIGINT still die (the group SIGKILL after the
grace), so the clean exit never costs the cleanup. Each case also runs under the macOS EPERM stand-in
(tests/macos_killpg_eperm, harness-killpg-eperm), where the group SIGKILL meets a group with no live member.
"""
import os
from pathlib import Path
import signal
import subprocess
import sys
import time

import pytest
import yaml

from cooperative_group_fixture import alive, cooperative_stub, request_stop
from quiet_env import QuietEnv, quiet_start

ROOT = Path(__file__).resolve().parent.parent
STANDIN_DIR = Path(__file__).resolve().parent / "macos_killpg_eperm"
pytestmark = pytest.mark.skipif(sys.platform == "win32", reason="POSIX process groups and signals")
LINE = "apu run: interrupted"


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


def _ctrl_c(tmp_path, *, stubborn, standin, presses=1, repeat=1):
    """Run `apu run` with the cooperative claude stub, press Ctrl-C (SIGINT) once it runs; (exit code, stderr, pids)."""
    stubs = cooperative_stub(tmp_path, grandchild=True, stubborn=stubborn)
    spec = _spec(tmp_path)
    (tmp_path / "tmproot").mkdir()
    log = tmp_path / "apu.log"
    path = os.pathsep.join(([str(STANDIN_DIR)] if standin else []) + [str(ROOT), os.environ.get("PYTHONPATH", "")])
    env = QuietEnv({**os.environ, "PATH": f"{stubs}{os.pathsep}{os.environ['PATH']}", "TMPDIR": str(tmp_path / "tmproot"),
                    "APU_CACHE": str(tmp_path / "cache"), "APU_HOME": str(tmp_path / "apu-home"), "PYTHONPATH": path,
                    "APU_EPERM_STANDIN_LOG": str(tmp_path / "eperm.log")})
    argv = [sys.executable, "-m", "apu", "run", str(spec), "--prompt", "hi"] + (["--repeat", str(repeat)] if repeat > 1 else [])
    with open(log, "wb") as sink:
        with quiet_start():
            apu = subprocess.Popen(argv, cwd=ROOT, env=env,  # launch: this interpreter's `apu run`, argv built above
                                   stdout=subprocess.DEVNULL, stderr=sink, start_new_session=True)
    try:
        deadline = time.monotonic() + 30
        while not ((tmp_path / "claude.pid").exists() and (tmp_path / "grandchild.pid").exists()):
            assert time.monotonic() < deadline, "the harness stub did not start"
            time.sleep(0.05)
        pids = (int((tmp_path / "claude.pid").read_text()), int((tmp_path / "grandchild.pid").read_text()))
        for press in range(presses):  # a Ctrl-C reaches apu (the terminal's foreground group is apu's own)
            if press:
                time.sleep(0.2)  # the second press lands inside the 2 s grace
            apu.send_signal(signal.SIGINT)
        code = apu.wait(timeout=60)
        return code, log.read_text(errors="replace"), pids
    finally:
        request_stop(tmp_path)
        if apu.poll() is None:
            apu.terminate()
        apu.wait(timeout=60)


def _gone(pids, seconds=10):
    deadline = time.monotonic() + seconds
    while any(alive(p) for p in pids) and time.monotonic() < deadline:
        time.sleep(0.05)
    return not any(alive(p) for p in pids)


def _clean_exit(code, text):
    return bool(code == 130 and "Traceback" not in text and "KeyboardInterrupt" not in text
                and "PermissionError" not in text and text.rstrip("\n").splitlines()[-1:] == [LINE])


@pytest.mark.parametrize("standin", [False, True], ids=["linux", "macos-eperm-standin"])
def test_ctrl_c_of_apu_run_exits_130_with_one_line_and_no_traceback(tmp_path, standin):
    code, text, pids = _ctrl_c(tmp_path, stubborn=False, standin=standin)
    if standin and sys.platform == "linux":
        refusals = (tmp_path / "eperm.log").read_text() if (tmp_path / "eperm.log").exists() else ""
        diagnostic_ok = bool(refusals.strip())
        assert diagnostic_ok, "the macOS answer (EPERM for a group with no live member) was never given"
    diagnostic_ok = _clean_exit(code, text)
    assert diagnostic_ok, "a Ctrl-C of apu run must exit 130 with its one line and no traceback"
    diagnostic_ok = bool(_gone(pids))
    assert diagnostic_ok, "the harness and what it started must be gone"


@pytest.mark.parametrize("standin", [False, True], ids=["linux", "macos-eperm-standin"])
def test_known_negative_a_term_ignoring_harness_and_grandchild_still_die(tmp_path, standin):
    # The stub ignores SIGINT and SIGTERM, so only the group SIGKILL after the grace ends it. This guard is green on
    # main too: the clean exit must never cost that kill.
    code, text, pids = _ctrl_c(tmp_path, stubborn=True, standin=standin)
    diagnostic_ok = bool(_gone(pids))
    assert diagnostic_ok, "a harness that ignores SIGTERM, and its grandchild, must still die"


def test_a_term_ignoring_harness_stopped_by_sigkill_still_exits_130(tmp_path):
    code, text, pids = _ctrl_c(tmp_path, stubborn=True, standin=False)
    diagnostic_ok = _clean_exit(code, text)
    assert diagnostic_ok, "the stop by SIGKILL must still end in the one line and 130"


def test_a_second_ctrl_c_inside_the_grace_still_kills_and_exits_130(tmp_path):
    code, text, pids = _ctrl_c(tmp_path, stubborn=True, standin=False, presses=2)
    diagnostic_ok = bool(_gone(pids))
    assert diagnostic_ok, "a second Ctrl-C must not skip the group kill"
    diagnostic_ok = _clean_exit(code, text)
    assert diagnostic_ok, "a second Ctrl-C must still end in the one line and 130"


def test_ctrl_c_of_apu_run_with_repeat_exits_130_too(tmp_path):
    code, text, pids = _ctrl_c(tmp_path, stubborn=False, standin=False, repeat=2)
    diagnostic_ok = _clean_exit(code, text)
    assert diagnostic_ok, "a Ctrl-C of apu run --repeat must exit 130 with the one line"
    diagnostic_ok = bool(_gone(pids))
    assert diagnostic_ok, "the harness and what it started must be gone"
