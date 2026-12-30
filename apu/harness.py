"""Harness adapters: one interface, one class per harness.

An adapter gets the prepared work dir and answers one prompt. v1 adapters:
``claude-code`` (the Claude Code CLI), ``ritma`` (the Claude Code CLI run with the
config ``ritma build`` compiles from a Ritma manifest) and ``echo`` (a test adapter
that answers with the repo directories it sees, and never calls a model).
"""

from __future__ import annotations

import json
import os
import re
import shlex
import shutil
import signal
import subprocess
import sys
import tempfile
import threading
import time
import unicodedata
import weakref
from contextlib import contextmanager
from pathlib import Path
from typing import Any, Callable


CHILD_GRACE = 2.0  # seconds an early-stopped harness child gets after SIGTERM, before SIGKILL
EXIT_REPORT_SECONDS = 1.0  # how long an ending leader's exit may stay unreported after macOS refused a signal to its group
GROUP_FILE_ENV = "APU_HARNESS_GROUP_FILE"  # obsolete input, stripped from child environments
WORK_GROUP = False  # set only by the trusted apu.work supervisor


_GROUP_LOCKS: weakref.WeakKeyDictionary = weakref.WeakKeyDictionary()
_GROUP_LOCKS_GUARD = threading.Lock()


def _group_lock(proc: subprocess.Popen) -> threading.RLock:
    """The one lock under which this child's leader is signalled or reaped, by any thread.

    A signal checks returncode and sends while holding it, and a reap happens only while holding it, so no thread
    can signal the group after another reaped its leader (secrev on apu #99: supervise()'s timer against its wait).
    """
    with _GROUP_LOCKS_GUARD:
        lock = _GROUP_LOCKS.get(proc)
        if lock is None:
            lock = _GROUP_LOCKS[proc] = threading.RLock()
        return lock


def _signal_group(proc: subprocess.Popen, sig: int) -> None:
    """Signal the harness child's whole process group: it runs in its own session, so this is it and all it started."""
    with _group_lock(proc):
        if proc.returncode is not None:
            return  # reaped: its pid, and so its group id, may now belong to another process
        try:
            if WORK_GROUP:
                proc.send_signal(sig)  # worker owns the containing anchor and group cleanup
            else:
                os.killpg(proc.pid, sig)  # signal-owner: the harness child's own held Popen, checked unreaped just above
        except ProcessLookupError:
            pass  # the group is already gone
        except PermissionError:
            # macOS answers EPERM for a group with no live member, only our exited, unreaped leader (cycle-7 Mac
            # report): that group is over. It answers so some milliseconds before waitid reports the leader's exit,
            # so wait for that report. Accepted only once the leader has exited; any other EPERM is raised.
            deadline = time.monotonic() + EXIT_REPORT_SECONDS
            while not _leader_exited(proc):
                if time.monotonic() >= deadline:
                    raise
                time.sleep(0.002)


def _leader_exited(proc: subprocess.Popen) -> bool:
    """Whether the leader has exited; the caller holds its group lock.

    With os.waitid, WNOWAIT only looks, so the pid and group id stay pinned until _reap. Without it, poll() reaps the
    leader, and the returncode that sets makes every later _signal_group return first: no signal after a reap.
    """
    if _can_retain():
        try:
            return os.waitid(os.P_PID, proc.pid, os.WEXITED | os.WNOHANG | os.WNOWAIT) is not None
        except ChildProcessError:
            proc.poll()  # reaped behind this Popen: CPython sets returncode on ECHILD
            return True
    return proc.poll() is not None


def _reap(proc: subprocess.Popen) -> int:
    """Wait for the leader and reap it, never while another thread is between its returncode check and a signal.

    With os.waitid the exit is awaited without reaping (WNOWAIT), outside the lock, so a signal can still take the
    lock meanwhile; the reap itself then happens under the lock. Without waitid, poll() runs under the lock.
    """
    lock = _group_lock(proc)
    if _can_retain():
        try:
            os.waitid(os.P_PID, proc.pid, os.WEXITED | os.WNOWAIT)
        except ChildProcessError:
            pass  # reaped elsewhere: wait() below records it (CPython sets returncode on ECHILD)
        with lock:
            return proc.wait()
    while True:
        with lock:
            if proc.poll() is not None:
                return proc.returncode
        time.sleep(0.02)


def _stop_group(proc: subprocess.Popen) -> None:
    """SIGTERM the group, give it CHILD_GRACE, then SIGKILL whatever is left and reap the child.

    The kill runs in a finally, so a second Ctrl-C (or stop_child's SIGTERM) during the wait cannot skip it.
    """
    _note_reaped_elsewhere(proc)  # a leader reaped behind this Popen gets no signal at all, not even the first
    try:
        _signal_group(proc, signal.SIGTERM)
        _wait_unreaped(proc, CHILD_GRACE)
    finally:
        # A second Ctrl-C during the TERM, the grace or the SIGKILL itself must not skip the kill or the reap.
        try:
            _signal_group(proc, signal.SIGKILL)  # nothing has reaped the leader, so its group id is still its own
        finally:
            with _group_lock(proc):
                proc.kill()  # the child itself even if it were not a group leader; kill() polls, which can reap
            _reap(proc)


