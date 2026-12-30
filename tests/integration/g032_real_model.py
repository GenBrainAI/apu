#!/usr/bin/env python3
"""Prepared real-model rolling conversation acceptance runner (NOT yet run).

Requires a separately reviewed OS sandbox launcher and its pinned SHA256. The
launcher interface is LAUNCHER -- COMMAND ARGS; it must establish the reviewed
filesystem/process/network/login scopes before exec and fail closed. A supplied
path/hash is artifact pinning, not evidence of confinement or security approval.
Default mode has no direct or fallback unsandboxed execution. Explicit
--interim-tools-off-test is the A-0069/B-0135 test-only exception; it supplies no
OS confinement and changes no shipped production runtime.
B-0250's --structured-output-test adds only the frozen proposed --json-schema pair.
It additionally requires --cso-approval-file: a CSO-issued JSON object whose exact
fields are decision="CSO-APPROVE", scope="G032-fixture-json-schema", fixture_head
(the full committed APU head), and argv_addition (STRUCTURED_ARGV_ADDITION below).
No approval is shipped or inferred from a passing test; the trusted operator must
obtain and verify the CSO-issued record before supplying it. Local file matching
is an execution guard, not authentication of the issuer. No real calls are approved
by this candidate. Actual CLI return-field compatibility remains unverified: the
existing strict result parser is unchanged, with no structured_output fallback or
fence stripping. G037's Darwin policy is
not a Linux enforcer; Linux runtime readiness remains a prerequisite.

The login directory is referenced, never read/copied by this runner. No model
stderr is captured in evidence. Tools/MCP/settings restrictions supplement the
OS boundary, and do not replace it. Three sequential assigned cores demonstrate
handoff, not overlapping model execution. Semantic marker checks are bounded
fixtures, not general semantic equivalence or independent verification.
"""
from __future__ import annotations

import argparse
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

from g032_joint import APU_ROOT, APUQ_HEAD, command, protected

ACCEPTANCE = [{"check": "response and continuation survive restart"},
              {"check": "ungranted caller and missing context are refused", "known_negative": True}]
OBJECTIVE = "Carry KEEP decision through A B C"
INSTRUCTIONS = """OUTPUT TRANSPORT RULE: Return raw JSON only, never Markdown or code fences.
Your first output character must be { and your last must be }. Do not emit backticks,
a language label, explanatory prose, or a fenced block. The only top-level keys are
response, followups, compaction. This is machine input parsed directly as JSON.
Preserve KEEP and pending instructions. Decision: choose BLUE because RED violates
NO_RED. Your response must mention KEEP, BLUE, and NO_RED. Execute stage-A, then
stage-B, then stage-C through queue followups, one followup for A and B, none for C.
Followup queue rolling, verifier verifier, context_refs [required], size S;
assignee w/2 for stage-B, w/3 for stage-C. Followup goal must be exactly stage-B or
stage-C, instructions exactly instructions-B or instructions-C. Acceptance is a
list with {check: response survives restart} and {check: missing context refused,
known_negative: true}. At stage-A preserve history without compaction. At stage-B
assess the long repetitive history and request compaction when that history is too large; if you request it,
write your own concise summary retaining KEEP, BLUE, NO_RED and exact pending
stage-C instructions-C. At stage-C use accumulated context and summary, state the
chosen option and reason; do not compact or create followups."""
CONTEXT = {"required": "KEEP: choose BLUE; RED violates NO_RED"}


# These helpers execute in the trusted adapter, never in the model process.
def scan_stdout(text, synthetic_tokens=()):
    patterns = (r"sk-ant-[A-Za-z0-9_-]+", r"sk-[A-Za-z0-9_-]{20,}",
                r"(?:ghp_|github_pat_)[A-Za-z0-9_]+", r"AKIA[A-Z0-9]{16}",
                r"-----BEGIN [A-Z ]*PRIVATE KEY-----", r"(?i)authorization\s*[:=]",
                r"(?i)bearer\s+[A-Za-z0-9_.~+/-]{12,}",
                r"(?i)(?:api[_-]?key|access[_-]?token|refresh[_-]?token|oauth[_-]?token)\s*[\"']?\s*[:=]")
    def check(value):
        if any(token and token in value for token in synthetic_tokens) or any(re.search(p, value) for p in patterns):
            raise RuntimeError('stdout credential scanner refused content; raw output excluded')
    check(text)
    try:
        value = json.loads(text)
    except ValueError:
        return
    def visit(value):
        if isinstance(value, str):
            check(value)
            # A JSON result often itself contains a JSON envelope.
            try:
                nested = json.loads(value)
            except ValueError:
                return
            if not isinstance(nested, str):
                visit(nested)
        elif isinstance(value, dict):
            for key, item in value.items():
                check(key)
                visit(item)
        elif isinstance(value, list):
            for item in value:
                visit(item)
    visit(value)


