#!/usr/bin/env python3
"""Exercise real APU worker processes against a pinned real APUQ HTTP server.

Run in an environment with APU and APUQ dependencies installed::

    python tests/integration/g032_joint.py --apuq-source /path/to/apuq

The source may also be a Git clone URL. It is cloned into a temporary directory;
no peer checkout is changed. A deterministic fake Claude executable tests the
harness boundary without spending model tokens. This is basic queue integration,
NOT proof of conversation history, follow-ups, compaction or crash recovery.
By default both default-WIP phases run: three active workers, then one held task
plus two active workers. --phase wip4-held retains the configured-four fixture.
Synthetic credentials exist only in protected temporary files / HTTP headers.
"""
from __future__ import annotations

import argparse
from collections import Counter
import hashlib
import json
import os
import re
from pathlib import Path
import secrets
import socket
import subprocess
import sys
import tempfile
import time
import urllib.error
import urllib.request

APUQ_HEAD = "2acaa052569638d68fa22d58c06d863ace0b1eaa"  # single source: must equal APU's pyproject pin
APU_ROOT = Path(__file__).resolve().parents[2]


def command(argv, **kwargs):
    result = subprocess.run(argv, capture_output=True, text=True, **kwargs)  # launch: the apu and git commands this scenario passes to command()
    if result.returncode:
        # Child output may contain credentials; report only the exit status.
        raise RuntimeError(f"integration subprocess exited {result.returncode}")
    return result.stdout.strip()


def protected(path, text):
    with open(path, "w", opener=lambda name, flags: os.open(name, flags, 0o600)) as stream:
        stream.write(text)