def _note_reaped_elsewhere(proc: subprocess.Popen) -> None:
    """Set proc.returncode when something other than this Popen reaped the child, without reaping it here.

    proc.poll() would also reap a child that exited but is still unreaped, and then the group SIGKILL would be
    skipped while a member that ignored SIGTERM runs on. waitid with WNOWAIT only looks; its ChildProcessError
    means the pid is no longer our child, and then poll() records that (CPython sets returncode on ECHILD).
    Without os.waitid nothing can tell the two apart, so nothing is done there.
    """
    if proc.returncode is not None or not _can_retain():
        return
    try:
        os.waitid(os.P_PID, proc.pid, os.WEXITED | os.WNOHANG | os.WNOWAIT)
    except ChildProcessError:
        with _group_lock(proc):
            proc.poll()


def _can_retain() -> bool:
    """This Python can wait for a child's exit without reaping it (os.waitid with WNOWAIT)."""
    return all(hasattr(os, name) for name in ("waitid", "WNOWAIT", "P_PID"))


def _wait_unreaped(proc: subprocess.Popen, timeout: float) -> None:
    """Wait up to timeout for proc to exit, never reaping it, so its pid and group id cannot be reused yet.

    Without os.waitid (macOS before 3.13) nothing can see an exit without reaping it, so this sleeps the whole
    timeout: a group is signalled only while its leader is unreaped, never after (the reuse class of 11-15).
    """
    deadline = time.monotonic() + timeout
    retain = _can_retain()
    while time.monotonic() < deadline:
        if retain:
            try:
                if os.waitid(os.P_PID, proc.pid, os.WEXITED | os.WNOHANG | os.WNOWAIT) is not None:
                    return
            except ChildProcessError:
                with _group_lock(proc):
                    proc.poll()  # reaped behind this Popen: CPython sets returncode on ECHILD, so no signal follows
                return
        time.sleep(0.02)


class HarnessError(Exception):
    """The harness could not answer; the message is shown to the user."""


def posix() -> bool:
    """This platform has the POSIX sessions and process groups the CLI harnesses supervise their child with."""
    return os.name == "posix"


class Harness:
    name = ""
    posix_only = False  # True: the harness runs a child in its own session and signals its process group

    def secrets_needed(self, spec: dict[str, Any]) -> list[tuple[int, str]]:
        """(index, name) of the yaml `secrets` entries this harness needs resolved."""
        return []

    def prepare(self, spec: dict[str, Any], base: Path) -> None:
        """Checks and setup before the repos or the work dir; ``base`` is the yaml's directory."""

    def mcp_servers(self) -> dict[str, Any]:
        """MCP servers the harness adds to `.mcp.json` (the yaml's `mcp` entries win on a name)."""
        return {}

    def run(self, prompt: str, workdir: Path, spec: dict[str, Any], mcp_config: Path, on_first_output: Callable[[], None] | None = None) -> str:
        """Answer ``prompt``. Call ``on_first_output`` once, when the first output byte exists."""
        raise NotImplementedError


class EchoHarness(Harness):
    name = "echo"

    def run(self, prompt: str, workdir: Path, spec: dict[str, Any], mcp_config: Path, on_first_output: Callable[[], None] | None = None) -> str:
        # Test switch: only this adapter reads it; real harnesses ignore it.
        from apu.failure import HarnessLimit
        from datetime import datetime, timedelta, timezone
        result = os.environ.get("APU_ECHO_RESULT")
        if result == "limit":
            reset = (datetime.now(timezone.utc) + timedelta(hours=1)).isoformat().replace("+00:00", "Z")
            raise HarnessLimit("harness echo: usage limit reached", reset)
        if result == "error":
            raise HarnessError("harness echo: run failed")
        dirs = sorted(p.name for p in workdir.iterdir() if p.is_dir() and not p.name.startswith("."))
        if on_first_output:  # echo answers in one piece: first token == answer
            on_first_output()
        return "\n".join(dirs)


# Secrets whose presence in the yaml means "the model key comes from this secret".
CLAUDE_KEY_SECRETS = {"ANTHROPIC_API_KEY", "CLAUDE_CODE_OAUTH_TOKEN"}

# The claude child drops CLAUDECODE and every CLAUDE_CODE_* name (the parent session's markers) except these.
# CLAUDE_CODE_OAUTH_TOKEN is the subscription token from `claude setup-token`: a user with only a subscription
# must be able to run (maintainer rule 2026-11-22: the API key if one is available, otherwise the subscription).
# If ANTHROPIC_API_KEY is also set, both reach the child and claude itself prefers the API key, which is the rule.
# Never log or print child_env: it holds these credentials.
CLAUDE_CHILD_KEEP = frozenset({"CLAUDE_CODE_OAUTH_TOKEN"})

# Non-Claude children need neither Claude credentials nor Claude configuration.
# Preserve their own login variables (OPENAI_*, CODEX_HOME, CURSOR_*, Google ADC).
CLAUDE_ENV_EXACT_NAMES = frozenset({"CLAUDECODE", "AWS_BEARER_TOKEN_BEDROCK"})
CLAUDE_ENV_PREFIXES = ("ANTHROPIC_", "CLAUDE_")


