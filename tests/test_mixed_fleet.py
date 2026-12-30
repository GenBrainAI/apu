"""A mixed fleet: one real `apuq serve` queue; claude-code, codex and cursor seats, each an `apu work` process.

Fake claude, codex and cursor-agent executables answer with the rolling JSON envelope, so no model is called. The pinned
APUQ (the installed `apuq` wheel) is only served and read; nothing in the APUQ repo changes.
"""
from __future__ import annotations

import hashlib
import json
import os
import secrets
import socket
import subprocess
import sys
import time
import urllib.error
import urllib.request
from pathlib import Path

import pytest
from _pytest._code import ExceptionInfo

from test_codex_harness import bare_repo
from quiet_env import QuietEnv, quiet_start

pytest.importorskip("apuq")
pytestmark = pytest.mark.skipif(sys.platform == "win32", reason="POSIX worker supervision")
# os.waitid exists on Linux and on macOS from Python 3.13; without it apu work refuses at start
# (tests/test_work_darwin_needs_waitid.py) and execute() refuses as the backstop, so this cannot run.
needs_waitid = pytest.mark.skipif(not hasattr(os, "waitid"), reason="needs os.waitid (Python 3.13+ on macOS); "
                                   "apu work refuses without it, see test_work_darwin_needs_waitid")

ROOT = Path(__file__).resolve().parent.parent
SEATS = {"w/claude": "claude-code", "w/codex": "codex", "w/cursor": "cursor"}
TASKS = 9
# A module constant, not a local: the test's own frame is in the traceback it renders, so a local canary would always show.
FLEET_CANARY = "fleet-env-canary-5d0b7c21e3"
# Shared by both fakes: answer "<seat>:<goal>" as the envelope, after a pause so the other seat claims meanwhile.
ANSWER = r'''
import json, os, pathlib, sys, time
data = json.loads(prompt.split("CONVERSATION INPUT:\n", 1)[1])
pathlib.Path(os.environ["FLEET_TRACE"], SEAT + "-" + data["goal"]).write_text(json.dumps(sys.argv[1:]))
# A barrier, not a pause (review A7): hold this task until every seat in the run holds one, so each seat takes
# work however loaded the host is. After that first round nothing waits. 60 s bounds a broken run.
barrier = pathlib.Path(os.environ["FLEET_BARRIER"])
(barrier / SEAT).touch()
deadline = time.monotonic() + 60
while len(list(barrier.iterdir())) < int(os.environ["FLEET_SEATS"]) and time.monotonic() < deadline:
    time.sleep(0.05)
envelope = {"response": SEAT + ":" + data["goal"], "followups": [], "compaction": None}
if os.environ.get("FLEET_CODEX_PLAIN") and SEAT == "codex":
    envelope = "plain text, not the envelope"
answer = json.dumps(envelope) if isinstance(envelope, dict) else envelope
'''
CLAUDE = "#!{python}\nimport sys\nSEAT = 'claude-code'\nprompt = sys.stdin.read()\n" + ANSWER + \
    "print(json.dumps({'type': 'result', 'is_error': False, 'result': answer}))\n"
CODEX = "#!{python}\nimport sys\nSEAT = 'codex'\nprompt = sys.stdin.read()\n" + ANSWER + \
    "pathlib.Path(sys.argv[sys.argv.index('--output-last-message') + 1]).write_text(answer)\n"
CURSOR = "#!{python}\nimport sys\nSEAT = 'cursor'\nprompt = sys.stdin.read()\n" + ANSWER + \
    "print(json.dumps({'type': 'result', 'subtype': 'success', 'is_error': False, 'result': answer}))\n"


