"""The `apu` command line."""

from __future__ import annotations

import argparse
import importlib.metadata
import math
import os
import signal
import sys
import time
import tomllib
from pathlib import Path

import yaml

from apu.cache import FetchError, cache_root, fetch
from apu.schema import validate

# A checkout's own pyproject.toml: where the version is read when the package is not installed.
PYPROJECT = Path(__file__).resolve().parent.parent / "pyproject.toml"


def _version() -> str:
    """The installed package's version; from a checkout that is not installed (run through PYTHONPATH), the
    version in its pyproject.toml. The number is written in pyproject.toml only, so the two cannot drift."""
    try:
        return importlib.metadata.version("apu")
    except importlib.metadata.PackageNotFoundError:
        pass
    try:
        project = tomllib.loads(PYPROJECT.read_text(encoding="utf-8")).get("project", {})
    except (OSError, UnicodeDecodeError, tomllib.TOMLDecodeError):
        project = {}
    if isinstance(project, dict) and project.get("name") == "apu" and isinstance(project.get("version"), str):
        return project["version"]
    return "unknown (not installed)"


class _PrintVersion(argparse.Action):
    """`--version`: looked up only when asked for, so every other command pays nothing for it."""

    def __call__(self, parser, namespace, values, option_string=None):
        print(_version())
        parser.exit(0)


def _load(path: str):
    """(data, exit code): exit code is 0 when the file parsed."""
    try:
        with open(path, encoding="utf-8") as fh:
            # Decode the whole file first so decoding offsets are file-relative,
            # not relative to a later chunk read by the YAML parser.
            data = yaml.safe_load(fh.read())
    except UnicodeDecodeError as exc:
        print(f"{path}: invalid UTF-8 at byte offset {exc.start}", file=sys.stderr)
        return None, 1
    except OSError as exc:
        print(f"{path}: cannot read: {exc.strerror}", file=sys.stderr)
        return None, 2
    except yaml.YAMLError as exc:
        # Only the position: the parser's message quotes the source line, which may hold a secret.
        mark = getattr(exc, "problem_mark", None)
        where = f" at line {mark.line + 1}, column {mark.column + 1}" if mark else ""
        print(f"{path}: invalid YAML{where}", file=sys.stderr)
        return None, 2
    return data, 0


def _file_form(target: str) -> bool:
    """P0 FILE/NAME rule: a slash or YAML suffix always denotes a file."""
    return "/" in target or target.endswith((".yaml", ".yml"))


def _missing_file(path: str) -> bool:
    if not Path(path).exists():
        print(f"{path}: file not found", file=sys.stderr)
        return True
    return False


def _cmd_validate(path: str) -> int:
    if _missing_file(path):
        return 3
    data, code = _load(path)
    if code:
        return code
    errors = validate(data)
    if errors:
        for err in errors:
            print(err, file=sys.stderr)
        return 1
    print(f"OK {data['name']}")
    return 0


def _resolve_run_target(target: str, me: str | None, *, file_rule: bool = False):
    """(data, base, exit code) for `apu run`: a yaml path, or the name of a registered agent.

    ``base`` is the directory a relative ``files[i].src`` or ``harness.manifest`` resolves against.

    A registered agent (by file whose name is registered, or by name) needs `--as` and the
    `run` right; its owner always may. An unregistered file runs as before (local, unowned)."""
    from apu.registry import RegistryError, Registry

    if file_rule and _file_form(target) and _missing_file(target):
        return None, None, 3
    reg = Registry()
    if Path(target).is_file():
        data, code = _load(target)
        if code:
            return None, None, code
        # A file target: relative files[i].src resolve against the yaml's own folder.
        base = Path(target).resolve().parent
        name = data.get("name") if isinstance(data, dict) else None
        registered = reg.find(name) if isinstance(name, str) else None
    else:
        registered = reg.find(target)
        if registered is None:
            print(f"{target}: not a file and not a registered agent", file=sys.stderr)
            return None, None, 2
        data = yaml.safe_load(registered.spec_yaml)
        # A registered agent run by name: the spec directory the registry stored at register
        # time if it still exists, else the current working directory.
        stored = Path(registered.base) if registered.base else None
        base = stored if stored is not None and stored.is_dir() else Path.cwd()
    if registered is not None:
        if me is None:
            print(f"refused: run on {registered.name} needs --as <principal>; it is a registered agent", file=sys.stderr)
            return None, None, 1
        try:
            reg.require(registered.name, me, "run")
        except RegistryError as exc:
            print(exc, file=sys.stderr)
            return None, None, 1
    return data, base, 0