class ChildEnv(dict):
    """Keep inherited values usable by subprocess without rendering them in locals."""

    def __repr__(self) -> str:
        return f"<child environment: {len(self)} variables>"

    __str__ = __repr__

    def copy(self) -> ChildEnv:
        return ChildEnv(self)

    def __or__(self, other):
        result = super().__or__(other)
        return NotImplemented if result is NotImplemented else ChildEnv(result)

    def __ror__(self, other):
        result = super().__ror__(other)
        return NotImplemented if result is NotImplemented else ChildEnv(result)

    # Explicit dict(env), {**env} and serialization still expose values; never
    # use those conversions for diagnostic output or a retained child env.


def _stripped(error: BaseException) -> BaseException:
    """Drop the frames and chain an exception collected in a returning frame."""
    error.__traceback__ = None
    error.__context__ = error.__cause__ = None
    return error


def _contained(fn, *args):
    """Call ``fn(*args)``: (result, None), or (None, error) with error's frames and chain dropped.

    Run refusal-prone work through this, so its frames (and their raw locals) have returned
    before anything is raised; the caller decides what of the error may be shown."""
    try:
        return fn(*args), None
    except BaseException as error:
        return None, _stripped(error)


def _reraise_interrupt(error: BaseException) -> None:
    """An interrupt (KeyboardInterrupt, SystemExit, ...) keeps its type and goes on, frameless."""
    if not isinstance(error, Exception):
        raise error


class ChildOutputError(ValueError):
    """A child's output could not be decoded; the raw output is discarded."""


def _start_problem(args, env: ChildEnv | None) -> BaseException | None:
    """Check a start in a returning frame: encoding errors retain their input in .object,
    and every loop local here holds an argument or an environment entry."""
    encoding, errors = sys.getfilesystemencoding(), sys.getfilesystemencodeerrors()
    for index, arg in enumerate(args):
        value = os.fspath(arg) if isinstance(arg, os.PathLike) else arg
        if not isinstance(value, (str, bytes)):
            return TypeError(f"child args[{index}]: expected str, bytes or PathLike")
        if (b"\0" if isinstance(value, bytes) else "\0") in value:
            return ValueError(f"child args[{index}]: NUL bytes are not allowed")
        if isinstance(value, str):
            try:
                str.encode(value, encoding, errors)   # never an untrusted subclass's encode
            except UnicodeError:
                return ValueError(f"child args[{index}]: cannot be encoded")
    if env is not None:
        for key, value in env.items():
            if not isinstance(key, (str, bytes)) or not isinstance(value, (str, bytes)):
                return TypeError("child environment: expected str or bytes keys and values")
            for item in (key, value):
                if isinstance(item, str):
                    try:
                        str.encode(item, encoding, errors)
                    except UnicodeError:
                        return ValueError("child environment: key or value cannot be encoded")
    return None


def _start_refusal(args, env: ChildEnv | None) -> BaseException | None:
    problem, error = _contained(_start_problem, args, env)
    del args, env   # an interrupt re-raised below keeps this frame: it must not hold them (#142 review 12-23)
    if error is None:
        return problem
    _reraise_interrupt(error)
    return ValueError(f"child start: preflight failed ({type(error).__name__})")


class ChildStart:
    """Guard git, supervised CLI and Ritma build starts without changing their env.

    Any BaseException can retain encoded env_list in subprocess frames.
    Drop those displayed frames, preserving OS error type and attributes.
    Encoding failures are field-only: their .object can hold a credential.
    Decoding failures belong to the child's output (ChildOutputError), never the environment.
    A class context manager avoids contextlib restoring the original traceback
    when the same exception is raised from a generator context manager.
    """

    def __init__(self, args, env=None):
        self.args = args
        self.env = ChildEnv(env) if env is not None else None

    def __enter__(self):
        refusal = _start_refusal(self.args, self.env)
        if refusal is not None:
            raise refusal
        return self

    def __exit__(self, error_type, error, traceback):
        if not isinstance(error, BaseException):
            return False
        if isinstance(error, UnicodeDecodeError):
            replacement = ChildOutputError("child output cannot be decoded")
        elif isinstance(error, UnicodeError):
            # Defensive fallback if a platform encoder still rejects the start.
            replacement = ValueError("child start: an argument or environment entry cannot be encoded")
        else:
            replacement = error
        del error, traceback
        try:
            raise replacement.with_traceback(None) from None
        except BaseException as raised:
            # A raise inside __exit__ links the original (value-bearing) exception as
            # __context__; clear it, then re-raise bare, which does not link it again.
            raised.__context__ = None
            del replacement
            raise


def foreign_cli_env() -> dict[str, str]:
    """Return the non-Claude child's environment without Claude auth/config or the group file."""
    return ChildEnv({key: value for key, value in os.environ.items()
            if key not in CLAUDE_ENV_EXACT_NAMES and key != GROUP_FILE_ENV
            and not key.startswith(CLAUDE_ENV_PREFIXES)})


def claude_model(spec: dict[str, Any]) -> str | None:
    model = spec.get("model") or {}
    mid = str(model.get("id", ""))
    if str(model.get("provider", "")).lower() == "anthropic" or mid.startswith("claude"):
        return mid
    return None