def require_committed(expected_head=None):
    head = command(['git', 'rev-parse', 'HEAD'], cwd=APU_ROOT)
    if expected_head is not None and head != expected_head:
        raise RuntimeError('fixture revision changed; model not started')
    if command(['git', 'status', '--porcelain', '--untracked-files=no'], cwd=APU_ROOT):
        raise RuntimeError('tracked checkout changes; commit fixtures before model execution')
    command(['git', 'ls-files', '--error-unmatch', 'tests/integration/g032_real_model.py'], cwd=APU_ROOT)
    return head


def consume_call(root, stage, limit=3):
    # Persistent within this run; consume before launch, never refund on failure.
    root = Path(root)
    stage_fd = os.open(root / ('stage-' + stage), os.O_CREAT | os.O_EXCL | os.O_WRONLY, 0o600)
    os.close(stage_fd)
    for index in range(1, limit + 1):
        try:
            fd = os.open(root / ('call-' + str(index)), os.O_CREAT | os.O_EXCL | os.O_WRONLY, 0o600)
        except FileExistsError:
            continue
        with os.fdopen(fd, 'w') as stream:
            stream.write(stage)
            stream.flush()
            os.fsync(stream.fileno())
        return index
    raise RuntimeError('three-call model budget exhausted; no retry or fallback')


FAILURE_CATEGORIES = frozenset({"fixture_guard", "version_timeout", "version_failed", "scanner_refusal",
    "call_cap", "launch_failed", "model_timeout", "model_interrupted", "cli_nonzero", "cli_is_error",
    "invalid_json", "invalid_envelope", "fixture_assertion", "worker_failed", "runner_exception"})
SAFE_SUBTYPES = frozenset({"success", "error_during_execution", "error_max_turns",
                         "error_max_budget_usd", "error_max_structured_output_retries"})


# Named fixture checks (diagnostics for the next real run). A failed check records ONLY its fixed label
# from this closed set, never a value, an assertion message, worker output or model text.
CHECK_NAMES = frozenset({
    "setup.apuq_head", "api.status", "setup.server_alive", "setup.server_ready", "setup.queue_wip",
    "setup.conversation_revision0", "setup.outsider_refused", "setup.conversation_readback",
    "setup.missing_context_refused", "setup.no_goals_before_enqueue",
    "stage.worker_exit", "stage.input_trace_present", "stage.input_revision", "stage.response_markers",
    "stage.no_compaction", "B.compaction_requested", "B.summary_markers", "C.summary_carried", "C.messages_empty",
    "goal.testing_by_worker", "goal.continuation_depth", "goal.origin",
    "receipt.fingerprint_actor", "receipt.goal_response", "receipt.revision_state",
    "conversation.revision", "conversation.commit_count", "conversation.history",
    "revision.response_actor", "revision.goal_source", "B.revision_compacted", "B.revision_messages_empty",
    "revision.assistant_message", "log.one_claim", "log.one_commit", "verifier.pass_done",
    "followup.one", "followup.none", "restart.conversation_unchanged", "restart.receipt_unchanged",
    "final.three_done", "final.revisions", "final.markers", "final.summary", "final.messages",
    "runtime.consistent", "runtime.three_calls", "runtime.call_numbers",
    "metrics.history_reduced", "metrics.input_within_budget", "metrics.input_reduced"})
# Exception types a non-assertion failure may name (type name only, never its message).
SAFE_EXCEPTION_TYPES = frozenset({"KeyError", "IndexError", "TypeError", "ValueError", "FileNotFoundError",
    "JSONDecodeError", "TimeoutExpired", "ConnectionError", "OSError", "RuntimeError", "KeyboardInterrupt"})


class CheckFailed(AssertionError):
    """A named fixture check failed. Its text is the label only."""
    def __init__(self, name, returncode=None):
        super().__init__(name)
        self.check = name
        self.returncode = returncode if type(returncode) is int else None


def check(name, condition, returncode=None):
    if name not in CHECK_NAMES:
        raise ValueError("unknown fixture check")
    if not condition:
        raise CheckFailed(name, returncode)


def failure_metadata(category, stage=None, returncode=None, subtype=None, check=None, exception_type=None):
    if category not in FAILURE_CATEGORIES:
        raise ValueError("unknown failure category")
    return {"category": category, "stage": stage if stage in ("A", "B", "C") else None,
            "returncode": returncode if type(returncode) is int else None,
            "subtype": subtype if isinstance(subtype, str) and subtype in SAFE_SUBTYPES else None,
            "check": check if isinstance(check, str) and check in CHECK_NAMES else None,
            "exception_type": exception_type if isinstance(exception_type, str) and exception_type in SAFE_EXCEPTION_TYPES else None}


