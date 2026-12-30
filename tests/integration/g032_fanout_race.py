#!/usr/bin/env python3
"""Deterministic real-HTTP fanout and same-conversation publication race.

A fake Claude subprocess barriers both children after reading revision 1.
The winner publishes revision 2; the loser must rerun with fresh revision 2.
No model service is called, and this is not independent peer certification.
"""
from __future__ import annotations

import argparse
from datetime import datetime
import hashlib
import json
import os
from pathlib import Path
import secrets
import socket
import subprocess
import sys
import tempfile
import time
import urllib.error
import urllib.request

from g032_joint import APUQ_HEAD, command, protected

APU_SOURCE = Path(__file__).resolve().parents[2]


def default_apu_head():
    """The commit of the checkout this script is run from, or None when it is not a git checkout.
    Never a constant: a fixed revision goes stale with the next commit and the run then tests an older APU."""
    done = subprocess.run(["git", "-C", str(APU_SOURCE), "rev-parse", "HEAD"], capture_output=True, text=True, timeout=30)
    head = done.stdout.strip()
    return head if done.returncode == 0 and len(head) == 40 else None
ACCEPTANCE = [{"check": "response preserved exactly once with sibling context after race"},
              {"check": "stale revision cannot publish", "known_negative": True}]


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--apuq-source", required=True)
    parser.add_argument("--apu-head", default=None, help="APU commit to test (default: this checkout's HEAD)")
    parser.add_argument("--apuq-head", default=APUQ_HEAD)
    args = parser.parse_args()
    if args.apu_head is None:
        args.apu_head = default_apu_head()
        if args.apu_head is None:
            parser.error("not a git checkout: pass --apu-head <full commit SHA>")
    for head in (args.apu_head, args.apuq_head):
        if len(head) != 40 or any(c not in "0123456789abcdef" for c in head):
            parser.error("component heads must be full lowercase commit SHAs")
    started = time.monotonic()
    tokens = {identity: secrets.token_urlsafe(48) for identity in ("owner", "verifier", "w/1", "w/2", "w/3", "w/4")}
    processes, logs = [], []

    def stop(proc):
        if proc.poll() is None:
            proc.terminate()
            try:
                proc.wait(timeout=10)
            except subprocess.TimeoutExpired:
                proc.kill()
                proc.wait(timeout=10)

    with tempfile.TemporaryDirectory(prefix="g032-fanout-race-") as temporary:
        root = Path(temporary)
        root.chmod(0o700)
        try:
            apu = root / "apu"
            queue = root / "apuq"
            for source, clone, head in ((str(APU_SOURCE), apu, args.apu_head), (args.apuq_source, queue, args.apuq_head)):
                command(["git", "clone", "--quiet", "--no-hardlinks", source, str(clone)])
                command(["git", "checkout", "--quiet", "--detach", head], cwd=clone)
                assert command(["git", "rev-parse", "HEAD"], cwd=clone) == head
                assert not command(["git", "status", "--porcelain", "--untracked-files=no"], cwd=clone)
            protected(root / "hashes.json", json.dumps({"version": 1, "identities": {
                name: hashlib.sha256(token.encode()).hexdigest() for name, token in tokens.items()}}))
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

            server, _ = launch([sys.executable, "-m", "apuq", "serve", "--db", str(root / "queue.db"),
                "--tokens", str(root / "hashes.json"), "--host", "127.0.0.1", "--port", str(port)],
                queue, {**os.environ, "PYTHONPATH": str(queue)}, "server")
            deadline = time.monotonic() + 120
            while True:
                assert server.poll() is None, "queue server exited before readiness"
                try:
                    if api("GET", "/whoami")["identity"] == "owner":
                        break
                except (OSError, urllib.error.URLError):
                    pass
                assert time.monotonic() < deadline, "queue readiness timed out"
                time.sleep(.1)
            assert api("POST", "/queues", body={"name": "race", "apu_type": "w", "protocol": "conversation"}, expected=201)["wip"] == 3
            api("POST", "/queues/race/grants", body={"principal": "verifier", "right": "verify"}, expected=201)
            history = [{"role": "user", "content": "KEEP the original decision and all sibling responses"}]
            context = {"required": "KEEP immutable reference"}
            conversation_path = "/queues/race/conversations/fanout"
            api("POST", "/queues/race/conversations", body={"id": "fanout", "objective": "Complete fanout without lost context",
                "instructions": "Preserve all sibling responses", "context": context, "messages": history,
                "required_markers": ["KEEP"]}, expected=201)
            root_ref = api("POST", "/queues/race/goals", body={"goal": "root", "instructions": "instructions-root",
                "context_refs": ["required"], "conversation": "race:fanout", "assignee": "w/1",
                "verifier": "verifier", "acceptance": ACCEPTANCE, "size": "S"}, expected=201)["ref"]
            repo = root / "fixture"
            command(["git", "init", "--quiet", str(repo)])
            (repo / "README.txt").write_text("Fanout fixture\n")
            command(["git", "add", "README.txt"], cwd=repo)
            command(["git", "-c", "user.name=G032 fixture", "-c", "user.email=fixture@example.invalid",
                "commit", "--quiet", "-m", "fixture"], cwd=repo)
            spec = root / "agent.yaml"
            spec.write_text(json.dumps({"name": "race", "model": {"provider": "anthropic", "id": "claude-test"},
                "harness": {"name": "claude-code"}, "repos": [{"url": repo.as_uri(), "path": "fixture"}]}))
            binaries, trace = root / "bin", root / "trace"
            binaries.mkdir()
            trace.mkdir()
            children = [{"queue": "race", "goal": stage, "instructions": "instructions-" + stage,
                "context_refs": ["required"], "assignee": actor, "verifier": "verifier", "acceptance": ACCEPTANCE,
                "size": "S"} for stage, actor in (("left", "w/2"), ("right", "w/3"))]
            settings = {"trace": str(trace), "context": context, "followups": children}
            fake = binaries / "claude"
            fake.write_text(f"#!{sys.executable}\n" + "import json, sys, time\nfrom pathlib import Path\nattempt_started_ns = time.monotonic_ns()\n" +
                "settings = " + repr(settings) + "\n" + '''data = json.loads(sys.stdin.read().split("CONVERSATION INPUT:\\n", 1)[1])
stage, revision = data["goal"], data["revision"]
assert stage in ("root", "left", "right", "independent")
assert data["context"] == settings["context"]
assert data["instructions"] == "instructions-" + stage
assert data["objective"] == "Complete fanout without lost context"
assert data["conversation_instructions"] == "Preserve all sibling responses"
assert "KEEP" in data["messages"][0]["content"]
trace = Path(settings["trace"])
response = "response-" + stage
if stage in ("root", "independent"):
    assert revision == 0
    followups = settings["followups"] if stage == "root" else []
else:
    followups = []
    assert revision in (1, 2)
    assert {"role": "assistant", "content": "response-root"} in data["messages"]
    if revision == 2:
        sibling = "right" if stage == "left" else "left"
        assert {"role": "assistant", "content": "response-" + sibling} in data["messages"]
        response += " after seeing response-" + sibling
# Exclusive creation fails if the worker reexecutes the same input unexpectedly.
with (trace / (stage + "-" + str(revision) + ".json")).open("x") as output:
    json.dump(data, output)
if stage in ("left", "right") and revision == 1:
    deadline = time.monotonic() + 30
    while not (trace / "release").exists():
        assert time.monotonic() < deadline, "race barrier timed out"
        time.sleep(.02)
answer = json.dumps({"result": json.dumps({"response": response, "followups": followups, "compaction": None})})
attempt_ended_ns = time.monotonic_ns()
with (trace / (stage + "-" + str(revision) + ".timing")).open("x") as output:
    json.dump({"stage": stage, "input_revision": revision, "start_monotonic_ns": attempt_started_ns,
               "end_monotonic_ns": attempt_ended_ns,
               "seconds": (attempt_ended_ns - attempt_started_ns) / 1e9}, output)
print(answer)
''')
            fake.chmod(0o700)

            # Observe the existing execute function without changing its body or
            # bypassing argparse/CLI dispatch. The child harness remains separate.
            launcher = root / "timed_worker.py"
            launcher.write_text("import json, runpy, time\nfrom pathlib import Path\nimport apu.work as worker_module\n" +
                "trace = Path(" + repr(str(trace)) + ")\n" + r'''original_execute = worker_module.execute

def timed_execute(spec, base, harness, prompt, client, goal, heartbeat, timeout):
    data = json.loads(prompt.split("CONVERSATION INPUT:\n", 1)[1])
    start = time.monotonic_ns()
    returned = False
    try:
        result = original_execute(spec, base, harness, prompt, client, goal, heartbeat, timeout)
        returned = True
        return result
    finally:
        end = time.monotonic_ns()
        record = {"goal_ref": goal["ref"], "stage": data["goal"], "input_revision": data["revision"],
                  "start_monotonic_ns": start, "end_monotonic_ns": end, "seconds": (end-start)/1e9,
                  "returned": returned}
        with (trace / (data["goal"] + "-" + str(data["revision"]) + ".execution")).open("x") as output:
            json.dump(record, output)

worker_module.execute = timed_execute
runpy.run_module("apu", run_name="__main__")
''')

            def worker(actor):
                name = actor.replace("/", "-")
                return launch([sys.executable, str(launcher), "work", str(spec), "--queue", base + "/queues/race",
                    "--token-file", str(root / (name + ".token")), "--max-tasks", "1", "--idle-timeout", "2",
                    "--poll-interval", ".1", "--heartbeat-interval", ".2", "--task-timeout", "40"], apu,
                    {**os.environ, "PATH": str(binaries) + os.pathsep + os.environ.get("PATH", ""),
                     "PYTHONPATH": str(apu), "APU_HOME": str(root / name), "TMPDIR": str(root)}, name)

            def finish(worker_pair):
                process, stream = worker_pair
                code = process.wait(timeout=60)
                stream.flush()
                stream.seek(0)
                output = stream.read()
                for token in tokens.values():
                    output = output.replace(token, "[redacted]")
                diagnostic_ok = bool(code == 0)
                assert diagnostic_ok, "diagnostic check failed: tests/integration/g032_fanout_race.py:214"
                return [json.loads(line) for line in output.splitlines() if line.startswith("{")]

            root_events = finish(worker("w/1"))
            parent = api("GET", "/goals/" + root_ref)
            assert parent["state"] == "testing"
            root_receipt = api("GET", f"/goals/{root_ref}/commits/{parent['evidence']['commit_id']}")
            assert len(root_receipt["followups"]) == 2 and root_receipt["response"] == "response-root"
            goals = api("GET", "/queues/race/goals")["goals"]
            child_goals = {goal["goal"]: goal for goal in goals if goal["ref"] != root_ref}
            assert set(child_goals) == {"left", "right"}
            diagnostic_ok = bool({child["ref"] for child in root_receipt["followups"]} == {g["ref"] for g in child_goals.values()})
            assert diagnostic_ok, "diagnostic check failed: tests/integration/g032_fanout_race.py:226"
            for stage, goal in child_goals.items():
                assert goal["origin"] == root_ref and goal["continuation_depth"] == 1
                assert goal["conversation"] == "race:fanout" and goal["context_revision"] == 1
                assert goal["instructions"] == "instructions-" + stage and goal["context_refs"] == ["required"]
            left, right = worker("w/2"), worker("w/3")
            deadline = time.monotonic() + 30
            while not all((trace / (stage + "-1.json")).exists() for stage in ("left", "right")):
                assert all(pair[0].poll() is None for pair in (left, right)), "child exited before same-revision barrier"
                assert time.monotonic() < deadline, "children did not both read revision 1"
                time.sleep(.05)
            barrier_started = time.monotonic()
            before = api("GET", conversation_path)
            assert before["revision"] == 1 and len(before["commits"]) == 1
            # Both shared-conversation claims stay active while unrelated work
            # uses the third default-WIP slot and completes independently.
            api("POST", "/queues/race/conversations", body={"id": "independent",
                "objective": "Complete fanout without lost context", "instructions": "Preserve all sibling responses",
                "context": context, "messages": history}, expected=201)
            independent = api("POST", "/queues/race/goals", body={"goal": "independent",
                "instructions": "instructions-independent", "context_refs": ["required"],
                "conversation": "race:independent", "assignee": "w/4", "verifier": "verifier",
                "acceptance": ACCEPTANCE, "size": "S"}, expected=201)
            independent_started = time.monotonic()
            independent_events = finish(worker("w/4"))
            independent_seconds = time.monotonic() - independent_started
            independent_result = api("GET", "/goals/" + independent["ref"])
            assert independent_result["state"] == "testing" and independent_result["worker"] == "w/4"
            independent_history = api("GET", "/queues/race/conversations/independent")
            assert independent_history["revision"] == 1 and len(independent_history["commits"]) == 1
            assert independent_history["revisions"][1]["messages"] == history + [
                {"role": "user", "content": "independent"}, {"role": "assistant", "content": "response-independent"}]
            assert api("GET", conversation_path) == before, "shared conversation advanced before barrier release"
            assert not (trace / "release").exists()
            assert all(api("GET", "/goals/" + g["ref"])["state"] == "in_progress" for g in child_goals.values())
            assert api("POST", f"/goals/{independent['ref']}/transition", "verifier", {"action": "pass",
                "note": "Independent conversation completed while two shared-conversation tasks remained gated."})["state"] == "done"
            held_claim = api("GET", "/goals/" + child_goals["left"]["ref"])
            assert held_claim["state"] == "in_progress" and held_claim["worker"] == "w/2"
            stale_body = {"commit_id": "stale-negative", "claim_generation": held_claim["claim_generation"],
                          "expected_revision": 0, "response": "MUST-NOT-STORE", "followups": [], "compaction": None}
            stale = api("POST", f"/goals/{held_claim['ref']}/commit", "w/2", stale_body, expected=409)
            assert stale["error"] == "RevisionConflict" and stale["current_revision"] == 1
            assert api("GET", conversation_path) == before, "stale revision mutated history"
            api("GET", f"/goals/{held_claim['ref']}/commits/stale-negative", "w/2", expected=404)
            barrier_seconds = time.monotonic() - barrier_started
            (trace / "release").touch()
            left_events, right_events = finish(left), finish(right)
            retries = [event for event in left_events + right_events if event.get("event") == "revision_retry"]
            assert len(retries) == 1 and retries[0]["revision"] == 2 and retries[0]["retry"] == 1
            traces = {path.stem: json.loads(path.read_text()) for path in trace.glob("*.json")}
            assert set(traces) in ({"root-0", "independent-0", "left-1", "right-1", "left-2"},
                                   {"root-0", "independent-0", "left-1", "right-1", "right-2"})
            loser = "left" if "left-2" in traces else "right"
            winner = "right" if loser == "left" else "left"
            final = api("GET", conversation_path, "verifier")
            assert final["revision"] == 3 and len(final["commits"]) == 3
            assert [revision["revision"] for revision in final["revisions"]] == [0, 1, 2, 3]
            assert final["revisions"][0]["messages"] == history
            # Only the root is an owner turn (apuq #140): its goal text joins the history; follow-ups add answers only.
            expected_messages = history + [{"role": "user", "content": "root"}] + [{"role": "assistant", "content": text} for text in
                ("response-root", "response-" + winner, "response-" + loser + " after seeing response-" + winner)]
            assert final["revisions"][3]["messages"] == expected_messages
            assert final["revisions"][2]["messages"] == expected_messages[:-1]
            assert "MUST-NOT-STORE" not in json.dumps(final)
            all_goals = api("GET", "/queues/race/goals")["goals"]
            assert len(all_goals) == 4
            current_goals = [g for g in all_goals if g["conversation"] == "race:fanout"]
            assert len(current_goals) == 3
            for goal in current_goals:
                assert goal["state"] == "testing"
                events = api("GET", f"/goals/{goal['ref']}/log")["log"]
                assert sum(event["event"] == "claim" for event in events) == 1
                assert sum(event["event"] == "execution_committed" for event in events) == 1
                receipt = api("GET", f"/goals/{goal['ref']}/commits/{goal['evidence']['commit_id']}", "verifier")
                records = [record for record in final["commits"] if record["goal"] == goal["ref"]]
                diagnostic_ok = bool(records == [receipt])
                assert diagnostic_ok, "diagnostic check failed: tests/integration/g032_fanout_race.py:300"
                assert receipt["actor"] == goal["worker"]
                assert len(receipt["followups"]) == (2 if goal["ref"] == root_ref else 0)
                assert api("POST", f"/goals/{goal['ref']}/transition", "verifier", {"action": "pass",
                    "note": "Read back unique response, durable lineage, ordered history and stale-revision control."})["state"] == "done"
            final_goals = api("GET", "/queues/race/goals")["goals"]
            assert all(goal["state"] == "done" for goal in final_goals)
            submitted = [event for event in root_events + left_events + right_events + independent_events
                         if event.get("event") == "submitted"]
            assert len(submitted) == 4
            execution_seconds = {event["ref"]: event["seconds"] for event in submitted}
            queue_waits = {}
            for goal in final_goals:
                log = api("GET", f"/goals/{goal['ref']}/log")["log"]
                creation_events = [event for event in log if event["event"] == "created"]
                claim_events = [event for event in log if event["event"] == "claim"]
                assert len(creation_events) == len(claim_events) == 1
                created_at, claimed_at = creation_events[0]["at"], claim_events[0]["at"]
                created_time = datetime.fromisoformat(created_at.replace("Z", "+00:00"))
                claimed_time = datetime.fromisoformat(claimed_at.replace("Z", "+00:00"))
                assert created_time.tzinfo is not None and claimed_time.tzinfo is not None
                goal_created = datetime.fromisoformat(goal["created_at"].replace("Z", "+00:00"))
                assert goal_created.tzinfo is not None and goal_created <= created_time <= claimed_time
                duration = (claimed_time - created_time).total_seconds()
                assert duration >= 0, "queue clock moved backwards"
                assert creation_events[0]["detail"]["state"] == "todo", "creation was not ready state"
                queue_waits[goal["ref"]] = {"stage": goal["goal"], "goal_created_at": goal["created_at"], "created_event_at": created_at,
                    "claimed_event_at": claimed_at, "seconds": duration}
            attempt_timings = []
            for timing_path in sorted(trace.glob("*.timing")):
                timing = json.loads(timing_path.read_text())
                assert timing_path.stem in traces, "timing has no validated input"
                assert timing["end_monotonic_ns"] >= timing["start_monotonic_ns"]
                timing["published"] = not (timing["stage"] == loser and timing["input_revision"] == 1)
                attempt_timings.append(timing)
            assert len(attempt_timings) == 5
            assert sum(attempt["published"] for attempt in attempt_timings) == 4
            discarded = [attempt for attempt in attempt_timings if not attempt["published"]]
            assert len(discarded) == 1 and discarded[0]["stage"] == loser
            execution_attempts = []
            for execution_path in sorted(trace.glob("*.execution")):
                timing = json.loads(execution_path.read_text())
                assert execution_path.stem in traces and timing["returned"] is True
                assert timing["goal_ref"] in queue_waits
                harness_timing = next(item for item in attempt_timings if
                    item["stage"] == timing["stage"] and item["input_revision"] == timing["input_revision"])
                assert (timing["start_monotonic_ns"] <= harness_timing["start_monotonic_ns"] <=
                        harness_timing["end_monotonic_ns"] <= timing["end_monotonic_ns"])
                timing["published"] = harness_timing["published"]
                execution_attempts.append(timing)
            assert len(execution_attempts) == 5
            execution_discarded = [item for item in execution_attempts if not item["published"]]
            assert len(execution_discarded) == 1
            summary = {"result": "pass", "apu_head": args.apu_head, "apuq_head": args.apuq_head,
                "clean_detached_worker": True, "tasks_done": 4, "fanout_tasks_done": 3, "independent_tasks_done": 1,
                "independent_progress_while_shared_gated": True, "root_followups": 2,
                "model_invocations": 5, "reexecutions": 1, "same_revision_child_inputs": [1, 1], "revision_retries": retries,
                "winner": winner, "loser_rerun": loser, "rerun_revision": 2,
                "commits": 4, "fanout_commits": 3, "revision_progression": [0, 1, 2, 3], "durable_responses_per_task": 1,
                "stale_revision_refused_without_mutation": True, "final_context_contains_all_responses": True,
                "harness": "deterministic fake Claude subprocess; real model held pending CSO",
                "submitted_execution_seconds": execution_seconds,
                "queue_waits": queue_waits,
                "queue_wait_definition": "seconds between APUQ authoritative created(todo) event and first claim event; same server UTC wall clock, includes fixture setup/worker launch delay; not isolated scheduler latency",
                "attempt_timings": attempt_timings,
                "attempt_timing_definition": "seconds from fake harness after imports/before prompt parsing to answer serialization complete/before timing-file write and stdout; per-process monotonic_ns delta; includes race barrier wait, excludes interpreter startup, APU repo preparation, HTTP commit, and conflict handling",
                "discarded_harness_attempt_seconds": discarded[0]["seconds"],
                "execution_attempts": execution_attempts,
                "execution_timing_observations": len(execution_attempts),
                "discarded_execute_seconds": execution_discarded[0]["seconds"],
                "total_execute_seconds": sum(item["seconds"] for item in execution_attempts),
                "execution_timing_definition": "test-only wrapper measures monotonic_ns immediately before/after original apu.work.execute unchanged; includes child startup, repo prep, fake harness, heartbeat supervision, output parsing and child cleanup; excludes task claim/input fetch, prompt construction, result commit and conflict handling; CLI still dispatched by runpy apu __main__ with original arguments; metadata parsing before measurement and trace write after measurement add test overhead outside the interval",
                "total_harness_attempt_seconds": sum(attempt["seconds"] for attempt in attempt_timings),
                "timing_limits": "submitted_execution_seconds are successful-attempt RunResult measurements; execute and nested harness durations have distinct boundaries and must not be added together; fixture setup, gating and test-wrapper overhead preclude performance benchmark claims; real-model tokens/cost/latency unmeasured; no real model",
                "queue_wait_observations": len(queue_waits), "attempt_timing_observations": len(attempt_timings),
                "shared_barrier_observed_seconds": round(barrier_seconds, 3),
                "independent_worker_wall_seconds": round(independent_seconds, 3),
                "seconds": round(time.monotonic() - started, 3)}
        finally:
            for proc in processes:
                stop(proc)
            for stream in logs:
                stream.flush()
                stream.seek(0)
                output = stream.read()
                stream.close()
                diagnostic_ok = bool(all(token not in output for token in tokens.values()))
                assert diagnostic_ok, "diagnostic check failed: tests/integration/g032_fanout_race.py:386"
        print(json.dumps(summary, sort_keys=True))


if __name__ == "__main__":
    main()