@contextmanager
def private_text_file(path: Path, text: str):
    """Create a new owner-only file; never follow or replace an existing path."""
    try:
        fd = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
    except FileExistsError:
        raise HarnessError(f"harness system_prompt: {path.name} already exists; refused") from None
    try:
        with os.fdopen(fd, "w", encoding="utf-8", newline="") as stream:
            stream.write(text)
        yield path
    finally:
        path.unlink(missing_ok=True)


class ClaudeCodeHarness(Harness):
    name = "claude-code"
    posix_only = True  # start_new_session and os.killpg; codex, cursor and ritma inherit it
    max_seconds: int | None = None  # kill claude after this long

    def secrets_needed(self, spec: dict[str, Any]) -> list[tuple[int, str]]:
        return [(i, s["name"]) for i, s in enumerate(spec.get("secrets") or []) if s.get("name") in CLAUDE_KEY_SECRETS]

    def command(self, prompt: str, spec: dict[str, Any], mcp_config: Path) -> list[str]:
        cmd = ["claude", "-p", "--output-format", "json", "--mcp-config", str(mcp_config)]
        model = claude_model(spec)
        if model:
            cmd += ["--model", model]
        else:
            m = spec.get("model") or {}
            print(f"model: {m.get('provider')}/{m.get('id')} is not a Claude model; claude-code uses its default", file=sys.stderr)
        return cmd

    @contextmanager
    def prepared_command(self, prompt: str, spec: dict[str, Any], mcp_config: Path):
        yield self.command(prompt, spec, mcp_config)

    def run(self, prompt: str, workdir: Path, spec: dict[str, Any], mcp_config: Path, on_first_output: Callable[[], None] | None = None) -> str:
        if shutil.which("claude") is None:
            raise HarnessError("harness claude-code: `claude` is not on PATH")
        child_env = ChildEnv({
            key: value for key, value in os.environ.items()
            if key != "CLAUDECODE" and key != GROUP_FILE_ENV
            and (not key.startswith("CLAUDE_CODE_") or key in CLAUDE_CHILD_KEEP)
        })
        with self.prepared_command(prompt, spec, mcp_config) as cmd:
            stdout, stderr, returncode = self.supervise(cmd, workdir, child_env,
                                                       on_first_output, stdin_text=prompt)
        try:
            out = json.loads(stdout)
        except json.JSONDecodeError:
            from apu.failure import local_message
            excerpt = local_message(HarnessError((stderr or stdout).strip()[:500]))
            raise HarnessError(f"harness claude-code: exit {returncode}, no JSON answer: {excerpt}") from None
        if not isinstance(out, dict):
            raise HarnessError("harness claude-code: invalid JSON answer")
        if returncode != 0 or out.get("is_error"):
            from apu.failure import HarnessLimit, iso_retry
            import re
            # Only explicit structured usage-limit signals classify a limit. The
            # captured Claude fixture pins any additional CLI-specific shape.
            subtype = out.get("subtype")
            if subtype in ("usage_limit", "rate_limit_error", "error_usage_limit"):
                reset = iso_retry(out.get("retry_after") or out.get("resets_at"))
                raise HarnessLimit("harness claude-code: usage limit reached, resets " + (reset or "unknown"), reset)
            safe_subtype = subtype if isinstance(subtype, str) and re.fullmatch(r"[a-z][a-z0-9_]{0,63}", subtype) else "error"
            raise HarnessError(f"harness claude-code: {safe_subtype}")
        return str(out.get("result", ""))

    def supervise(self, cmd: list[str], workdir: Path, child_env: dict[str, str],
                  on_first_output: Callable[[], None] | None, *,
                  stdin_text: str | None = None) -> tuple[str, str, int]:
        """Run a harness CLI in its own process group; returns (stdout, stderr, returncode).

        Shared by every CLI harness, so each gets the same stop/reap guarantees (G082, G084)."""
        child_env = ChildEnv(child_env)
        # stderr goes to a file so a chatty stderr cannot block us while we wait on stdout.
        with tempfile.TemporaryFile() as err_file, tempfile.TemporaryFile() as input_file:
            # An anonymous seekable stdin avoids pipe backpressure for large prompts.
            # It closes with the supervisor and never inherits the caller's open stdin.
            if stdin_text is not None:
                input_file.write(stdin_text.encode("utf-8"))
                input_file.seek(0)
            # Its own session, so stopping it reaches everything it starts (tools, MCP servers), not just the CLI.
            # Without a stdin payload use /dev/null, never apu's own: `codex exec` reads a piped stdin to EOF even with a positional
            # prompt, so an inherited open pipe (apu work under a supervisor, CI, a parent shell) hung the run.
            with ChildStart(cmd, child_env):
                proc = subprocess.Popen(cmd, cwd=workdir, stdin=input_file if stdin_text is not None else subprocess.DEVNULL,  # launch: the harness CLI (claude, codex, cursor or ritma) this harness built
                                        stdout=subprocess.PIPE, stderr=err_file, env=child_env, start_new_session=not WORK_GROUP)
            finished = False
            stopped = threading.Event()

            def stop() -> None:
                with _group_lock(proc):
                    if proc.returncode is not None:
                        return  # reaped before the timer ran: the run finished, nothing to stop (CSO NIT 6)
                    stopped.set()
                    if WORK_GROUP:
                        # Unwind the supervisor; the worker stops the anchored tree.
                        os.kill(os.getpid(), signal.SIGTERM)  # signal-owner: this process itself, the trusted supervisor unwinding
                    else:
                        _signal_group(proc, signal.SIGKILL)  # a grandchild may hold stdout open

            timer = threading.Timer(self.max_seconds, stop) if self.max_seconds else None
            if timer:
                timer.start()
            try:
                first = proc.stdout.read(1)
                if first and on_first_output:  # time to the first stdout byte
                    on_first_output()
                stdout = (first + proc.stdout.read()).decode("utf-8", "replace")
                returncode = _reap(proc)  # under the group lock, so the timer cannot signal after it
                finished = True
            finally:
                if timer:
                    timer.cancel()
                if not finished:
                    # The worker's held anchor owns final group cleanup in work mode.
                    _stop_group(proc)
            if stopped.is_set():
                from apu.failure import HarnessTimeout
                raise HarnessTimeout(f"harness {self.name}: stopped after max_seconds {self.max_seconds}")
            err_file.seek(0)
            stderr = err_file.read().decode("utf-8", "replace")
        return stdout, stderr, returncode


