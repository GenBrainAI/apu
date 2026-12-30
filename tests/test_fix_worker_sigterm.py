"""fix-loop G084: SIGTERM to the `apu work` worker stops its running goal as cleanly as SIGINT does.

merge-review's install-from-main run on dd4c4d5: SIGTERM to the worker pid (what systemd, docker stop and kill send)
ended it at once (rc -15). The fake claude and its child survived, two apu-goal-* dirs stayed, and the goal stayed
in_progress with a live lease. SIGINT on the same build was clean: rc 130, 0 survivors, 0 dirs, the goal released.
Here a real `apuq serve` holds one goal; `apu work --max-tasks 1` claims it and runs a claude stub that starts a
child; then the worker pid alone gets the signal.
"""

from __future__ import annotations

import json
import os
import secrets
import signal
import socket
import subprocess
import sys
import time
import urllib.request
from contextlib import contextmanager
from pathlib import Path

import pytest
import yaml
from cooperative_group_fixture import alive, cooperative_stub, request_stop

import apuq.http  # noqa: F401,E402  APU installs APUQ by pin: missing APUQ is a failure, never a skip
from quiet_env import QuietEnv, quiet, quiet_start
pytestmark = pytest.mark.skipif(sys.platform == "win32", reason="POSIX signals")
# os.waitid exists on Linux and on macOS from Python 3.13; without it apu work refuses at start
# (tests/test_work_darwin_needs_waitid.py) and execute() refuses as the backstop, so this cannot run.
needs_waitid = pytest.mark.skipif(not hasattr(os, "waitid"), reason="needs os.waitid (Python 3.13+ on macOS); "
                                   "apu work refuses without it, see test_work_darwin_needs_waitid")


ROOT = Path(__file__).resolve().parent.parent
GIT_ENV = QuietEnv({**os.environ, "GIT_AUTHOR_NAME": "t", "GIT_AUTHOR_EMAIL": "t@t", "GIT_COMMITTER_NAME": "t", "GIT_COMMITTER_EMAIL": "t@t"})


def wait_for(path: Path, timeout: float = 60) -> int:
    deadline = time.monotonic() + timeout
    while not (path.exists() and path.read_text().strip()) and time.monotonic() < deadline:
        time.sleep(0.05)
    return int(path.read_text())


def free_port() -> int:
    with socket.socket() as s:
        s.bind(("127.0.0.1", 0))
        return s.getsockname()[1]


def call(url: str, token: str, method: str = "GET", body: dict | None = None) -> dict:
    data = json.dumps(body).encode() if body is not None else None
    req = urllib.request.Request(url, data=data, method=method,
                                 headers={"Authorization": f"Bearer {token}", "Content-Type": "application/json"})
    with urllib.request.urlopen(req, timeout=10) as resp:
        return json.loads(resp.read())