def envelope_diagnostic(wire):
    """Return the production-validated envelope and finite, content-free diagnostics."""
    from apu.work import WorkError, rolling_envelope
    present = isinstance(wire, dict) and "result" in wire
    result = wire.get("result") if present else None
    kind = ("missing" if not present else "null" if result is None else
            "boolean" if isinstance(result, bool) else "string" if isinstance(result, str) else
            "object" if isinstance(result, dict) else "array" if isinstance(result, list) else
            "number" if isinstance(result, (int, float)) else "other")
    diagnostic = {"classification": "missing_result", "result_type": kind,
        "fence_present": isinstance(result, str) and result.strip().startswith("```"),
        "json_error_line": None, "json_error_column": None,
        "required_fields": {key: False for key in ("response", "followups", "compaction")},
        "unknown_field_count": 0}
    if not present:
        return None, diagnostic
    if not isinstance(result, str):
        diagnostic["classification"] = "nonstring_result"
        return None, diagnostic
    try:
        parsed = json.loads(result)
    except json.JSONDecodeError as error:
        diagnostic.update(classification="invalid_inner_json", json_error_line=error.lineno,
                          json_error_column=error.colno)
        return None, diagnostic
    if not isinstance(parsed, dict):
        diagnostic["classification"] = "wrong_type"
        return None, diagnostic
    required = set(diagnostic["required_fields"])
    diagnostic["required_fields"] = {key: key in parsed for key in required}
    diagnostic["unknown_field_count"] = len(set(parsed) - required)
    if set(parsed) != required:
        diagnostic["classification"] = "wrong_fields"
        return None, diagnostic
    try:
        answer = rolling_envelope(result)
    except WorkError:
        diagnostic["classification"] = "strict_validation"
        return None, diagnostic
    diagnostic["classification"] = "valid"
    return answer, diagnostic


def compaction_metrics(before, after, revision, output_text):
    """Measure actual queue input and active history; never infer tokenizer counts."""
    def sizes(value, sorted_keys=False):
        text = json.dumps(value, ensure_ascii=False, sort_keys=sorted_keys)
        return {"chars": len(text), "utf8_bytes": len(text.encode("utf-8"))}
    original = {"summary": before["summary"], "messages": [*before["messages"],
        {"role": "assistant", "content": revision["response"]}]}
    compacted = {"summary": revision["summary"], "messages": revision["messages"]}
    old, new = sizes(original), sizes(compacted)
    check("metrics.history_reduced", all(new[key] < old[key] for key in old))
    inputs = {}
    for label, value in (("before_B", before), ("after_C", after)):
        payload = {key: item for key, item in value.items()
            if key not in ("input_chars", "context_budget_chars", "compaction_recommended")}
        measured = sizes(payload, True)
        check("metrics.input_within_budget", measured["chars"] == value["input_chars"] <= value["context_budget_chars"])
        inputs[label] = {**measured, "declared_input_chars": value["input_chars"],
            "context_budget_chars": value["context_budget_chars"],
            "compaction_recommended": value["compaction_recommended"]}
    check("metrics.input_reduced", all(inputs["after_C"][key] < inputs["before_B"][key] for key in old))
    return {"active_history_before": old, "active_history_after": new, "full_inputs": inputs,
        "model_output": {"chars": len(output_text), "utf8_bytes": len(output_text.encode("utf-8"))},
        "serialization": "json.dumps ensure_ascii=False default separators; full input sorted keys; history insertion order",
        "active_history_definition": "summary+messages; before B history plus actual B response; after immutable compacted revision2",
        "full_input_definition": "actual HTTP B/C input bodies minus input_chars,context_budget_chars,compaction_recommended; distinct task stages retained",
        "model_output_definition": "exact scanned model B result string before outer CLI wrapping",
        "token_counts": None, "interpretation": "character/byte transport reduction; no tokenizer-fit or semantic-equivalence claim"}


# Frozen B-0250 candidate; fixture only. No approval record ships with it.
STRUCTURED_ARGV_ADDITION = ['--json-schema', '{"type":"object","additionalProperties":false,"required":["response","followups","compaction"],"properties":{"response":{"type":"string","minLength":1},"followups":{"type":"array","maxItems":16,"items":{"type":"object","additionalProperties":false,"required":["queue","goal","acceptance"],"properties":{"queue":{"type":"string"},"goal":{"type":"string"},"acceptance":{"type":"array","items":{"type":"object","properties":{"check":{"type":"string"},"known_negative":{"type":"boolean"}},"required":["check"],"additionalProperties":false}},"instructions":{"type":"string"},"assignee":{"type":"string"},"verifier":{"type":"string"},"size":{"type":"string"},"constraints":{"type":"string"},"context_refs":{"type":"array","items":{"type":"string"}},"priority":{"type":"integer"}}}},"compaction":{"anyOf":[{"type":"null"},{"type":"object","additionalProperties":false,"required":["requested_by_model","summary"],"properties":{"requested_by_model":{"const":true},"summary":{"type":"string","minLength":1}}}]}}}']