# Ritma's run config (F7) lists under `not_compiled` every manifest field claude-code does not enforce.
# These are SECURITY restrictions the manifest asked for that claude-code cannot honour, so running the turn
# as if they held is unsafe: refuse by name. Every other not_compiled field (memory, planner, guidance, ...)
# is a capability gap, not a safety one -> a one-line warning. The policy is this one set; security-review may
# move a field out of it (refuse -> warn) by its line (B-0690).
# The policy, in one table: for each sandbox field Ritma reports under `not_compiled`,
# the predicate that means "this value is NOT a restriction, so claude-code not enforcing it is safe". A value
# that fails its predicate IS a restriction the harness cannot apply -> refuse. Ritma ALWAYS lists
# sandbox.network/tier (required, never compiled) and sandbox.fs when declared, so we must decide on the VALUE,
# not the key presence: network "open", tier "full", and fs granting root ('/') restrict
# nothing. Measured against Ritma F7 a4a67ff's real build() output. security-review may loosen a field to warn
# by editing its predicate here.
def _fs_unrestricted(v: Any) -> bool:
    """fs grants everything only when read AND write are LISTS OF STRINGS whose sole member is the canonical
    root '/'. security-review RS-0015 B2: a string value ('/tmp') must NOT pass via the `'/' in <str>` substring
    trap; and '//', '/.' , '/tmp/..' and any non-canonical or non-root path stay refused."""
    if not isinstance(v, dict):
        return False
    for key in ("read", "write"):
        members = v.get(key)
        if not isinstance(members, list) or not all(isinstance(m, str) for m in members):
            return False
        if any(os.path.normpath(m) != m for m in members):   # a non-canonical path (//, /., /x/..) -> refuse
            return False
        if set(members) != {"/"}:                             # only exactly ['/'] is unrestricted
            return False
    return True


# The policy table: for each sandbox field Ritma may report NOT compiled,
# the predicate for "this value restricts NOTHING, so not enforcing it is safe". EXACT values only — case and
# whitespace variants fail. Anything else is a restriction claude-code cannot apply -> refuse.
RITMA_SANDBOX_UNRESTRICTED = {
    "sandbox.network": lambda v: v == "open",
    "sandbox.tier": lambda v: v == "full",
    "sandbox.approval": lambda v: v == "never",   # a non-fail-closed approval policy is unenforceable here
    "sandbox.fs": _fs_unrestricted,
}


def ritma_not_compiled_gate(config: dict[str, Any]) -> str:
    """Refuse (HarnessError) unless the ritma config PROVES claude-code can safely run it; otherwise return a
    one-line warning naming the non-sandbox not-compiled fields (capability gaps), or '' when there are none.

    Fail CLOSED (RS-0015 B1): `not_compiled` must be a mapping that reports the sandbox — it carries at least
    sandbox.network and sandbox.tier (Ritma F7 always lists them). A missing/None/list/string `not_compiled`,
    or one lacking either, is refused: we cannot confirm the sandbox is enforced, so we do not run as if it
    were. Then each sandbox.* value is checked (a restriction, or an unrecognised sandbox field, refuses); a
    no-op sandbox value (network=open, tier=full, approval=never, fs=root) neither refuses nor warns."""
    not_compiled = config.get("not_compiled")
    if not isinstance(not_compiled, dict) or "sandbox.network" not in not_compiled or "sandbox.tier" not in not_compiled:
        raise HarnessError("ritma config does not report its sandbox (not_compiled must be a mapping carrying "
                           "sandbox.network and sandbox.tier); refused — cannot confirm claude-code enforces it")
    return ritma_sandbox_fields(not_compiled, "claude-code")