@contextmanager
def worker_session(tmp_path, *, stubborn=False):
    """A real apuq serve with one goal, and `apu work --max-tasks 1` running it with a claude stub.

    Yields once claude runs: (apu, base, owner, ref, temp_root). Cleans up every process afterwards.
    """
    # Credentials: synthetic, in 0600 files, never on a command line.
    owner, worker = secrets.token_urlsafe(48), secrets.token_urlsafe(48)
    tokens = tmp_path / "tokens.json"
    for identity, token in (("o", owner), ("w/1", worker)):  # the documented way: apuq hash-token, token on stdin
        extend = ["--tokens", str(tokens)] if tokens.exists() else []
        with quiet_start():
            made = quiet(subprocess.run([sys.executable, "-m", "apuq", "hash-token", "--identity", identity, *extend],
                                        input=token + "\n", capture_output=True, text=True, check=True))
        tokens.write_text(made.stdout)
    token_file = tmp_path / "w1.token"
    token_file.write_text(worker + "\n")
    token_file.chmod(0o600)
    port = free_port()
    base = f"http://127.0.0.1:{port}"
    with quiet_start():
        server = subprocess.Popen([sys.executable, "-m", "apuq", "serve", "--db", str(tmp_path / "q.db"), "--tokens",
                                   str(tokens), "--host", "127.0.0.1", "--port", str(port)],
                                  stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
    apu = None
    try:
        deadline = time.monotonic() + 30
        while True:
            try:
                urllib.request.urlopen(base + "/healthz", timeout=1).read()
                break
            except OSError:
                assert time.monotonic() < deadline, "apuq serve did not start"
                time.sleep(0.1)
        call(base + "/queues", owner, "POST", {"name": "Q", "apu_type": "w"})
        goal = call(base + "/queues/Q/goals", owner, "POST",
                    {"goal": "g", "acceptance": [{"check": "c", "known_negative": True}]})
        ref = goal["ref"]
        src = tmp_path / "r-src"
        src.mkdir()
        (src / "README").write_text("r\n")
        with quiet_start():
            for cmd in (["init", "-q", "-b", "main"], ["add", "."], ["commit", "-q", "-m", "init"]):
                subprocess.run(["git", *cmd], cwd=src, check=True, env=GIT_ENV)
        with quiet_start():
            subprocess.run(["git", "clone", "-q", "--bare", str(src), str(tmp_path / "r.git")], check=True)
        spec = tmp_path / "agent.yaml"
        spec.write_text(yaml.safe_dump({"name": "echoer", "model": {"provider": "anthropic", "id": "claude-opus-5-5"},
                                        "harness": {"name": "claude-code"},
                                        "repos": [{"url": (tmp_path / "r.git").as_uri(), "ref": "main"}]}))
        stubs = cooperative_stub(tmp_path, grandchild=True, stubborn=stubborn)
        temp_root = tmp_path / "tmproot"
        temp_root.mkdir()
        env = QuietEnv({**os.environ, "PATH": f"{stubs}{os.pathsep}{os.environ['PATH']}", "TMPDIR": str(temp_root),
                        "APU_CACHE": str(tmp_path / "cache"), "APU_HOME": str(tmp_path / "apu-home")})
        with quiet_start():
            apu = subprocess.Popen([sys.executable, "-m", "apu", "work", str(spec), "--queue", f"{base}/queues/Q",
                                    "--token-file", str(token_file), "--legacy-goals", "--harness", "claude-code",
                                    "--max-tasks", "1", "--task-timeout", "120"], cwd=ROOT, env=env,
                                   stdout=subprocess.DEVNULL, stderr=subprocess.PIPE, start_new_session=True)
        wait_for(tmp_path / "claude.pid")
        assert call(f"{base}/goals/{ref}", owner)["state"] == "in_progress"  # control: the goal is claimed
        yield apu, base, owner, ref, temp_root
    finally:
        request_stop(tmp_path)
        if apu is not None and apu.poll() is None:
            apu.send_signal(signal.SIGTERM)
            apu.wait(timeout=120)
        server.terminate()
        server.wait(timeout=10)


def problems_after(apu, base, owner, ref, temp_root, pids):
    left = sorted(p.name for p in temp_root.glob("apu-*"))
    state = call(f"{base}/goals/{ref}", owner)
    found = []
    if apu.returncode != 130:
        found.append(f"worker rc {apu.returncode}, expected 130")
    living = {name: pid for name, pid in pids.items() if alive(pid)}
    if living:
        found.append(f"survivors: {sorted(living)}")
    if left:
        found.append(f"temp dirs left: {left}")
    if state["state"] != "todo" or state.get("lease_expires"):
        found.append(f"goal not released: state {state['state']}, lease {state.get('lease_expires')}")
    return found


@needs_waitid
@pytest.mark.parametrize("sig", [signal.SIGTERM, signal.SIGINT], ids=["SIGTERM", "SIGINT (known-negative: unchanged)"])
def test_signal_to_the_worker_stops_the_goal_cleanly(tmp_path, sig):
    with worker_session(tmp_path) as (apu, base, owner, ref, temp_root):
        pids = {"claude": wait_for(tmp_path / "claude.pid"), "its child": wait_for(tmp_path / "grandchild.pid")}
        apu.send_signal(sig)  # the worker pid only
        apu.wait(timeout=30)
        deadline = time.monotonic() + 5
        while time.monotonic() < deadline and any(alive(p) for p in pids.values()):
            time.sleep(0.05)
        assert problems_after(apu, base, owner, ref, temp_root, pids) == []


@needs_waitid
@pytest.mark.parametrize("sig", [signal.SIGTERM, signal.SIGINT], ids=["SIGTERM", "SIGINT"])
def test_a_second_signal_during_cleanup_does_not_cut_it_short(tmp_path, sig):
    # team-apuq's N3 on apu#28. This claude ignores SIGTERM, so the goal's cleanup takes the harness's 2 s grace
    # before its SIGKILL. A second signal 0.5 s into that cleanup must not end the worker first: when the worker
    # exits, the goal's processes are gone, its dirs removed and the goal released.
    with worker_session(tmp_path, stubborn=True) as (apu, base, owner, ref, temp_root):
        pids = {"claude": wait_for(tmp_path / "claude.pid"), "its child": wait_for(tmp_path / "grandchild.pid")}
        apu.send_signal(sig)
        time.sleep(0.5)
        apu.send_signal(sig)  # the second signal, inside the cleanup
        apu.wait(timeout=30)
        time.sleep(0.5)  # SIGKILLed processes are gone within moments; the harness grace is 2 s
        assert problems_after(apu, base, owner, ref, temp_root, pids) == []