def require_structured_approval(path, head):
    """Match a CSO-issued record; this check does not itself confer approval."""
    expected = {"decision": "CSO-APPROVE", "scope": "G032-fixture-json-schema",
                "fixture_head": head, "argv_addition": STRUCTURED_ARGV_ADDITION}
    try:
        record = json.loads(Path(path).read_text()) if path else None
    except (OSError, ValueError):
        record = None
    if record != expected:
        raise RuntimeError('structured-output CSO approval absent or mismatched; model not started')


def fixture_argv(settings, prefix):
    argv = [*prefix, '/app/bin/claude', '-p', '--output-format', 'json', '--model', settings['model'],
        '--tools', '', '--strict-mcp-config', '--mcp-config', '{"mcpServers":{}}',
        '--setting-sources', '', '--settings', '{}', '--no-session-persistence', '--max-turns', '2']
    if settings.get('structured_output_test', False):
        if not settings['interim']:
            raise RuntimeError('structured-output candidate requires explicit interim fixture mode')
        require_structured_approval(settings.get('cso_approval_file'), settings['head'])
        argv += STRUCTURED_ARGV_ADDITION
    return argv


ADAPTER = r'''import runpy, time, signal
sys.path.insert(0, str(Path(settings['runner']).parent))
helpers = runpy.run_path(settings['runner'])
stage = None
started = time.monotonic()
synthetic = json.loads(Path(settings['synthetic_scan']).read_text())
scan = helpers['scan_stdout']
def fail(category, returncode=None, subtype=None, diagnostic=None):
    metadata = helpers['failure_metadata'](category, stage, returncode, subtype)
    metadata['seconds'] = round(time.monotonic() - started, 3)
    if diagnostic is not None:
        metadata['envelope_diagnostic'] = diagnostic
    Path(settings['trace'], (stage or 'unknown') + '-failure.json').write_text(json.dumps(metadata))
    raise SystemExit('real model fixture failed; sanitized metadata recorded; no retry')
def checked_scan(text):
    try:
        scan(text, synthetic)
    except RuntimeError:
        fail('scanner_refusal')
try:
    helpers['require_committed'](settings['head'])
    prompt = sys.stdin.read()
    data = json.loads(prompt.split("CONVERSATION INPUT:\n", 1)[1])
    stage = data['goal'].removeprefix('stage-')
    if stage not in ('A', 'B', 'C') or data['instructions'] != 'instructions-' + stage:
        fail('fixture_guard')
except (ValueError, KeyError, IndexError, RuntimeError):
    fail('fixture_guard')
if settings['interim']:
    prefix = []
    home = settings['seat_home']
else:
    if hashlib.sha256(Path(settings['launcher']).read_bytes()).hexdigest() != settings['digest']:
        fail('fixture_guard')
    prefix = [settings['launcher'], '--']
    home = str(Path.cwd() / '.model-home')
    Path(home).mkdir(mode=0o700, exist_ok=True)
environment = {'PATH': '/usr/bin:/bin', 'HOME': home, 'LANG': 'C.UTF-8'}
if settings['use_login_directory']:
    environment['CLAUDE_CONFIG_DIR'] = '/agent-data/claude-config'
try:
    argv = helpers['fixture_argv'](settings, prefix)
except RuntimeError:
    fail('fixture_guard')
try:
    version = subprocess.run([*prefix, '/app/bin/claude', '--version'], text=True,
        stdout=subprocess.PIPE, stderr=subprocess.DEVNULL, env=environment, timeout=20)
except subprocess.TimeoutExpired:
    fail('version_timeout')
except OSError:
    fail('version_failed')
checked_scan(version.stdout)
if version.returncode or not version.stdout.strip() or len(version.stdout) > 200:
    fail('version_failed', version.returncode)
# Persist safe actual version before any model call, including failed calls.
Path(settings['trace'], stage + '-version.json').write_text(json.dumps({
    'cli_path': '/app/bin/claude', 'cli_version': version.stdout.strip(),
    'environment_names': sorted(environment)}))
checked_scan(prompt)
Path(settings['trace'], stage + '.json').write_text(json.dumps(data))
try:
    helpers['require_committed'](settings['head'])
    if settings.get('structured_output_test', False):
        helpers['require_structured_approval'](settings.get('cso_approval_file'), settings['head'])
except RuntimeError:
    fail('fixture_guard')
try:
    call_number = helpers['consume_call'](settings['calls'], stage, settings['call_cap'])
except (RuntimeError, OSError):
    fail('call_cap')
started = time.monotonic()
Path(settings['trace'], stage + '-launch.json').write_text(json.dumps({
    'argv': argv, 'environment_names': sorted(environment), 'call_number': call_number, 'timeout_seconds': 150}))
try:
    proc = subprocess.Popen(argv, text=True, stdin=subprocess.PIPE, stdout=subprocess.PIPE,
        stderr=subprocess.DEVNULL, env=environment, start_new_session=True)
except OSError:
    fail('launch_failed')
def stop_model(*unused):
    try:
        os.killpg(proc.pid, signal.SIGKILL)
    except ProcessLookupError:
        pass
    proc.wait()
    if unused:
        fail('model_interrupted', proc.returncode)
signal.signal(signal.SIGTERM, stop_model)
signal.signal(signal.SIGINT, stop_model)
try:
    output, _ = proc.communicate(prompt, timeout=150)
except subprocess.TimeoutExpired:
    stop_model()
    fail('model_timeout', proc.returncode)
finally:
    if proc.poll() is None:
        stop_model()
checked_scan(output)
wire = None
try:
    wire = json.loads(output)
except ValueError:
    if proc.returncode:
        fail('cli_nonzero', proc.returncode)
    fail('invalid_json', proc.returncode)
subtype = wire.get('subtype') if isinstance(wire, dict) else None
if proc.returncode:
    fail('cli_nonzero', proc.returncode, subtype)
if not isinstance(wire, dict):
    fail('invalid_json', proc.returncode)
if wire.get('is_error'):
    fail('cli_is_error', proc.returncode, subtype)
answer, diagnostic = helpers['envelope_diagnostic'](wire)
if answer is None:
    fail('invalid_envelope', proc.returncode, subtype, diagnostic)
checked_scan(wire['result'])
Path(settings['trace'], stage + '-output.txt').write_text(wire['result'])
runtime = {'cli_path': '/app/bin/claude', 'cli_version': version.stdout.strip(),
    'argv': argv, 'environment_names': sorted(environment),
    'call_number': call_number, 'seconds': round(time.monotonic() - started, 3),
    'timeout_seconds': 150, 'usage': wire.get('usage'), 'model_usage': wire.get('modelUsage'),
    'total_cost_usd_reported': wire.get('total_cost_usd')}
serialized_runtime = json.dumps(runtime)
checked_scan(serialized_runtime)
Path(settings['trace'], stage + '-runtime.json').write_text(serialized_runtime)
Path(settings['trace'], stage + '-answer.json').write_text(json.dumps(answer))
print(json.dumps({'result': wire['result']}))
'''


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--apuq-source", required=True)
    parser.add_argument("--apuq-head", default=APUQ_HEAD, help="Exact committed queue revision")
    parser.add_argument("--sandbox-launcher",
                        help="Reviewed runtime sandbox executable; never /bin/sh or a passthrough")
    parser.add_argument("--sandbox-sha256", help="Pinned reviewed launcher digest")
    parser.add_argument("--model", required=True, help="Authorized installed subscription model")
    parser.add_argument("--model-call-cap", type=int, choices=(1, 2, 3), default=3, help="Reduce the three-call ceiling for diagnosis; never retry automatically")
    parser.add_argument("--interim-tools-off-test", action="store_true",
                        help="A-0069/B-0135 test-only exception; no OS isolation, never a production fallback")
    parser.add_argument("--use-login-directory", action="store_true",
                        help="Reference approved /agent-data/claude-config via CLAUDE_CONFIG_DIR; never read/copy credentials")
    parser.add_argument("--seat-home", help="Absolute caller-owned seat HOME for interim mode; values excluded from evidence")
    parser.add_argument("--structured-output-test", action="store_true",
                        help="Unapproved fixture-only --json-schema candidate; requires exact-head CSO record")
    parser.add_argument("--cso-approval-file", help="CSO-issued JSON record for this exact fixture head and argv addition")
    args = parser.parse_args()
    if args.structured_output_test and not args.interim_tools_off_test:
        parser.error("structured-output candidate requires --interim-tools-off-test")
    if args.cso_approval_file and not args.structured_output_test:
        parser.error("--cso-approval-file requires --structured-output-test")
    launcher = None
    if args.interim_tools_off_test:
        if args.sandbox_launcher or args.sandbox_sha256:
            parser.error("choose sandbox mode or explicit interim test mode, never fallback")
    else:
        if not args.sandbox_launcher or not args.sandbox_sha256:
            parser.error("sandbox launcher and digest required unless explicit interim test mode")
        launcher = Path(args.sandbox_launcher).resolve(strict=True)
        if not launcher.is_file() or not os.access(launcher, os.X_OK):
            parser.error("sandbox launcher unavailable")
        if len(args.sandbox_sha256) != 64 or hashlib.sha256(launcher.read_bytes()).hexdigest() != args.sandbox_sha256:
            parser.error("sandbox pin mismatch; model not started")
    seat_home = None
    if args.interim_tools_off_test:
        seat_home = Path(args.seat_home) if args.seat_home else Path.home()
        if not seat_home.is_absolute() or not seat_home.is_dir():
            parser.error("interim seat HOME must be an existing absolute caller-owned directory")
        seat_home = str(seat_home.resolve())
    elif args.seat_home:
        parser.error("--seat-home applies only to explicit interim test mode")
    fixture_head = require_committed()
    if args.structured_output_test:
        try:
            require_structured_approval(args.cso_approval_file, fixture_head)
        except RuntimeError as error:
            parser.error(str(error))
    if not Path("/app/bin/claude").is_file():
        parser.error("authorized Claude executable unavailable")
    if args.use_login_directory and not Path("/agent-data/claude-config").is_dir():
        parser.error("approved login directory unavailable")
    assert len(args.apuq_head) == 40 and all(c in "0123456789abcdef" for c in args.apuq_head)
    started = time.monotonic()
    tokens = {name: secrets.token_urlsafe(48) for name in ("owner", "verifier", "w/1", "w/2", "w/3", "outsider")}
    processes, logs = [], []
    failed_stage = None
    with tempfile.TemporaryDirectory(prefix="g032-real-") as temporary:
        root = Path(temporary)
        root.chmod(0o700)
        try:
            calls = root / "calls"
            calls.mkdir(mode=0o700)
            protected(root / "synthetic-scan.json", json.dumps(list(tokens.values())))
            queue_source = root / "apuq"
            command(["git", "clone", "--quiet", "--no-hardlinks", args.apuq_source, str(queue_source)])
            command(["git", "checkout", "--quiet", "--detach", args.apuq_head], cwd=queue_source)
            check("setup.apuq_head", command(["git", "rev-parse", "HEAD"], cwd=queue_source) == args.apuq_head)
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
                check("api.status", status == expected)
                return payload

            def launch(argv, cwd, env, name):
                stream = (root / (name + ".log")).open("w+")
                logs.append(stream)
                proc = subprocess.Popen(argv, cwd=cwd, env=env, stdout=stream, stderr=subprocess.DEVNULL)  # launch: the apu commands this scenario builds for launch()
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
                    check("setup.server_alive", proc.poll() is None)
                    try:
                        if api("GET", "/whoami")["identity"] == "owner":
                            return proc
                    except (OSError, urllib.error.URLError):
                        pass
                    check("setup.server_ready", time.monotonic() < deadline)
                    time.sleep(.1)

            server = start_server(0)
            queue = api("POST", "/queues", body={"name": "rolling", "apu_type": "w", "protocol": "conversation"}, expected=201)
            check("setup.queue_wip", queue["wip"] == 3)
            api("POST", "/queues/rolling/grants", body={"principal": "verifier", "right": "verify"}, expected=201)
            history = [{"role": "user", "content": "KEEP choose BLUE because RED violates NO_RED. " + "background " * 1400}]
            created = api("POST", "/queues/rolling/conversations", body={"id": "chain", "objective": OBJECTIVE,
                "instructions": INSTRUCTIONS, "context": CONTEXT, "messages": history,
                "required_markers": ["KEEP"], "context_budget_chars": 20000}, expected=201)
            path = "/queues/rolling/conversations/chain"
            check("setup.conversation_revision0", created["revision"] == 0)
            refusal = api("GET", path, "outsider", expected=403)
            check("setup.outsider_refused", refusal["missing_grant"] == {"right": "write or verify", "queue": "rolling", "principal": "outsider"})
            api("POST", "/queues/rolling/claim", "outsider", expected=403)
            check("setup.conversation_readback", api("GET", path) == created)
            task = {"goal": "stage-A", "instructions": "instructions-A", "context_refs": ["required"],
                "conversation": "rolling:chain", "assignee": "w/1", "verifier": "verifier",
                "acceptance": ACCEPTANCE, "size": "S"}
            missing = api("POST", "/queues/rolling/goals", body={**task, "context_refs": ["missing"]}, expected=422)
            check("setup.missing_context_refused", "required context reference not found" in missing["detail"])
            check("setup.no_goals_before_enqueue", api("GET", "/queues/rolling/goals")["goals"] == [])
            current = api("POST", "/queues/rolling/goals", body=task, expected=201)["ref"]
            repo = root / "fixture"
            command(["git", "init", "--quiet", str(repo)])
            (repo / "README.txt").write_text("Rolling harness fixture\n")
            command(["git", "add", "README.txt"], cwd=repo)
            command(["git", "-c", "user.name=G032 fixture", "-c", "user.email=fixture@example.invalid",
                "commit", "--quiet", "-m", "fixture"], cwd=repo)
            spec = root / "agent.yaml"
            spec.write_text(json.dumps({"name": "rolling", "model": {"provider": "anthropic", "id": args.model},
                "harness": {"name": "claude-code"}, "repos": [{"url": repo.as_uri(), "path": "fixture"}]}))
            binaries = root / "bin"
            binaries.mkdir()
            trace = root / "trace"
            trace.mkdir()
            adapter = binaries / "claude"
            settings = {"trace": str(trace), "launcher": str(launcher),
                        "structured_output_test": args.structured_output_test,
                        "cso_approval_file": str(Path(args.cso_approval_file).resolve()) if args.cso_approval_file else None,
                        "digest": args.sandbox_sha256, "model": args.model,
                        "interim": args.interim_tools_off_test, "seat_home": seat_home, "use_login_directory": args.use_login_directory,
                        "runner": str(Path(__file__).resolve()), "head": fixture_head,
                        "calls": str(calls), "call_cap": args.model_call_cap, "synthetic_scan": str(root / "synthetic-scan.json")}
            adapter.write_text(f"#!{sys.executable}\n" + "import hashlib, json, os, subprocess, sys\nfrom pathlib import Path\n" +
                "settings = " + repr(settings) + "\n" + ADAPTER)
            adapter.chmod(0o700)
            refs, receipts = [], []
            for index, stage in enumerate("ABC", 1):
                failed_stage = stage
                actor = f"w/{index}"
                proc, stream = launch([sys.executable, "-m", "apu", "work", str(spec),
                    "--queue", base + "/queues/rolling", "--token-file", str(root / f"w-{index}.token"),
                    "--max-tasks", "1", "--idle-timeout", "2", "--poll-interval", ".1",
                    "--heartbeat-interval", "10", "--task-timeout", "180"], APU_ROOT,
                    {**os.environ, "PATH": str(binaries) + os.pathsep + os.environ.get("PATH", ""),
                     "PYTHONPATH": str(APU_ROOT), "APU_HOME": str(root / f"home-{index}"), "TMPDIR": str(root)},
                    "worker-" + stage)
                status = proc.wait(timeout=210)
                stream.flush()
                stream.seek(0)
                output = stream.read()
                scan_stdout(output, tokens.values())
                check("stage.worker_exit", status == 0, returncode=status)
                check("stage.input_trace_present", (trace / (stage + ".json")).is_file())
                received = json.loads((trace / (stage + ".json")).read_text())
                check("stage.input_revision", received["revision"] == index - 1)
                model_result = json.loads((trace / (stage + "-answer.json")).read_text())
                check("stage.response_markers", all(marker in model_result["response"] for marker in ("KEEP", "BLUE", "NO_RED")))
                if stage == "B":
                    compact = model_result["compaction"]
                    check("B.compaction_requested", compact and compact["requested_by_model"] is True)
                    summary_text = compact["summary"]
                    check("B.summary_markers", all(marker in summary_text for marker in ("KEEP", "BLUE", "NO_RED", "stage-C", "instructions-C")))
                else:
                    check("stage.no_compaction", model_result["compaction"] is None)
                if stage == "C":
                    check("C.summary_carried", received["summary"] == summary_text)
                    check("C.messages_empty", received["messages"] == [])
                goal = api("GET", "/goals/" + current)
                check("goal.testing_by_worker", goal["state"] == "testing" and goal["worker"] == actor)
                check("goal.continuation_depth", goal["continuation_depth"] == index - 1)
                check("goal.origin", goal["origin"] == (refs[-1] if refs else None))
                commit_id = goal["evidence"]["commit_id"]
                receipt_path = f"/goals/{current}/commits/{commit_id}"
                receipt = api("GET", receipt_path, "verifier")
                body = {"commit_id": commit_id, "claim_generation": goal["claim_generation"],
                        "expected_revision": index - 1, **model_result}
                fingerprint = hashlib.sha256(json.dumps(body, sort_keys=True, separators=(",", ":"),
                    ensure_ascii=False).encode()).hexdigest()
                check("receipt.fingerprint_actor", receipt["request_sha256"] == fingerprint and receipt["actor"] == actor)
                check("receipt.goal_response", receipt["goal"] == current and receipt["response"] == model_result["response"])
                check("receipt.revision_state", receipt["revision"] == index and receipt["state"] == "testing")
                conversation = api("GET", path, "verifier")
                check("conversation.revision", conversation["revision"] == index)
                check("conversation.commit_count", len(conversation["commits"]) == index)
                check("conversation.history", conversation["revisions"][0]["messages"] == history)
                revision = conversation["revisions"][index]
                check("revision.response_actor", revision["response"] == model_result["response"] and revision["actor"] == actor)
                check("revision.goal_source", revision["goal"] == current and revision["source_revision"] == index - 1)
                if stage == "B":
                    check("B.revision_compacted", revision["compacted"] is True and revision["summary"] == summary_text)
                    check("B.revision_messages_empty", revision["messages"] == [])
                else:
                    check("revision.assistant_message", revision["messages"][-1] == {"role": "assistant", "content": model_result["response"]})
                events = api("GET", f"/goals/{current}/log")["log"]
                check("log.one_claim", sum(event["event"] == "claim" for event in events) == 1)
                check("log.one_commit", sum(event["event"] == "execution_committed" for event in events) == 1)
                api("POST", f"/goals/{current}/transition", actor, {"action": "pass"}, expected=403)
                check("verifier.pass_done", api("POST", f"/goals/{current}/transition", "verifier", {"action": "pass", "note": "Read back immutable response, lineage, context and receipt."})["state"] == "done")
                refs.append(current)
                receipts.append(receipt)
                if stage != "C":
                    check("followup.one", len(receipt["followups"]) == 1)
                    current = receipt["followups"][0]["ref"]
                else:
                    check("followup.none", receipt["followups"] == [])
                stop(server)
                server = start_server(index)
                check("restart.conversation_unchanged", api("GET", path, "verifier") == conversation)
                check("restart.receipt_unchanged", api("GET", receipt_path, "verifier") == receipt)
            final = api("GET", path)
            goals = api("GET", "/queues/rolling/goals")["goals"]
            check("final.three_done", len(goals) == 3 and all(goal["state"] == "done" for goal in goals))
            check("final.revisions", [r["revision"] for r in final["revisions"]] == [0, 1, 2, 3])
            check("final.markers", all(marker in final["revisions"][1]["messages"][-1]["content"] for marker in ("KEEP", "BLUE", "NO_RED")))
            check("final.summary", final["revisions"][3]["summary"] == summary_text)
            check("final.messages", final["revisions"][3]["messages"] == [{"role": "assistant", "content": model_result["response"]}])
            runtime = [json.loads((trace / (stage + "-runtime.json")).read_text()) for stage in "ABC"]
            check("runtime.consistent", all(item['cli_version'] == runtime[0]['cli_version'] and item['argv'] == runtime[0]['argv'] and item['environment_names'] == runtime[0]['environment_names'] for item in runtime))
            check("runtime.three_calls", len(list(calls.glob('call-*'))) == 3)
            check("runtime.call_numbers", [item['call_number'] for item in runtime] == [1, 2, 3])
            measured_compaction = compaction_metrics(
                json.loads((trace / "B-wire-input.json").read_text()),
                json.loads((trace / "C-wire-input.json").read_text()), final["revisions"][2],
                (trace / "B-output.txt").read_text())
            summary = {"compaction_metrics": measured_compaction, "runtime_calls": runtime, "model_calls": 3, "call_cap": args.model_call_cap, "fixture_head": fixture_head, "result": "pass", "apu_head": command(["git", "rev-parse", "HEAD"], cwd=APU_ROOT),
                "apu_tracked_changes": bool(command(["git", "status", "--porcelain", "--untracked-files=no"], cwd=APU_ROOT)),
                "apuq_head": args.apuq_head, "workers": ["w/1", "w/2", "w/3"], "tasks_done": 3,
                "responses_stored": 3, "followups": 2, "immutable_revisions": 4, "queue_restarts": 3,
                "model_requested_compactions": 1, "required_marker": "KEEP", "receipts_persisted": 3,
                "outsider_read_and_claim_refused": True, "missing_context_ref_refused": True,
                "harness": "real Claude subscription; explicit interim tools-off test" if args.interim_tools_off_test else "real Claude subscription via pinned external sandbox launcher",
                "interim_tools_off_test": args.interim_tools_off_test, "production_runtime_changed": False,
                "sandbox_launcher_sha256": args.sandbox_sha256,
                "semantic_fixture": "BLUE chosen because RED violates NO_RED; KEEP and pending instructions preserved",
                "model": args.model, "independent_verification": False,
                "seconds": round(time.monotonic() - started, 3)}
        except BaseException as error:
            # Stop active work before snapshotting, while traces/call slots still exist.
            for proc in processes:
                stop(proc)
            failure = {"result": "fail", "failed_stage": failed_stage,
                "model_calls_consumed": len(list((root / "calls").glob("call-*"))),
                "call_cap": args.model_call_cap, "fixture_head": fixture_head, "apuq_head": args.apuq_head,
                "interim_tools_off_test": args.interim_tools_off_test,
                "failure": failure_metadata("fixture_assertion" if isinstance(error, AssertionError) else "runner_exception", failed_stage,
                    returncode=getattr(error, "returncode", None) if isinstance(error, CheckFailed) else None,
                    check=error.check if isinstance(error, CheckFailed) else None,
                    exception_type=None if isinstance(error, AssertionError) else type(error).__name__),
                "adapter_failures": [], "version_probes": [], "launches": []}
            for suffix, key in (("failure", "adapter_failures"), ("version", "version_probes"), ("launch", "launches")):
                for artifact in sorted((root / "trace").glob("*-" + suffix + ".json")):
                    raw = artifact.read_text()
                    scan_stdout(raw, tokens.values())
                    failure[key].append(json.loads(raw))
            serialized = json.dumps(failure, sort_keys=True)
            scan_stdout(serialized, tokens.values())
            fd, artifact = tempfile.mkstemp(prefix="g032-real-model-failure-", suffix=".json")
            with os.fdopen(fd, "w") as persisted:
                persisted.write(serialized + "\n")
                persisted.flush()
                os.fsync(persisted.fileno())
            failure["failure_artifact"] = artifact
            print(json.dumps(failure, sort_keys=True), flush=True)
            raise SystemExit(1) from None
        finally:
            for proc in processes:
                stop(proc)
            for stream in logs:
                stream.flush()
                stream.seek(0)
                output = stream.read()
                stream.close()
                scan_stdout(output, tokens.values())
        serialized = json.dumps(summary, sort_keys=True)
        scan_stdout(serialized, tokens.values())
        print(serialized)


if __name__ == "__main__":
    main()