def ritma_sandbox_fields(not_compiled: dict[str, Any], target: str) -> str:
    """The per-field half of the gate, shared by every Ritma target: each sandbox.* field the config reports
    NOT compiled must hold its no-restriction value (RITMA_SANDBOX_UNRESTRICTED) or it is refused; an
    unrecognised one is refused. Returns the advisory line for the non-sandbox fields, or ''."""
    for field in sorted(f for f in not_compiled if f.startswith("sandbox.")):
        is_unrestricted = RITMA_SANDBOX_UNRESTRICTED.get(field)
        if is_unrestricted is None:
            # an UNRECOGNISED sandbox.* field (sandbox.hosts, or a future one) is refused, not warned — fail
            # safe; security-review adds it to the table (with its unrestricted predicate) to allow it.
            raise HarnessError(f"ritma field {field} is an unrecognised sandbox "
                               f"restriction {target} cannot enforce; refused")
        if not is_unrestricted(not_compiled[field]):
            raise HarnessError(f"ritma field {field} cannot be enforced by {target}; "
                               f"refused (it asked for a sandbox restriction this harness does not apply)")
    others = [k for k in sorted(not_compiled) if not k.startswith("sandbox.")]
    if others:
        return f"ritma: not enforced by {target} (advisory): {', '.join(others)}"
    return ""


# The run-config keys that become `claude` flags beyond tools/limits (Ritma `bench`): absent or null means "no
# flag"; a value of the wrong type is refused by key name, never dropped. `permission_mode` takes only "plan"
# (the one mode Ritma compiles): any other mode could widen what the turn may do. An agent carries exactly
# description + prompt (+ tools): an unknown agent field is refused, not forwarded or dropped.
RITMA_PERMISSION_MODES = ("plan",)
RITMA_EFFORTS = ("low", "medium", "high", "max")  # Ritma's model.effort enum (ritma/schema.py)
RITMA_AGENT_FIELDS = {"description", "prompt", "tools"}


def ritma_run_flags(config: dict[str, Any]) -> list[str]:
    """The `claude` flags for the config's `effort`, `permission_mode` and `agents`; HarnessError naming the key
    when one holds a value of the wrong type."""
    flags: list[str] = []
    effort = config.get("effort")
    if effort is not None:
        if effort not in RITMA_EFFORTS:
            raise HarnessError(f"ritma config effort: must be one of {', '.join(RITMA_EFFORTS)} or null; refused")
        flags += ["--effort", effort]
    mode = config.get("permission_mode")
    if mode is not None:
        if mode not in RITMA_PERMISSION_MODES:
            raise HarnessError(f"ritma config permission_mode: must be one of "
                               f"{', '.join(RITMA_PERMISSION_MODES)} or null; refused")
        flags += ["--permission-mode", mode]
    agents = config.get("agents")
    if agents is not None:
        if not isinstance(agents, dict):
            raise HarnessError(f"ritma config agents: must be a mapping of name -> agent or null, "
                               f"not {type(agents).__name__}; refused")
        for name, agent in agents.items():
            if not isinstance(name, str) or not name:
                raise HarnessError("ritma config agents: an agent name must be a non-empty string; refused")
            where = f"ritma config agents.{name}"
            if not isinstance(agent, dict):
                raise HarnessError(f"{where}: must be a mapping, not {type(agent).__name__}; refused")
            extra = sorted(set(agent) - RITMA_AGENT_FIELDS)
            if extra:
                raise HarnessError(f"{where}: unknown field(s) {', '.join(extra)}; refused")
            for field in ("description", "prompt"):
                if not isinstance(agent.get(field), str) or not agent[field]:
                    raise HarnessError(f"{where}.{field}: must be a non-empty string; refused")
            tools = agent.get("tools")
            if "tools" in agent and (not isinstance(tools, list) or not all(isinstance(t, str) for t in tools)):
                raise HarnessError(f"{where}.tools: must be a list of strings; refused")
            # An agent never holds a tool the session does not (Ritma compiles an agent only then).
            outside = sorted(set(tools or []) - set(config.get("tools") or []))
            if outside:
                raise HarnessError(f"{where}.tools: a tool is not among the session's tools; refused")
        if agents:
            flags += ["--agents", json.dumps(agents, sort_keys=True)]
    return flags


def ritma_max_seconds(config: dict[str, Any]) -> int | None:
    """`limits.max_seconds` as a positive int (the harness's kill timer), or None when absent; else refused."""
    limits = config.get("limits", {})
    if limits is None:
        limits = {}
    if not isinstance(limits, dict):
        raise HarnessError(f"ritma config limits: must be a mapping, not {type(limits).__name__}; refused")
    value = limits.get("max_seconds")
    if value is not None and (type(value) is not int or value < 1):
        raise HarnessError("ritma config limits.max_seconds: must be a positive integer; refused")
    return value


def ritma_model_problem(config: dict[str, Any], target: str) -> str:
    """Field-only refusal for a model a child start would refuse later (NUL, unencodable), else ''."""
    model = config.get("model")
    if not isinstance(model, str) or not model or "\0" in model:
        return f"ritma {target} config model: expected str; wrong or missing value; refused"
    try:
        str.encode(model, sys.getfilesystemencoding(), sys.getfilesystemencodeerrors())
    except UnicodeError:
        return f"ritma {target} config model: cannot be encoded for the child command; refused"
    return ""


