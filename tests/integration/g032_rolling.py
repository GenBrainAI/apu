#!/usr/bin/env python3
"""Real HTTP APUQ + APU process A -> B -> C conversation integration.

Run: python tests/integration/g032_rolling.py --apuq-source /path/to/apuq
Uses a pinned detached queue clone, protected synthetic credentials, and a
fake Claude subprocess. This tests transport, persistence and protocol handling;
it does not certify real-model understanding or independent peer acceptance.
"""
from __future__ import annotations

import argparse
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

from g032_joint import APU_ROOT, APUQ_HEAD, command, protected

ACCEPTANCE = [{"check": "response and continuation survive restart"},
              {"check": "ungranted caller and missing context are refused", "known_negative": True}]
OBJECTIVE = "Carry KEEP decision through A B C"
INSTRUCTIONS = "Preserve KEEP and pending instructions"
CONTEXT = {"required": "KEEP: use the blue option"}
A_SUMMARY = "KEEP: use the blue option. response-A recorded. stage-B instructions-B and stage-C instructions-C pending. " + "background " * 100
SUMMARY = "KEEP: use the blue option. response-A and response-B recorded. stage-C instructions-C pending."


def envelope(stage):
    followups = []
    if stage in ("A", "B"):
        next_stage = "B" if stage == "A" else "C"
        followups = [{"queue": "rolling", "goal": "stage-" + next_stage,
            "instructions": "instructions-" + next_stage, "context_refs": ["required"],
            "assignee": "w/2" if stage == "A" else "w/3", "verifier": "verifier",
            "acceptance": ACCEPTANCE, "size": "S"}]
    return {"response": "response-" + stage, "followups": followups,
            "compaction": {"requested_by_model": True, "summary": SUMMARY} if stage == "B" else
                          {"requested_by_model": True, "summary": A_SUMMARY} if stage == "A" else None}


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--apuq-source", required=True)
    parser.add_argument("--apuq-head", default=APUQ_HEAD, help="Exact committed queue revision")
    parser.add_argument("--null-then-success", action="store_true")
    args = parser.parse_args()
    assert len(args.apuq_head) == 40 and all(c in "0123456789abcdef" for c in args.apuq_head)
    started = time.monotonic()
    tokens = {name: secrets.token_urlsafe(48) for name in ("owner", "verifier", "w/1", "w/2", "w/3", "outsider")}
    processes, logs = [], []
    with tempfile.TemporaryDirectory(prefix="g032-rolling-") as temporary:
        root = Path(temporary)
        root.chmod(0o700)
        try:
            queue_source = root / "apuq"
            command(["git", "clone", "--quiet", "--no-hardlinks", args.apuq_source, str(queue_source)])
            command(["git", "checkout", "--quiet", "--detach", args.apuq_head], cwd=queue_source)
            assert command(["git", "rev-parse", "HEAD"], cwd=queue_source) == args.apuq_head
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
                proc = subprocess.Popen(argv, cwd=cwd, env=env, stdout=stream, stderr=subprocess.STDOUT)  # launch: the apu commands this scenario builds for launch()
                processes.append(proc)
                return proc, stream

            def stop(proc):
                if proc.poll() is None:
                    proc.terminate()
                    try:
                        proc.wait(timeout=10)
                    except subprocess.TimeoutExpired:
                        proc.kill()
                        proc.wait(timeout=10)

            server_script = root / "capture_server.py"
            server_script.write_text("""import json, sys, uvicorn
from pathlib import Path
from apuq.http import create_app, load_tokens
app = create_app(sys.argv[1], load_tokens(sys.argv[2]))
trace = Path(sys.argv[1]).parent / 'trace'
async def capture(scope, receive, send):
    chunks, status = [], None
    async def observed(message):
        nonlocal status
        if message['type'] == 'http.response.start':
            status = message['status']
        if (scope.get('path', '').endswith('/input') and status == 200
                and message['type'] == 'http.response.body'):
            chunks.append(message.get('body', b''))
            if not message.get('more_body', False):
                value = json.loads(b''.join(chunks))
                stage = value['goal'].removeprefix('stage-')
                if stage not in ('A', 'B', 'C'):
                    raise RuntimeError('unexpected fixture input')
                (trace / (stage + '-wire-input.json')).write_text(json.dumps(value))
        await send(message)
    await app(scope, receive, observed)
uvicorn.run(capture, host='127.0.0.1', port=int(sys.argv[3]), log_level='warning')
""")
            def start_server(index):
                proc, _ = launch([sys.executable, str(server_script), str(root / "queue.db"),
                    str(root / "hashes.json"), str(port)],
                    queue_source, {**os.environ, "PYTHONPATH": str(queue_source)}, f"server-{index}")
                deadline = time.monotonic() + 120
                while True:
                    assert proc.poll() is None, "queue server exited before readiness"
                    try:
                        if api("GET", "/whoami")["identity"] == "owner":
                            return proc
                    except (OSError, urllib.error.URLError):
                        pass
                    assert time.monotonic() < deadline, "queue server readiness timed out"
                    time.sleep(.1)

            server = start_server(0)
            queue = api("POST", "/queues", body={"name": "rolling", "apu_type": "w", "protocol": "conversation"}, expected=201)
            assert queue["wip"] == 3
            api("POST", "/queues/rolling/grants", body={"principal": "verifier", "right": "verify"}, expected=201)
            history = [{"role": "user", "content": "KEEP original decision. " + "background " * 1400}]
            created = api("POST", "/queues/rolling/conversations", body={"id": "chain", "objective": OBJECTIVE,
                "instructions": INSTRUCTIONS, "context": CONTEXT, "messages": history,
                "required_markers": ["KEEP"], "context_budget_chars": 20000}, expected=201)
            path = "/queues/rolling/conversations/chain"
            assert created["revision"] == 0
            refusal = api("GET", path, "outsider", expected=403)
            assert refusal["missing_grant"] == {"right": "write or verify", "queue": "rolling", "principal": "outsider"}
            api("POST", "/queues/rolling/claim", "outsider", expected=403)
            assert api("GET", path) == created
            task = {"goal": "stage-A", "instructions": "instructions-A", "context_refs": ["required"],
                "conversation": "rolling:chain", "assignee": "w/1", "verifier": "verifier",
                "acceptance": ACCEPTANCE, "size": "S"}
            missing = api("POST", "/queues/rolling/goals", body={**task, "context_refs": ["missing"]}, expected=422)
            assert "required context reference not found" in missing["detail"]
            assert api("GET", "/queues/rolling/goals")["goals"] == []
            current = api("POST", "/queues/rolling/goals", body=task, expected=201)["ref"]
            repo = root / "fixture"
            command(["git", "init", "--quiet", str(repo)])
            (repo / "README.txt").write_text("Rolling harness fixture\n")
            command(["git", "add", "README.txt"], cwd=repo)
            command(["git", "-c", "user.name=G032 fixture", "-c", "user.email=fixture@example.invalid",
                "commit", "--quiet", "-m", "fixture"], cwd=repo)
            spec = root / "agent.yaml"
            spec.write_text(json.dumps({"name": "rolling", "model": {"provider": "anthropic", "id": "claude-test"},
                "harness": {"name": "claude-code"}, "repos": [{"url": repo.as_uri(), "path": "fixture"}]}))
            binaries = root / "bin"
            binaries.mkdir()
            trace = root / "trace"
            trace.mkdir()
            fake = binaries / "claude"
            settings = {"objective": OBJECTIVE, "instructions": INSTRUCTIONS, "context": CONTEXT,
                        "summary": SUMMARY, "a_summary": A_SUMMARY, "null_then_success": args.null_then_success, "trace": str(trace), "outputs": {stage: envelope(stage) for stage in "ABC"}}
            fake.write_text(f"#!{sys.executable}\n" + "import json, sys\nfrom pathlib import Path\n" +
                "settings = " + repr(settings) + "\n" + '''prompt = sys.stdin.read()
data, _ = json.JSONDecoder().raw_decode(prompt.split("CONVERSATION INPUT:\\n", 1)[1])
stage = data["goal"].removeprefix("stage-")
assert stage in "ABC" and len(stage) == 1
assert data["instructions"] == "instructions-" + stage
assert data["objective"] == settings["objective"]
assert data["conversation_instructions"] == settings["instructions"]
assert data["context"] == settings["context"]
if stage == "A":
    assert data["revision"] == 0 and data["summary"] is None
    assert "KEEP" in data["messages"][0]["content"]
elif stage == "B":
    assert data["revision"] == 1 and data["summary"] == settings["a_summary"]
    assert data["messages"] == []
else:
    assert data["revision"] == 2 and data["summary"] == settings["summary"]
    assert data["messages"] == []
    assert "response-B" in data["summary"] and "KEEP" in data["summary"]
Path(settings["trace"], stage + ".json").write_text(json.dumps(data))
calls = Path(settings["trace"], stage + "-calls.json")
count = json.loads(calls.read_text()) + 1 if calls.exists() else 1
calls.write_text(json.dumps(count))
answer_body = settings["outputs"][stage]
if stage == "A":
    assert "compaction recommended: true" in prompt
    if settings["null_then_success"] and count == 1:
        answer_body["compaction"] = None
    elif settings["null_then_success"]:
        assert count == 2 and "Previous response refused: compaction was null" in prompt
answer = json.dumps(answer_body)
Path(settings["trace"], stage + "-output.txt").write_text(answer)
print(json.dumps({"result": answer}))
''')
            fake.chmod(0o700)
            refs, receipts = [], []
            for index, stage in enumerate("ABC", 1):
                actor = f"w/{index}"
                proc, stream = launch([sys.executable, "-m", "apu", "work", str(spec),
                    "--queue", base + "/queues/rolling", "--token-file", str(root / f"w-{index}.token"),
                    "--max-tasks", "1", "--idle-timeout", "2", "--poll-interval", ".1",
                    "--heartbeat-interval", ".2", "--task-timeout", "20"], APU_ROOT,
                    {**os.environ, "PATH": str(binaries) + os.pathsep + os.environ.get("PATH", ""),
                     "PYTHONPATH": str(APU_ROOT), "APU_HOME": str(root / f"home-{index}"), "TMPDIR": str(root)},
                    "worker-" + stage)
                status = proc.wait(timeout=60)
                stream.flush()
                stream.seek(0)
                output = stream.read()
                for token in tokens.values():
                    output = output.replace(token, "[redacted]")
                diagnostic_ok = bool(status == 0)
                assert diagnostic_ok, 'diagnostic check failed: tests/integration/g032_rolling.py:222'
                assert (trace / (stage + ".json")).is_file(), "harness never validated the conversation input"
                received = json.loads((trace / (stage + ".json")).read_text())
                assert received["revision"] == index - 1
                goal = api("GET", "/goals/" + current)
                assert goal["state"] == "testing" and goal["worker"] == actor
                assert goal["continuation_depth"] == index - 1
                assert goal["origin"] == (refs[-1] if refs else None)
                commit_id = goal["evidence"]["commit_id"]
                receipt_path = f"/goals/{current}/commits/{commit_id}"
                receipt = api("GET", receipt_path, "verifier")
                body = {"commit_id": commit_id, "claim_generation": goal["claim_generation"],
                        "expected_revision": index - 1, **envelope(stage)}
                fingerprint = hashlib.sha256(json.dumps(body, sort_keys=True, separators=(",", ":"),
                    ensure_ascii=False).encode()).hexdigest()
                assert receipt["request_sha256"] == fingerprint and receipt["actor"] == actor
                assert receipt["goal"] == current and receipt["response"] == "response-" + stage
                assert receipt["revision"] == index and receipt["state"] == "testing"
                conversation = api("GET", path, "verifier")
                assert conversation["revision"] == index
                assert len(conversation["commits"]) == index
                assert conversation["revisions"][0]["messages"] == history
                revision = conversation["revisions"][index]
                assert revision["response"] == "response-" + stage and revision["actor"] == actor
                assert revision["goal"] == current and revision["source_revision"] == index - 1
                if stage in ("A", "B"):
                    expected_summary = A_SUMMARY if stage == "A" else SUMMARY
                    assert revision["compacted"] is True and revision["summary"] == expected_summary
                    assert revision["messages"] == []
                else:
                    assert revision["messages"][-1] == {"role": "assistant", "content": "response-" + stage}
                events = api("GET", f"/goals/{current}/log")["log"]
                assert sum(event["event"] == "claim" for event in events) == 1
                assert sum(event["event"] == "execution_committed" for event in events) == 1
                api("POST", f"/goals/{current}/transition", actor, {"action": "pass"}, expected=403)
                assert api("POST", f"/goals/{current}/transition", "verifier", {"action": "pass",
                    "note": "Read back immutable response, lineage, context and receipt."})["state"] == "done"
                refs.append(current)
                receipts.append(receipt)
                if stage != "C":
                    assert len(receipt["followups"]) == 1
                    current = receipt["followups"][0]["ref"]
                else:
                    assert receipt["followups"] == []
                stop(server)
                server = start_server(index)
                assert api("GET", path, "verifier") == conversation, "conversation changed across restart"
                assert api("GET", receipt_path, "verifier") == receipt, "receipt changed across restart"
            final = api("GET", path)
            goals = api("GET", "/queues/rolling/goals")["goals"]
            assert len(goals) == 3 and all(goal["state"] == "done" for goal in goals)
            assert [r["revision"] for r in final["revisions"]] == [0, 1, 2, 3]
            assert final["revisions"][1]["summary"] == A_SUMMARY
            call_counts = {stage: json.loads((trace / (stage + "-calls.json")).read_text()) for stage in "ABC"}
            assert call_counts == {"A": 2 if args.null_then_success else 1, "B": 1, "C": 1}
            assert final["revisions"][3]["summary"] == SUMMARY
            assert final["revisions"][3]["messages"] == [{"role": "assistant", "content": "response-C"}]
            def sizes(value, sort_keys=True):
                # Exact queue input_chars encoding: default separators, sorted keys, Unicode preserved.
                encoded = json.dumps(value, ensure_ascii=False, sort_keys=sort_keys)
                return {"chars": len(encoded), "utf8_bytes": len(encoded.encode("utf-8"))}

            before_input = json.loads((trace / "B-wire-input.json").read_text())
            after_input = json.loads((trace / "C-wire-input.json").read_text())
            b_revision = final["revisions"][2]
            before_history = {"summary": before_input["summary"], "messages":
                [*before_input["messages"], {"role": "assistant", "content": b_revision["response"]}]}
            after_history = {"summary": b_revision["summary"], "messages": b_revision["messages"]}
            before_history_sizes, after_history_sizes = sizes(before_history, sort_keys=False), sizes(after_history, sort_keys=False)
            assert all(after_history_sizes[key] < before_history_sizes[key] for key in ("chars", "utf8_bytes"))
            input_sizes = {}
            for label, value in (("before_B", before_input), ("after_C", after_input)):
                payload = {key: item for key, item in value.items()
                           if key not in ("input_chars", "context_budget_chars", "compaction_recommended")}
                measured = sizes(payload)
                assert measured["chars"] == value["input_chars"]
                assert measured["chars"] <= value["context_budget_chars"]
                input_sizes[label] = {**measured, "declared_input_chars": value["input_chars"],
                    "context_budget_chars": value["context_budget_chars"],
                    "compaction_recommended": value["compaction_recommended"]}
            assert all(input_sizes["after_C"][key] < input_sizes["before_B"][key]
                       for key in ("chars", "utf8_bytes"))
            output_text = (trace / "B-output.txt").read_text()
            assert json.loads(output_text) == envelope("B")
            compaction_metrics = {
                "serialization": "json.dumps(value, ensure_ascii=False), default separators; sort_keys=True for full input, insertion order for active history; chars=len(str), utf8_bytes=len(str.encode('utf-8'))",
                "active_history_definition": "{summary,messages}; before is B input history plus actual committed B response before compaction; after is immutable compacted revision 2",
                "active_history_before": before_history_sizes, "active_history_after": after_history_sizes,
                "full_input_definition": "Actual successful B and C HTTP input response payloads captured without modification at ASGI send boundary, excluding input_chars, context_budget_chars, compaction_recommended, exactly as queue input_chars; different task stages explicitly retained",
                "full_inputs": input_sizes,
                "model_output_definition": "Exact deterministic harness B answer JSON envelope text before outer CLI result wrapping",
                "model_output": {"chars": len(output_text), "utf8_bytes": len(output_text.encode("utf-8"))},
                "history_reduction_chars": before_history_sizes["chars"] - after_history_sizes["chars"],
                "history_reduction_utf8_bytes": before_history_sizes["utf8_bytes"] - after_history_sizes["utf8_bytes"],
                "token_counts": None, "real_model_usage": "unmeasured; deterministic fixture only",
                "interpretation": "Transport character/byte reduction, not tokenizer fit, model token savings, or semantic equivalence proof"}
            summary = {"compaction_metrics": compaction_metrics, "result": "pass", "apu_head": command(["git", "rev-parse", "HEAD"], cwd=APU_ROOT),
                "apu_tracked_changes": bool(command(["git", "status", "--porcelain", "--untracked-files=no"], cwd=APU_ROOT)),
                "apuq_head": args.apuq_head, "workers": ["w/1", "w/2", "w/3"], "tasks_done": 3,
                "responses_stored": 3, "followups": 2, "immutable_revisions": 4, "queue_restarts": 3,
                "model_calls": call_counts, "null_then_success": args.null_then_success, "model_requested_compactions": 2, "required_marker": "KEEP", "receipts_persisted": 3,
                "outsider_read_and_claim_refused": True, "missing_context_ref_refused": True,
                "harness": "deterministic fake Claude subprocess; no real-model certification",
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
                assert diagnostic_ok, 'diagnostic check failed: tests/integration/g032_rolling.py:331'
        print(json.dumps(summary, sort_keys=True))


if __name__ == "__main__":
    main()