def nearest_rank(values: list[float], q: float) -> float:
    """The q-th percentile by nearest rank: the smallest sample with at least q of the samples at or below it."""
    ordered = sorted(values)
    return ordered[max(1, math.ceil(q * len(ordered))) - 1]


def _cmd_run(path: str, prompt: str, harness: str | None, workdir: str | None, me: str | None = None,
             refresh: bool = False, repeat: int = 1) -> int:
    from apu.run import RunError, run

    if type(repeat) is not int or repeat < 1:
        print(f"--repeat: must be an integer >= 1, got {repeat}", file=sys.stderr)
        return 1
    if repeat > 1 and workdir:
        print("--workdir: cannot be combined with --repeat > 1 (each run starts from a fresh work dir)", file=sys.stderr)
        return 1
    start = time.monotonic()
    data, base, code = _resolve_run_target(path, me, file_rule=True)
    if code:
        return code
    errors = validate(data)
    if errors:
        for err in errors:
            print(err, file=sys.stderr)
        return 1
    # A terminal hangup (SIGHUP to apu's group) or a SIGTERM would end apu without unwinding: the harness child runs
    # in its own session and would keep running, and the work dir would stay. As SystemExit, run()'s finally runs.
    # Windows has no SIGHUP: name it only where it exists (the CLI harnesses are refused there by run()).
    for sig in filter(None, (getattr(signal, "SIGHUP", None), signal.SIGTERM)):
        signal.signal(sig, lambda number, _frame: sys.exit(128 + number))
    if repeat > 1:
        return _repeat_runs(data, prompt, harness, base, refresh, repeat)
    try:
        result = run(data, prompt, harness, Path(workdir) if workdir else None, start, refresh=refresh, base=base)
    except RunError as exc:
        print(exc, file=sys.stderr)
        return 1
    print(result.answer)
    for line in result.cache_lines:
        print(line)
    print(f"TIMING create->first-token {result.first_token:.2f}s")
    print(f"TIMING create->answer {result.seconds:.2f}s")
    return 0


def _repeat_runs(data, prompt: str, harness: str | None, base, refresh: bool, repeat: int) -> int:
    """`apu run --repeat N` (spec Done 4): N fresh runs, each timed from just before its own run; p50/p95 of
    start->answer and start->first-token by nearest rank. Every run is attempted; any failure replaces the
    percentiles with the failure count, so a failed run can never be read as a time."""
    from apu.run import RunError, run

    answers, firsts, failures = [], [], []
    for i in range(1, repeat + 1):
        try:
            result = run(data, prompt, harness, None, time.monotonic(), refresh=refresh and i == 1, base=base)
        except RunError as exc:
            failures.append(i)
            print(f"RUN {i}/{repeat} FAILED: {exc}")
            continue
        print(result.answer)
        if i == 1:
            for line in result.cache_lines:
                print(line)
        answers.append(result.seconds)
        firsts.append(result.first_token)
        print(f"RUN {i}/{repeat} ok create->first-token {result.first_token:.2f}s create->answer {result.seconds:.2f}s")
    if failures:
        print(f"TIMING FAILED {len(failures)}/{repeat} runs failed (runs {', '.join(map(str, failures))}); no percentiles")
        return 1
    for label, values in (("create->first-token", firsts), ("create->answer", answers)):
        print(f"TIMING {label} p50 {nearest_rank(values, .5):.2f}s p95 {nearest_rank(values, .95):.2f}s "
              f"(n={repeat}, nearest-rank)")
    return 0


def _send_place(org: str):
    """The Place `apu send` uses. v1: FakeCloud behind a seam for offline use/tests; a real place is
    not built yet. APU_SEND_PLACE=fake selects FakeCloud, holding the orgs in APU_SEND_FAKE_ORGS (default: `org`)."""
    if os.environ.get("APU_SEND_PLACE") == "fake":
        from apu.cloud.fakecloud import FakeCloud
        held = os.environ.get("APU_SEND_FAKE_ORGS")
        return FakeCloud(held_orgs=set(held.split(",")) if held is not None else {org})
    return None