def _ritma_command() -> tuple[list[str] | None, str]:
    """The `ritma` argv from $APU_RITMA (split like a shell line), else `ritma`; never echoes the variable."""
    override = os.environ.get("APU_RITMA")
    if override is None:
        argv = ["ritma"]
    else:
        try:
            argv = shlex.split(override)
        except ValueError:
            return None, "harness ritma: APU_RITMA cannot be split like a shell line (ValueError); refused"
    if not argv or shutil.which(argv[0]) is None:
        named = "`ritma`" if override is None else "the APU_RITMA command"
        return None, f"harness ritma: {named} is not on PATH (install ritma, or set APU_RITMA)"
    return argv, ""


def _ritma_run(ritma: list[str], path: Path, target: str):
    """(completed `ritma build`, '') or (None, diagnostic naming only the failure type)."""
    env = foreign_cli_env()
    try:
        with ChildStart([*ritma, "build", str(path), "--base", target], env):
            proc = subprocess.run([*ritma, "build", str(path), "--base", target], capture_output=True, text=True, timeout=60, env=env)  # launch: the configured ritma binary building its archetype
    except subprocess.TimeoutExpired:
        return None, "harness.manifest: ritma build did not finish in 60s"
    except ChildOutputError:
        return None, "harness.manifest: ritma build printed output that is not text; refused"
    except OSError as error:
        return None, f"harness ritma: the ritma command could not start ({type(error).__name__}); check APU_RITMA; refused"
    except (ValueError, TypeError) as error:
        return None, f"harness ritma: {_ritma_start_cause(error, len(ritma))} cannot be used to start ritma ({type(error).__name__}); refused"
    return proc, ""


def _ritma_start_cause(error: BaseException, command_len: int) -> str:
    """Name what a start preflight refused, from its field-only message; never echoes a value.

    argv is [*ritma, "build", path, "--base", target]: an index below command_len is $APU_RITMA."""
    text = str(error)
    if text.startswith("child environment"):
        return "the environment apu passes on"
    field = re.match(r"child args\[(\d+)\]", text)
    if field is None:
        return "the ritma start"
    index = int(field.group(1))
    if index < command_len:
        return "the APU_RITMA command"
    return "the manifest path" if index == command_len + 1 else "the build arguments"


def _ritma_check(spec: dict[str, Any], config: dict[str, Any], target: str):
    """Validate a parsed build: ((config, delegate, max_seconds, warning), '') or (None, diagnostic)."""
    if not isinstance(config, dict) or config.get("ritma") != 1 or config.get("target") != target:
        return None, f"harness.manifest: ritma build printed a config this apu does not read (want ritma: 1, target: {target})"
    problem = ritma_model_problem(config, target)
    if problem:
        return None, problem
    try:
        if target != "claude-code":
            from apu.ritma_targets import check_yaml_mcp, target_harness   # codex/cursor (checked against Ritma 0990609)
            delegate = target_harness(target, config)   # refuses a malformed or unenforceable config here
            check_yaml_mcp(spec, delegate.mcp_servers(), target)   # the manifest owns the MCP tools (A4)
            return (config, delegate, ritma_max_seconds(config), ""), ""
        ritma_run_flags(config)   # a wrong-typed effort/permission_mode/agents stops here, before repos or claude
        warning = ritma_not_compiled_gate(config)   # refuse an unenforceable security field; warn on the rest (B-0690)
        return (config, None, ritma_max_seconds(config), warning), ""
    except HarnessError as error:
        return None, str(error)


# A ritma refusal carries text from the user's own manifest (Ritma's
# stderr, echoed config key names). It passes through, capped, with control and escape characters removed.
REFUSAL_MAX_LINES = 20
REFUSAL_MAX_CHARS = 300
_ESCAPES = re.compile(r"\x1b\[[0-?]*[ -/]*[@-~]|\x1b\][^\x07\x1b]*(?:\x07|\x1b\\)|\x1b.?")


def _shown_line(line: str) -> str:
    line = _ESCAPES.sub("", line).replace("\t", " ")   # a tab separates words: keep it as a space
    line = "".join(ch for ch in line if unicodedata.category(ch) not in ("Cc", "Cf"))
    if len(line) > REFUSAL_MAX_CHARS:
        line = line[:REFUSAL_MAX_CHARS - 3] + "..."
    return line


def shown_refusal(text: str) -> str:
    """``text`` as a refusal may show it: escapes and control characters stripped, each line at most
    REFUSAL_MAX_CHARS, at most REFUSAL_MAX_LINES lines and then a visible '... N more lines'."""
    lines = [_shown_line(line) for line in text.splitlines()]
    if len(lines) > REFUSAL_MAX_LINES:
        lines = lines[:REFUSAL_MAX_LINES] + [f"... {len(lines) - REFUSAL_MAX_LINES} more lines"]
    return "\n".join(lines)


def _ritma_build(spec: dict[str, Any], base: Path, target: str):
    """Build and validate in returning frames: the raw build, the parsed config and the
    $APU_RITMA argv never reach a raised exception's frames (CSO apu #142 B3/B5)."""
    manifest = (spec.get("harness") or {}).get("manifest")
    if not manifest:
        return None, "harness.manifest: required for harness ritma"
    path = Path(manifest) if Path(manifest).is_absolute() else base / manifest
    ritma, problem = _ritma_command()
    if problem:
        return None, problem
    proc, problem = _ritma_run(ritma, path, target)
    if problem:
        return None, problem
    if proc.returncode != 0:
        # Ritma's own refusal lines are the user's manifest diagnostic; its stdout is never shown.
        lines = proc.stderr.strip().splitlines() or [f"ritma build exit {proc.returncode}"]
        return None, "\n".join(f"harness.manifest: {line}" for line in lines)
    try:
        config = json.loads(proc.stdout)
    except ValueError:
        return None, "harness.manifest: ritma build printed no JSON run config"
    return _ritma_check(spec, config, target)