class Fleet:
    def __init__(self, root: Path):
        self.root = root
        self.tokens = {name: secrets.token_urlsafe(48) for name in ("owner", *SEATS, "outsider")}
        (root / "hashes.json").write_text(json.dumps({"version": 1, "identities": {
            name: hashlib.sha256(token.encode()).hexdigest() for name, token in self.tokens.items()}}))
        # No local holds a token: a later failure renders this frame's locals under -l (#141 CSO N1).
        for name in self.tokens:
            path = root / (name.replace("/", "-") + ".token")
            path.write_text(self.tokens[name])
            path.chmod(0o600)
        with socket.socket() as sock:
            sock.bind(("127.0.0.1", 0))
            self.port = sock.getsockname()[1]
        self.base = f"http://127.0.0.1:{self.port}"
        self.log = (root / "server.log").open("w+")
        try:
            with quiet_start():
                self.server = subprocess.Popen([sys.executable, "-m", "apuq", "serve", "--db", str(root / "queue.db"),
                    "--tokens", str(root / "hashes.json"), "--host", "127.0.0.1", "--port", str(self.port)],
                    stdout=self.log, stderr=subprocess.STDOUT)
        except BaseException:
            self.log.close()  # no server to stop, but the log is open (#141 CSO N3)
            raise
        # Everything after the server starts can fail (readiness, bare_repo's git, a forced start): the fixture's
        # try/finally only begins once __init__ returns, so the server is stopped here or it outlives the test.
        try:
            deadline = time.monotonic() + 60
            while True:
                assert self.server.poll() is None, "apuq serve exited before readiness"
                try:
                    if self.api("GET", "/whoami")["identity"] == "owner":
                        break
                except (OSError, urllib.error.URLError):
                    pass
                assert time.monotonic() < deadline, "apuq serve readiness timed out"
                time.sleep(0.1)
            bin_dir = root / "bin"
            bin_dir.mkdir()
            for name, body in (("claude", CLAUDE), ("codex", CODEX), ("cursor-agent", CURSOR)):
                (bin_dir / name).write_text(body.replace("{python}", sys.executable))
                (bin_dir / name).chmod(0o755)
            self.path = f"{bin_dir}{os.pathsep}{os.environ['PATH']}"
            self.trace = root / "trace"
            self.trace.mkdir()
            self.spec = root / "agent.yaml"
            self.spec.write_text(json.dumps({"name": "fleet", "model": {"provider": "anthropic", "id": "claude-test"},
                "harness": {"name": "claude-code"}, "repos": [{"url": bare_repo(root, "fixture"), "path": "fixture"}]}))
        except BaseException:
            self.close()
            raise

    def api(self, method, path, identity="owner", body=None, expected=200):
        request = urllib.request.Request(self.base + path, method=method,
            headers={"Authorization": "Bearer " + self.tokens[identity], "Content-Type": "application/json"},
            data=None if body is None else json.dumps(body).encode())
        try:
            response = urllib.request.urlopen(request, timeout=10)
        except urllib.error.HTTPError as error:
            response = error
        with response:
            status, payload = response.status, json.load(response)
        assert status == expected, f"{method} {path}: expected {expected}, got {status}"
        return payload

    def enqueue(self, count: int) -> list[str]:
        # WIP = the seat count, so the barrier can hold one task per seat at once (default WIP is 3).
        self.api("POST", "/queues", body={"name": "fleet", "apu_type": "w", "wip": len(SEATS),
                                                  "protocol": "conversation"}, expected=201)
        refs = []
        for i in range(1, count + 1):
            self.api("POST", "/queues/fleet/conversations", body={"id": f"c{i}", "objective": "answer it",
                     "context": {"doc": f"context-{i}"}}, expected=201)
            refs.append(self.api("POST", "/queues/fleet/goals", body={"goal": f"task-{i}", "conversation": f"fleet:c{i}",
                        "context_refs": ["doc"], "acceptance": [{"check": "answered"}, {"check": "a malformed answer is refused", "known_negative": True}]}, expected=201)["ref"])
        return refs

    def worker(self, identity: str, harness: str, **env):
        env = QuietEnv(env)  # the caller's extra env: -l renders this frame if the start fails (#141 CSO N2)
        name = identity.replace("/", "-")
        stream = (self.root / f"{name}.log").open("w+")
        try:
            with quiet_start():
                proc = subprocess.Popen([sys.executable, "-m", "apu", "work", str(self.spec), "--harness", harness,
                    "--queue", self.base + "/queues/fleet", "--token-file", str(self.root / f"{name}.token"),
                    "--idle-timeout", "3", "--poll-interval", ".1", "--heartbeat-interval", ".5", "--task-timeout", "60"],
                    cwd=ROOT, stdout=stream, stderr=subprocess.STDOUT,
                    env=QuietEnv({**os.environ, **env, "PATH": self.path, "PYTHONPATH": str(ROOT),
                         "FLEET_TRACE": str(self.trace), "APU_HOME": str(self.root / f"home-{name}"),
                         "APU_CACHE": str(self.root / f"cache-{name}"), "TMPDIR": str(self.root)}))
        except BaseException:
            stream.close()  # no worker started, but its log is open (same class as #141 CSO N3)
            raise
        return proc, stream

    def close(self):
        self.server.terminate()
        try:
            self.server.wait(10)
        except subprocess.TimeoutExpired:
            self.server.kill()
            self.server.wait(10)
        self.log.close()