def _cmd_send(path: str, org: str, prompt: str, me: str | None = None) -> int:
    from apu.cloud.place import AuthMissing, PlaceError
    from apu.run import RunError
    from apu.send import SendError, send

    data, base, code = _resolve_run_target(path, me)
    if code:
        return code
    errors = validate(data)              # refuses a secret VALUE in the descriptor before anything else
    if errors:
        for err in errors:
            print(err, file=sys.stderr)
        return 1
    place = _send_place(org)
    if place is None:
        print("send: no cloud place is built yet; set APU_SEND_PLACE=fake for the offline place", file=sys.stderr)
        return 1
    try:
        result = send(data, org, place, prompt, base=base)
    except AuthMissing as exc:
        print(f"{exc} (403)", file=sys.stderr)
        return 1
    except (SendError, PlaceError) as exc:
        print(exc, file=sys.stderr)
        return 1
    except RunError as exc:                 # a seat-side build refusal: named, no traceback
        print(exc, file=sys.stderr)
        return 2
    print(result.answer)
    print(f"TIMING create->first-token {result.first_token:.2f}s")
    print(f"TIMING create->answer {result.seconds:.2f}s")
    return 0


def _cmd_register(path: str, me: str) -> int:
    from apu.registry import RegistryError, Registry

    data, code = _load(path)
    if code:
        return code
    errors = validate(data)
    if errors:
        for err in errors:
            print(err, file=sys.stderr)
        return 1
    text = Path(path).read_text(encoding="utf-8")
    try:
        agent, created = Registry().register(me, data["name"], text, str(Path(path).resolve().parent))
    except RegistryError as exc:
        print(exc, file=sys.stderr)
        return 1
    print(f"{'registered' if created else 'updated'} {agent.name} owner {agent.owner}")
    return 0


def _cmd_list(me: str, name: str | None = None) -> int:
    from apu.registry import RIGHTS, MissingGrant, RefusalNotRecorded, RegistryError, RegistryStorageError, Registry

    reg = Registry()
    if name is not None:
        # A missing agent gets the same refusal as a hidden one, so existence is not revealed,
        # also when the store cannot record the refusal (CSO B1).
        try:
            agent = reg.require(name, me, "view")
        except RefusalNotRecorded:
            raise RefusalNotRecorded(MissingGrant("view", name, me)) from None
        except RegistryStorageError:
            raise
        except RegistryError:
            print(MissingGrant("view", name, me), file=sys.stderr)
            return 1
        rows = [(agent, reg.rights(name, me))]
    else:
        rows = reg.visible(me)
    for agent, rights in rows:
        have = ",".join(r for r in RIGHTS if r in rights)
        print(f"{agent.name}\towner={agent.owner}\trights={have}")
    if name is None:
        hidden = reg.count() - len(rows)
        if hidden:
            print(f"({hidden} agents hidden: no view grant)", file=sys.stderr)
    return 0


def _cmd_grant(action: str, agent: str, principal: str, right: str, me: str) -> int:
    from apu.registry import RegistryError, Registry

    reg = Registry()
    try:
        (reg.grant if action == "grant" else reg.revoke)(me, agent, principal, right)
    except RegistryError as exc:
        print(exc, file=sys.stderr)
        return 1
    print(f"{'granted' if action == 'grant' else 'revoked'} {right} on {agent} for {principal}")
    return 0


def _cmd_enqueue(agent: str, prompt: str, me: str) -> int:
    from apu.registry import RegistryError, Registry

    try:
        item = Registry().enqueue(me, agent, prompt)
    except RegistryError as exc:
        print(exc, file=sys.stderr)
        return 1
    print(f"queued {agent}#{item.id} by {me}")
    return 0


def _cmd_fetch(path: str, refresh: bool) -> int:
    start = time.monotonic()
    data, code = _load(path)
    if code:
        print(f"{path}: invalid; nothing fetched", file=sys.stderr)
        return code
    errors = validate(data)
    if errors:
        for err in errors:
            print(err, file=sys.stderr)
        print(f"{path}: invalid; nothing fetched", file=sys.stderr)
        return 1
    root = cache_root()
    try:
        report = fetch(data, root, base=Path(path).resolve().parent, refresh=refresh)
    except FetchError as exc:
        print(f"error: {exc}", file=sys.stderr)
        return 1
    for note in report.notes:
        print(note, file=sys.stderr)
    for line in report.lines:
        print(line)
    elapsed = time.monotonic() - start
    print(
        f"fetched {data['name']}: {report.repos_hit} hit, {report.repos_cloned} cloned, "
        f"{report.blobs_new} new blob(s), {report.blobs_known} cached blob(s) in {elapsed:.3f}s (cache {root})"
    )
    return 0