class RitmaHarness(ClaudeCodeHarness):
    """Claude Code run with the config `ritma build <manifest> --base claude-code` prints.

    The manifest is only ever read by `ritma build`, which refuses code in it; this adapter
    gets plain JSON back and turns it into `claude` flags. The `ritma` command is `$APU_RITMA`
    (split like a shell line), else `ritma` on PATH."""

    name = "ritma"

    def __init__(self) -> None:
        self.config: dict[str, Any] = {}
        self.delegate: Harness | None = None  # the codex/cursor runner for a non-claude-code target

    @staticmethod
    def target(spec: dict[str, Any]) -> str:
        return (spec.get("harness") or {}).get("target") or "claude-code"

    def secrets_needed(self, spec: dict[str, Any]) -> list[tuple[int, str]]:
        # codex and cursor authenticate themselves; only the claude-code target needs a Claude key.
        return super().secrets_needed(spec) if self.target(spec) == "claude-code" else []

    def prepare(self, spec: dict[str, Any], base: Path) -> None:
        # A failed re-prepare must not keep an earlier build; state is set only after validation.
        self.config, self.delegate, self.max_seconds = {}, None, None
        outcome, error = _contained(_ritma_build, spec, base, self.target(spec))
        del spec, base   # the refusal below keeps this frame: the spec holds the rejected manifest path
        if error is not None:
            _reraise_interrupt(error)
            outcome = (None, f"harness ritma: {type(error).__name__} while reading the run config; refused")
        del error
        built, problem = outcome
        if problem:
            raise HarnessError(shown_refusal(problem))
        self.config, self.delegate, self.max_seconds, warning = built
        if warning:
            print(warning, file=sys.stderr)

    def mcp_servers(self) -> dict[str, Any]:
        if self.delegate is not None:
            return self.delegate.mcp_servers()
        return dict(self.config.get("mcp_servers") or {})

    def run(self, prompt: str, workdir: Path, spec: dict[str, Any], mcp_config: Path,
            on_first_output: Callable[[], None] | None = None) -> str:
        if self.delegate is not None:
            self.delegate.max_seconds = self.max_seconds
            return self.delegate.run(prompt, workdir, spec, mcp_config, on_first_output)
        return super().run(prompt, workdir, spec, mcp_config, on_first_output)

    @contextmanager
    def prepared_command(self, prompt: str, spec: dict[str, Any], mcp_config: Path):
        with tempfile.TemporaryDirectory(prefix="apu-system-") as tmp:
            with private_text_file(Path(tmp) / "system-prompt.txt", self.config["system_prompt"]) as path:
                yield self.command(prompt, spec, mcp_config, system_prompt_file=path)

    def command(self, prompt: str, spec: dict[str, Any], mcp_config: Path, *,
                system_prompt_file: Path | None = None) -> list[str]:
        cfg = self.config
        cmd = ["claude", "-p", "--output-format", "json", "--mcp-config", str(mcp_config), "--strict-mcp-config"]
        # The manifest decides the tools and their approval, not the host's user settings;
        # project settings stay so the work dir's CLAUDE.md (`context`) still loads.
        cmd += ["--setting-sources", "project"]
        cmd += ["--model", claude_model(spec) or cfg["model"]]
        if system_prompt_file is None:
            raise HarnessError("harness ritma system_prompt: private file required; use run(); refused")
        cmd += ["--system-prompt-file", str(system_prompt_file)]
        cmd += ["--tools", ",".join(cfg["tools"])]
        if cfg.get("allowed_tools"):
            cmd += ["--allowedTools", ",".join(cfg["allowed_tools"])]
        if cfg.get("disallowed_tools"):
            cmd += ["--disallowedTools", ",".join(cfg["disallowed_tools"])]
        limits = cfg.get("limits") or {}
        if "max_turns" in limits:
            cmd += ["--max-turns", str(limits["max_turns"])]
        if "max_budget_usd" in limits:
            cmd += ["--max-budget-usd", str(limits["max_budget_usd"])]
        cmd += ritma_run_flags(cfg)
        return cmd


HARNESSES: dict[str, type[Harness]] = {h.name: h for h in (ClaudeCodeHarness, RitmaHarness, EchoHarness)}


# CLI harnesses in their own modules; each adds itself to HARNESSES when imported. Loaded on first use, not
# at import, so no module ever sees this one half-initialized (an import cycle).
PLUGIN_HARNESSES = ("apu.codex", "apu.cursor")


def get_harness(name: str) -> Harness:
    import importlib
    for module in PLUGIN_HARNESSES:
        importlib.import_module(module)
    if name not in HARNESSES:
        from apu.schema import unsupported_harness
        raise HarnessError(unsupported_harness(name))
    return HARNESSES[name]()