@pytest.fixture
def fleet(tmp_path):
    f = Fleet(tmp_path)
    try:
        yield f
    finally:
        f.close()


def test_a_fleet_whose_setup_fails_after_the_server_starts_leaves_no_server(tmp_path, monkeypatch):
    # The fixture's try/finally starts only once Fleet() returns, so a failed start inside __init__ (here bare_repo's
    # git, forced to fail exec) must stop the apuq server itself. Read through the test's own handle on that Popen.
    seen = []
    real_api = Fleet.api

    def api(self, *args, **kwargs):
        answer = real_api(self, *args, **kwargs)
        seen.append((self, self.server.poll()))  # control: the server answered and was running
        return answer

    def failed_start(root, name):
        with quiet_start():
            subprocess.run(["/nonexistent/apu-test-git", "init"], check=True)

    monkeypatch.setattr(Fleet, "api", api)
    monkeypatch.setattr(sys.modules[__name__], "bare_repo", failed_start)
    try:
        with pytest.raises(RuntimeError, match="failed to start"):
            Fleet(tmp_path)
        assert seen and seen[0][1] is None, "the server never answered: the probe measures nothing"
        server = seen[0][0].server
        diagnostic_ok = server.poll() is not None
        assert diagnostic_ok, "Fleet() raised after starting apuq serve and left the server running"
    finally:
        for fleet, _ in seen[:1]:
            if fleet.server.poll() is None:
                fleet.server.kill()
                fleet.server.wait(10)


def failure_report(error):
    # What `-l -vv` prints for this failure: every local of every kept frame, untruncated. Plain `-l` truncates long
    # reprs and can hide a value even when it is there (the #141 CSO proof needed -vv), so a check must not rely on it.
    return str(ExceptionInfo.from_exception(error).getrepr(showlocals=True, style="long", truncate_locals=False,
                                                            chain=True))


def test_a_fleet_whose_setup_fails_prints_no_identity_token(tmp_path, monkeypatch):
    # Fleet.__init__ writes each identity's token file in a loop; a later failure renders that frame under -l, so no
    # local may still hold a token (#141 CSO N1).
    seen = []
    real_api = Fleet.api

    def api(self, *args, **kwargs):
        seen.append(self)
        return real_api(self, *args, **kwargs)

    def failed_repo(root, name):
        raise OSError("forced bare_repo failure")

    monkeypatch.setattr(Fleet, "api", api)
    monkeypatch.setattr(sys.modules[__name__], "bare_repo", failed_repo)
    with pytest.raises(OSError, match="forced bare_repo failure") as caught:
        Fleet(tmp_path)
    report = failure_report(caught.value)
    rendered = "bin_dir" in report  # control: the report holds Fleet.__init__'s locals
    leaked = sum(value in report for value in seen[0].tokens.values()) if seen else -1
    del report
    assert rendered, "the report shows no Fleet.__init__ locals: the probe measures nothing"
    assert leaked == 0, f"{leaked} identity tokens in the -l report of a failed Fleet()"