def check_claim_refusal(refusal):
    assert refusal["missing_grant"] == {"right": "run", "queue": "joint", "principal": "outsider"}
    assert refusal["detail"] == "missing grant: run on joint for outsider"


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--apuq-source", required=True, help="Git URL or local clone containing pinned APUQ commit")
    parser.add_argument("--apuq-head", default=APUQ_HEAD, help="Exact committed queue revision")
    parser.add_argument("--phase", choices=("all", "default3", "default3-held", "wip4-held"), default="all")
    args = parser.parse_args()
    if not re.fullmatch(r"[0-9a-f]{40}", args.apuq_head):
        parser.error("--apuq-head must be a full lowercase commit SHA")
    if args.phase == "all":
        phases = []
        for phase in ("default3", "default3-held"):
            output = command([sys.executable, str(Path(__file__).resolve()),
                              "--apuq-source", args.apuq_source, "--apuq-head", args.apuq_head, "--phase", phase])
            phases.append(json.loads(output))
        assert all(phase["result"] == "pass" for phase in phases)
        print(json.dumps({"result": "pass", "phases": phases}, sort_keys=True))
        return
    has_held = args.phase.endswith("-held")
    expected_wip = 4 if args.phase == "wip4-held" else 3
    expected_peak = min(3, expected_wip - int(has_held))
    processes = []
    logs = []
    tokens = {name: secrets.token_urlsafe(48) for name in
              ("owner", "verifier", "w/1", "w/2", "w/3", "w/held", "outsider", "invalid")}
    started = time.monotonic()
    with tempfile.TemporaryDirectory(prefix="g032-joint-") as temporary:
        root = Path(temporary)
        os.chmod(root, 0o700)
        try:
            queue_source = root / "apuq"
            command(["git", "clone", "--quiet", "--no-hardlinks", args.apuq_source, str(queue_source)])
            command(["git", "checkout", "--quiet", "--detach", args.apuq_head], cwd=queue_source)
            assert command(["git", "rev-parse", "HEAD"], cwd=queue_source) == args.apuq_head
            document = {"version": 1, "identities": {
                name: hashlib.sha256(token.encode()).hexdigest()
                for name, token in tokens.items() if name != "invalid"}}
            protected(root / "hashes.json", json.dumps(document))
            for name, token in tokens.items():
                protected(root / (name.replace("/", "-") + ".token"), token)
            with socket.socket() as sock:
                sock.bind(("127.0.0.1", 0))
                port = sock.getsockname()[1]
            base = f"http://127.0.0.1:{port}"

            def api(method, path, identity="owner", body=None, expected=200):
                request = urllib.request.Request(base + path, method=method,
                    headers={"Authorization": "Bearer " + tokens[identity], "Content-Type": "application/json"},
                    data=None if body is None else json.dumps(body).encode())
                try:
                    response = urllib.request.urlopen(request, timeout=10)
                except urllib.error.HTTPError as error:
                    response = error
                with response:
                    status, payload = response.status, json.load(response)
                assert status == expected, f"{method} {path}: expected {expected}, got {status}"
                return payload

            def launch(argv, cwd, env, name):
                stream = (root / (name + ".log")).open("w+")
                logs.append(stream)
                process = subprocess.Popen(argv, cwd=cwd, env=env, stdout=stream, stderr=subprocess.STDOUT)  # launch: the apu commands this scenario builds for launch()
                processes.append(process)
                return process, stream

            server_env = {**os.environ, "PYTHONPATH": str(queue_source)}
            server, _ = launch([sys.executable, "-m", "apuq", "serve", "--db", str(root / "queue.db"),
                "--tokens", str(root / "hashes.json"), "--host", "127.0.0.1", "--port", str(port)],
                queue_source, server_env, "server")
            deadline = time.monotonic() + 120
            while True:
                assert server.poll() is None, "APUQ server exited before readiness"
                try:
                    if api("GET", "/whoami")["identity"] == "owner":
                        break
                except (OSError, urllib.error.URLError):
                    pass
                assert time.monotonic() < deadline, "APUQ readiness timed out"
                time.sleep(0.1)
            queue_body = {"name": "joint", "apu_type": "w"}
            if args.phase == "wip4-held":
                queue_body["wip"] = 4
            # Omitting wip, rather than sending 3, exercises the server default.
            queue = api("POST", "/queues", body=queue_body, expected=201)
            assert queue["wip"] == expected_wip
            assert api("GET", "/queues/joint")["wip"] == expected_wip
            api("POST", "/queues/joint/grants", body={"principal": "verifier", "right": "verify"}, expected=201)
            acceptance = [{"check": "response includes goal, brief and constraints"},
                          {"check": "unauthorized worker cannot claim", "known_negative": True}]
            held = None
            if has_held:
                held = api("POST", "/queues/joint/goals", body={"goal": "held task", "acceptance": acceptance,
                           "assignee": "w/held", "size": "S"}, expected=201)["ref"]
                api("POST", f"/goals/{held}/claim", "w/held")
            goals = {}
            for index in range(10):
                markers = [f"goal-marker-{index}", f"brief-marker-{index}", f"constraint-marker-{index}"]
                goal = api("POST", "/queues/joint/goals", body={"goal": markers[0], "brief": markers[1],
                    "constraints": markers[2], "acceptance": acceptance, "verifier": "verifier", "size": "S"}, expected=201)
                goals[goal["ref"]] = markers
            before_denials = api("GET", "/queues/joint/goals")["goals"]
            api("POST", "/queues/joint/claim", "invalid", expected=401)
            refusal = api("POST", "/queues/joint/claim", "outsider", expected=403)
            check_claim_refusal(refusal)
            assert api("GET", "/queues/joint/goals")["goals"] == before_denials, "direct refusal mutated tasks"
            repo = root / "fixture"
            command(["git", "init", "--quiet", str(repo)])
            (repo / "README.txt").write_text("G032 local repository fixture\n")
            command(["git", "add", "README.txt"], cwd=repo)
            command(["git", "-c", "user.name=G032 fixture", "-c", "user.email=fixture@example.invalid",
                     "commit", "--quiet", "-m", "fixture"], cwd=repo)
            spec = root / "agent.yaml"
            spec.write_text(json.dumps({"name": "joint", "model": {"provider": "anthropic", "id": "claude-test"},
                "harness": {"name": "claude-code"}, "repos": [{"url": repo.as_uri(), "path": "fixture"}]}))
            binaries = root / "bin"
            binaries.mkdir()
            fake = binaries / "claude"
            fake.write_text(f"#!{sys.executable}\nimport json, sys, time\ntime.sleep(0.6)\n"
                            "print(json.dumps({'result': sys.stdin.read()}))\n")
            fake.chmod(0o700)

            def worker(identity):
                argv = [sys.executable, "-m", "apu", "work", str(spec), "--queue", base + "/queues/joint",
                    "--token-file", str(root / (identity.replace("/", "-") + ".token")),
                    "--legacy-goals", "--idle-timeout", "2", "--poll-interval", "0.1",
                    "--heartbeat-interval", "0.2", "--task-timeout", "15"]
                env = {**os.environ, "PATH": str(binaries) + os.pathsep + os.environ.get("PATH", ""),
                       "PYTHONPATH": str(APU_ROOT), "APU_HOME": str(root / identity.replace("/", "-")),
                       "TMPDIR": str(root)}
                return launch(argv, APU_ROOT, env, identity.replace("/", "-"))

            denied, denied_log = worker("invalid")
            assert denied.wait(timeout=30) != 0, "unauthorized worker succeeded"
            denied_log.flush()
            denied_log.seek(0)
            denied_output = denied_log.read()
            assert "401" in denied_output or "unauthor" in denied_output.lower(), "worker did not report authorization refusal"
            assert '"event": "claimed"' not in denied_output, "unauthenticated worker claimed a task"
            outsider, outsider_log = worker("outsider")
            assert outsider.wait(timeout=30) != 0, "worker without queue grant succeeded"
            outsider_log.flush()
            outsider_log.seek(0)
            outsider_output = outsider_log.read()
            assert "403" in outsider_output and "missing grant: run on joint for outsider" in outsider_output
            assert '"event": "claimed"' not in outsider_output, "worker without grant claimed a task"
            before = api("GET", "/queues/joint/goals")["goals"]
            assert before == before_denials, "refused worker changed queue records"
            assert all(g["state"] == "todo" for g in before if g["ref"] in goals), "denied worker mutated tasks"
            workers = [worker(f"w/{number}") for number in range(1, 4)]
            for process, _ in workers:
                assert process.wait(timeout=60) == 0, "worker exited unsuccessfully"
            claims = Counter()
            intervals = []
            for ref, markers in goals.items():
                goal = api("GET", f"/goals/{ref}")
                diagnostic_ok = bool(goal["state"] == "testing")
                assert diagnostic_ok, 'diagnostic check failed: tests/integration/g032_joint.py:206'
                serialized = json.dumps(goal["evidence"])
                assert all(marker in serialized for marker in markers), f"{ref}: task context missing from response"
                events = api("GET", f"/goals/{ref}/log")["log"]
                claimed = [e for e in events if e["event"] == "claim"]
                submitted = [e for e in events if e["event"] == "evidence"]
                diagnostic_ok = bool(len(claimed) == len(submitted) == 1)
                assert diagnostic_ok, 'diagnostic check failed: tests/integration/g032_joint.py:212'
                actor = claimed[0]["actor"]
                assert actor == submitted[0]["actor"] == goal["worker"], f"{ref}: actor mismatch"
                assert actor in {"w/1", "w/2", "w/3"}
                claims[actor] += 1
                intervals.extend([(claimed[0]["at"], 1), (submitted[0]["at"], -1)])
                assert any(e["event"] == "heartbeat" for e in events), f"{ref}: no heartbeat"
                api("POST", f"/goals/{ref}/transition", actor, {"action": "pass", "note": "self-pass negative"}, expected=403)
                passed = api("POST", f"/goals/{ref}/transition", "verifier", {"action": "pass",
                    "note": "Harness context markers, one claim/result, heartbeat and refusal controls checked."})
                assert passed["state"] == "done"
            # With a held task and default WIP, only two slots are available;
            # the queue does not promise fair allocation to all three contenders.
            assert len(claims) >= expected_peak, "too few cores pulled work"
            running = peak = 0
            for _, delta in sorted(intervals):
                running += delta
                peak = max(peak, running)
            assert peak == expected_peak, f"expected {expected_peak} overlapping workers, saw {peak}"
            assert peak + int(has_held) <= expected_wip, "queue exceeded its WIP cap including held task"
            if has_held:
                held_goal = api("GET", f"/goals/{held}")
                assert held_goal["state"] == "in_progress" and held_goal["worker"] == "w/held", "held task was changed"
                held_events = api("GET", f"/goals/{held}/log")["log"]
                assert sum(e["event"] == "claim" for e in held_events) == 1
                assert not any(e["event"] == "evidence" for e in held_events)
            final_goals = api("GET", "/queues/joint/goals")["goals"]
            assert len(final_goals) == 10 + int(has_held) and sum(g["state"] == "done" for g in final_goals) == 10
            summary = {"result": "pass", "apu_head": command(["git", "rev-parse", "HEAD"], cwd=APU_ROOT),
                "apu_tracked_changes": bool(command(["git", "status", "--porcelain", "--untracked-files=no"], cwd=APU_ROOT)), "apuq_head": args.apuq_head,
                "phase": args.phase, "queue_wip": expected_wip, "tasks": 10,
                "claims_by_core": dict(claims), "peak_concurrency": peak,
                "held_tasks": int(has_held), "peak_in_progress_including_held": peak + int(has_held),
                "final_state_counts": dict(Counter(g["state"] for g in final_goals)),
                "held_task_unchanged": True if has_held else None, "unauthorized_worker_refused": True,
                "worker_self_pass_refused": True, "missing_grant_worker_refused": True, "verifier_identity": "verifier",
                "harness": "deterministic fake Claude subprocess (no model)",
                "outside_basic_phase": ["conversation read/write protocol", "rolling follow-ups", "compaction"],
                "not_tested": ["crash recovery"],
                "seconds": round(time.monotonic() - started, 3)}
        finally:
            for process in processes:
                if process.poll() is None:
                    process.terminate()
                    try:
                        process.wait(timeout=10)
                    except subprocess.TimeoutExpired:
                        process.kill()
                        process.wait(timeout=10)
            for stream in logs:
                stream.flush()
                stream.seek(0)
                output = stream.read()
                stream.close()
                diagnostic_ok = bool(all(token not in output for token in tokens.values()))
                assert diagnostic_ok, 'diagnostic check failed: tests/integration/g032_joint.py:266'
        print(json.dumps(summary, sort_keys=True))


if __name__ == "__main__":
    main()