def main(argv: list[str] | None = None) -> int:
    from apu.registry import RegistryError

    try:
        return _main(argv)
    except RegistryError as exc:
        print(exc, file=sys.stderr)
        return 1


# The phase of each of APU's own top-level commands (PRD §4, §7); APUQ's mounted rows carry theirs in
# apuq.cli.tree.COMMANDS. `deprecated` is a today-name kept one minor release beside its new form (PRD §4).
PHASES = {"init": "P0", "run": "P0", "validate": "P0", "worker": "P0",
          "fetch": "deprecated", "examples": "deprecated", "register": "deprecated", "list": "deprecated",
          "grant": "deprecated", "revoke": "deprecated", "enqueue": "deprecated", "work": "deprecated",
          "send": "deprecated"}


def build_parser() -> argparse.ArgumentParser:
    """The whole `apu` tree: APU's own commands, then APUQ's queue half and the shortcuts, mounted."""
    from apuq.cli import _Parser

    # Descendants inherit the shared value-free errors and exact-option policy.
    parser = _Parser(prog="apu", description="APU: agent types declared in agent.yaml")
    parser.add_argument("--version", action=_PrintVersion, nargs=0, help="print the apu version and exit")
    sub = parser.add_subparsers(dest="command", required=True)
    from apu import workers
    workers.mount(sub)
    p_init = sub.add_parser("init", help="create agent.yaml, TASK.md and checks.yaml")
    p_init.add_argument("name", nargs="?", help="agent name (default: current directory name)")
    p_init.add_argument("--repo", help="repository URL (required without a TTY)")
    p_init.add_argument("--harness", help="harness name (default: claude-code)")
    p_validate = sub.add_parser("validate", help="validate an agent.yaml")
    p_validate.add_argument("file", nargs="?", default="./agent.yaml")
    p_run = sub.add_parser("run", help="start a local agent from an agent.yaml and answer one prompt")
    p_run.add_argument("file", nargs="?", default="./agent.yaml")
    p_run.add_argument("--prompt", required=True)
    p_run.add_argument("--harness", help="override harness.name (v1: claude-code, codex, cursor, ritma, echo); echo-only test switch APU_ECHO_RESULT=limit|error")
    p_run.add_argument("--workdir", help="work dir to prepare (default: a new temp dir)")
    p_run.add_argument("--refresh", action="store_true", help="git fetch the cached mirrors before the run")
    p_run.add_argument("--as", dest="me", help="the principal running it (required for a registered agent)")
    p_run.add_argument("--repeat", type=int, default=1, metavar="N",
                       help="run N times from fresh work dirs; print p50/p95 start->answer (nearest rank)")
    p_send = sub.add_parser("send", help="send the agent.yaml to a cloud place and answer the prompt there")
    p_send.add_argument("file")
    p_send.add_argument("--org", required=True)
    p_send.add_argument("--prompt", default="Which repositories are in your workspace? Name each one.")
    p_send.add_argument("--as", dest="me")
    p_work = sub.add_parser("work", help="pull and execute APUQ tasks (basic protocol preview)")
    p_work.add_argument("file")
    p_work.add_argument("--queue", required=True, help="full URL ending /queues/name")
    p_work.add_argument("--token-file", required=True)
    p_work.add_argument("--legacy-goals", action="store_true", help="explicit basic goal mode; no conversation support")
    p_work.add_argument("--harness")
    p_work.add_argument("--as", dest="me")
    p_work.add_argument("--max-tasks", type=int, default=0)
    def parse_idle(value):
        from apu.work import idle_timeout
        return idle_timeout(value)
    p_work.add_argument("--idle-timeout", type=parse_idle, default=30)
    p_work.add_argument("--poll-interval", type=float, default=.2)
    p_work.add_argument("--heartbeat-interval", type=float, default=30)
    p_work.add_argument("--task-timeout", type=float, default=300)
    p_reg = sub.add_parser("register", help="register an agent.yaml in the registry; you become its owner")
    p_reg.add_argument("file")
    p_reg.add_argument("--as", dest="me", required=True)
    p_list = sub.add_parser("list", help="agents you own or hold view on")
    p_list.add_argument("agent", nargs="?", help="show this one agent (needs view)")
    p_list.add_argument("--as", dest="me", required=True)
    for verb in ("grant", "revoke"):
        p = sub.add_parser(verb, help=f"{verb} a right (view, run, write) on an agent you own")
        p.add_argument("agent")
        p.add_argument("principal")
        p.add_argument("right")
        p.add_argument("--as", dest="me", required=True)
    p_enq = sub.add_parser("enqueue", help="queue a prompt for an agent (needs write)")
    p_enq.add_argument("agent")
    p_enq.add_argument("--prompt", required=True)
    p_enq.add_argument("--as", dest="me", required=True)
    p_fetch = sub.add_parser("fetch", help="put the declared repos and files in the local cache (APU_CACHE, else ~/.cache/apu)")
    p_fetch.add_argument("file")
    p_fetch.add_argument("--refresh", action="store_true", help="git fetch cached mirrors and update checkouts")
    sub.add_parser("examples", help="print the directory of the example Ritma manifests shipped with apu "
                                    "(editor.yaml, no-edit.yaml)")
    # The queue half of the tree (`apu server start|stop|status`, G101 T1) is APUQ's: the same command rows and
    # handlers `apuq` runs, mounted here (HLD §0, §1). APU adds its own nouns beside them.
    from apuq.cli import tree
    # tree.mount also adds the apu-only shortcuts `add watch result export` (PRD §3), the same command rows as
    # `goal add|watch|result|export`; APU adds no shortcut of its own (a second `add` is a conflicting subparser).
    tree.mount(sub, prog="apu")
    return parser