def test_a_seat_whose_barrier_cannot_be_made_prints_no_seat_env(tmp_path):
    # run_seats makes its barrier directory before any start; a failure there renders run_seats' locals under -l, so
    # the caller's extra env must already be quiet. No child starts here.
    class NoRootFleet:
        root = tmp_path / "missing-fleet-root"  # mkdir() of a barrier under it raises FileNotFoundError

    with pytest.raises(FileNotFoundError) as caught:
        run_seats(NoRootFleet(), {"w/codex": "codex"}, FLEET_CANARY=FLEET_CANARY)
    report = failure_report(caught.value)
    # control: the seats dict as -l renders it (single quotes); the traceback's source line has double quotes, so
    # this is False when locals are off (review pre-read 640d287 NIT-1: "barrier" is in the source line too)
    rendered = "{'w/codex': 'codex'}" in report
    leaked = report.count(FLEET_CANARY)
    del report
    assert rendered, "the report shows no run_seats locals: the probe measures nothing"
    assert leaked == 0, f"the seat env canary is in the -l report of a failed barrier {leaked} times"


def test_a_seat_whose_start_fails_prints_no_seat_env(fleet, monkeypatch):
    # run_seats and Fleet.worker hold the seat's extra env (FLEET_BARRIER, the caller's values) in a local dict that
    # -l renders when the worker's start fails (#141 CSO N2).
    def failed_start(*args, **kwargs):
        raise OSError("forced worker start failure")

    monkeypatch.setattr(subprocess, "Popen", failed_start)
    with pytest.raises(RuntimeError, match="failed to start") as caught:
        run_seats(fleet, {"w/codex": "codex"}, FLEET_CANARY=FLEET_CANARY)
    report = failure_report(caught.value)
    # control: the seats dict as -l renders it (single quotes); the traceback's source line has double quotes, so
    # this is False when locals are off (review pre-read 640d287 NIT-1: "barrier" is in the source line too)
    rendered = "{'w/codex': 'codex'}" in report
    leaked = report.count(FLEET_CANARY)
    del report
    assert rendered, "the report shows no run_seats locals: the probe measures nothing"
    assert leaked == 0, f"the seat env canary is in the -l report {leaked} times"


def test_a_fleet_whose_server_fails_to_start_closes_its_log(tmp_path, monkeypatch):
    # The server's log is opened before the server's Popen; a failed start must not leave that handle open (#141 CSO N3).
    handles = []

    def failed_start(*args, stdout=None, **kwargs):
        handles.append(stdout)
        raise OSError("forced apuq serve start failure")

    monkeypatch.setattr(subprocess, "Popen", failed_start)
    try:
        with pytest.raises(RuntimeError, match="failed to start"):
            Fleet(tmp_path)
        assert len(handles) == 1 and handles[0] is not None, "the server's start was never reached: nothing measured"
        assert handles[0].closed, "Fleet() failed to start apuq serve and left server.log open"
    finally:
        for handle in handles:
            if handle is not None and not handle.closed:
                handle.close()


def test_a_seat_whose_start_fails_closes_its_log(fleet, monkeypatch):
    # Fleet.worker opens the seat's log before the worker's Popen; a failed start must not leave that handle open
    # (same class as #141 CSO N3).
    handles = []

    def failed_start(*args, stdout=None, **kwargs):
        handles.append(stdout)
        raise OSError("forced worker start failure")

    monkeypatch.setattr(subprocess, "Popen", failed_start)
    try:
        with pytest.raises(RuntimeError, match="failed to start"):
            fleet.worker("w/codex", "codex")
        assert len(handles) == 1 and handles[0] is not None, "the worker's start was never reached: nothing measured"
        assert handles[0].closed, "a failed worker start left the seat's log open"
    finally:
        for handle in handles:
            if handle is not None and not handle.closed:
                handle.close()


def run_seats(fleet, seats, timeout=120, **env):
    env = QuietEnv(env)  # before any filesystem work: a failed barrier mkdir renders this frame under -l (#143 peer B1)
    barrier = fleet.root / f"barrier-{len(list(fleet.root.glob('barrier-*')))}"
    barrier.mkdir()
    env = QuietEnv({"FLEET_BARRIER": str(barrier), "FLEET_SEATS": str(len(seats)), **env})
    procs = [fleet.worker(identity, harness, **env) for identity, harness in seats.items()]
    codes = {}
    for (identity, _), (proc, stream) in zip(seats.items(), procs):
        codes[identity] = proc.wait(timeout=timeout)
        stream.close()
    return codes


@needs_waitid
def test_one_queue_splits_across_a_claude_and_a_codex_seat_and_reads_back(fleet):
    refs = fleet.enqueue(TASKS)
    codes = run_seats(fleet, SEATS)
    assert codes == {identity: 0 for identity in SEATS}
    goals = {g["ref"]: g for g in fleet.api("GET", "/queues/fleet/goals")["goals"]}
    assert set(goals) == set(refs) and all(g["state"] == "testing" for g in goals.values())
    by_seat = {identity: [r for r in refs if goals[r]["worker"] == identity] for identity in SEATS}
    assert all(by_seat.values()), f"both seats must take work: {[len(v) for v in by_seat.values()]}"
    for ref, goal in goals.items():
        harness = SEATS[goal["worker"]]
        receipt = fleet.api("GET", f"/goals/{ref}/commits/{goal['evidence']['commit_id']}")
        # Each answer is attributed to the seat whose harness produced it, and read back from the queue.
        assert receipt["actor"] == goal["worker"] and receipt["response"] == f"{harness}:{goal['goal']}"
        history = fleet.api("GET", f"/queues/fleet/conversations/{goal['conversation'].split(':')[1]}")
        assert history["revision"] == 1 and [c["response"] for c in history["commits"]] == [receipt["response"]]
        argv = json.loads((fleet.trace / f"{harness}-{goal['goal']}").read_text())
        if harness == "codex":
            assert argv[:3] == ["exec", "--sandbox", "read-only"]
        elif harness == "cursor":
            assert argv[:3] == ["-p", "--output-format", "stream-json"]
        else:
            assert "--output-format" in argv and "json" in argv
    assert sum(1 for _ in fleet.trace.iterdir()) == TASKS  # each task executed exactly once


def test_a_seat_without_a_grant_changes_nothing(fleet):
    fleet.enqueue(2)
    before = fleet.api("GET", "/queues/fleet/goals")
    codes = run_seats(fleet, {"outsider": "codex"})
    assert codes["outsider"] != 0
    assert fleet.api("GET", "/queues/fleet/goals") == before and not any(fleet.trace.iterdir())


@needs_waitid
def test_a_malformed_codex_answer_records_nothing_and_the_claude_seat_takes_the_task(fleet):
    refs = fleet.enqueue(1)
    codes = run_seats(fleet, {"w/codex": "codex"}, FLEET_CODEX_PLAIN="1")
    assert codes["w/codex"] != 0
    goal = fleet.api("GET", f"/goals/{refs[0]}")
    assert goal["state"] == "todo" and goal["worker"] is None  # released, no bogus answer stored
    assert fleet.api("GET", "/queues/fleet/conversations/c1")["commits"] == []
    assert run_seats(fleet, {"w/claude": "claude-code"}) == {"w/claude": 0}
    goal = fleet.api("GET", f"/goals/{refs[0]}")
    receipt = fleet.api("GET", f"/goals/{refs[0]}/commits/{goal['evidence']['commit_id']}")
    assert goal["worker"] == "w/claude" and receipt["response"] == "claude-code:task-1"