def _main(argv: list[str] | None = None) -> int:
    from apuq.cli import tree

    parser = build_parser()
    args = parser.parse_args(argv)
    if getattr(args, "_command", None) is not None:
        return tree.dispatch(args)
    if args.command == "examples":
        print(Path(__file__).resolve().parent / "examples" / "harness")
        return 0
    if args.command == "init":
        from apu.init import init
        return init(args.name, args.repo, args.harness)
    if args.command == "validate":
        return _cmd_validate(args.file)
    if args.command == "fetch":
        return _cmd_fetch(args.file, args.refresh)
    if args.command == "run":
        try:
            return _cmd_run(args.file, args.prompt, args.harness, args.workdir, args.me, args.refresh, args.repeat)
        except KeyboardInterrupt:
            # Ctrl-C: supervise's finally has already stopped and reaped the harness group (a second Ctrl-C inside
            # the grace cannot skip that kill). One line and 130, as `apu work` answers, not a traceback (run-ctrl-c).
            print("apu run: interrupted", file=sys.stderr)
            return 130
    if args.command == "send":
        return _cmd_send(args.file, args.org, args.prompt, args.me)
    if args.command == "work":
        from apu.work import WorkError, work
        data, base, code = _resolve_run_target(args.file, args.me)
        if code:
            return code
        errors = validate(data)
        if errors:
            print("\n".join(str(error) for error in errors), file=sys.stderr)
            return 1
        # SIGINT and SIGTERM (systemd, docker stop, kill) stop the worker the same way: KeyboardInterrupt, so the
        # running goal's child and harness group are stopped (execute's finally), the claimed goal is released and
        # the work dirs go. The first one starts that cleanup and further ones are ignored, so a second Ctrl-C or
        # SIGTERM cannot cut it short; it is bounded by stop_child's grace and the release request. SIGKILL still
        # ends the worker at once.
        def stop_worker(_number, _frame):
            signal.signal(signal.SIGINT, signal.SIG_IGN)
            signal.signal(signal.SIGTERM, signal.SIG_IGN)
            raise KeyboardInterrupt
        signal.signal(signal.SIGINT, stop_worker)
        signal.signal(signal.SIGTERM, stop_worker)
        try:
            return work(data, base, args)
        except WorkError as exc:
            print(exc, file=sys.stderr)
            local = getattr(exc, "local", None)
            if isinstance(local, str) and local:
                from apu.failure import local_message
                print(local_message(local), file=sys.stderr)   # the child's bounded excerpt, this terminal only
            return getattr(exc, "exit_code", 1)
        except KeyboardInterrupt:
            print("worker interrupted", file=sys.stderr)
            return 130
    if args.command == "register":
        return _cmd_register(args.file, args.me)
    if args.command == "list":
        return _cmd_list(args.me, args.agent)
    if args.command in ("grant", "revoke"):
        return _cmd_grant(args.command, args.agent, args.principal, args.right, args.me)
    if args.command == "enqueue":
        return _cmd_enqueue(args.agent, args.prompt, args.me)
    return 2  # pragma: no cover


if __name__ == "__main__":
    sys.exit(main())
