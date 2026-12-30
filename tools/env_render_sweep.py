#!/usr/bin/env python3
"""The whole-suite check that no failing test prints the environment (apuq #110 CSO NIT 1, NIT 2).

The class "a test's failure report renders the env" has been found three times by a hand-kept list
of sites that missed cases (6 listed, then 15 missed), so this check has no list. It runs the suite
itself under `-vv -l --tb=long -rA`, with an env that holds a canary whose key sorts first and one
whose key sorts last (a reprlib or `-l` render truncates one end), and tools/env_render_sweep_plugin.py
loaded:

1. census: nothing is forced. Every start is logged by test node; each start that passes an env gets
   its index n within its node (1, 2, ...).
2. exec pass k, for k = 1 .. the largest n: the k-th env-passing start of every node runs a program
   that does not exist, so fork/exec fails with stdlib's `env_list` built; starts 1 .. k-1 run for
   real. It runs the whole files that hold a node with n >= k, in census order.
3. exit pass: every child-pytest start runs a real child that prints its whole env and exits 3.

The check fails, naming the nodes, on any of:
- shown: a canary in a node's junit case (failure, error, system-out or system-err), in any pass;
- anywhere: a canary in the console or the junit report of a pass in which no node shows one;
- unreached: a node that started an env-passing start (or a child pytest) in the census but whose
  forced start was never reached in its pass, or whose forced start in exec pass k is not the start
  the census saw at index k (each start's identity is the file:line of the suite's own frames on its
  stack: a session fixture or a cache can shift starts between nodes; apuq #111 CSO B1), so that pass
  measured nothing for it;
- unquiet: a start inside a quiet_start() block while a frame of the suite's own code holds a local
  that renders like a dict and holds an env key (a pytest outcome raised there keeps that frame, and
  -l renders it; apuq #109 r2 CSO N1). A QuietEnv, or any mapping with its own repr, is quiet;
- unforceable: os.execve or os.posix_spawn[p] given an env outside subprocess, which the parent cannot
  force (unless UNFORCEABLE_OK gives a reason);
- unattributed: an env-passing start outside any test node, which no pass can pick a file for;
- unidentified: an env-passing or child-pytest start with no frame of the suite's own code on its
  stack (a start in a worker thread: ThreadPoolExecutor, threading.Thread), whose identity cannot
  tell it from another such start, so a shifted one would read as reached (apuq #111 r2 CSO NIT 1);
- not-executed: a `path::function` in which the static scans (env_passing_starts and
  child_pytest_sites in tools/env_start_scan.py) find a start but which no logged start had
  on its stack (a skipif, importorskip, module-level or per-test skip; apuq #111 CSO N1, r2 NIT 4),
  unless NOT_EXECUTED_OK gives it a reason. A sweep of some paths judges only the functions in them
  (r2 NIT 5);
- deselected: a node that a pass collected but did not run, or that any hook reported deselected,
  other than the exact LIST_GUARD (a conftest's pytest_collection_modifyitems, a plugin), or a pass
  whose plugin logged no collection at all (apuq #112 r2 CSO N1(b)). Nodes a conftest keeps from
  being collected at all (collect_ignore, pytest_ignore_collect) are not seen here; their starts fail
  as not-executed;
- census-failed: the census itself (an ordinary full run) did not pass;
- empty: the census saw no env-passing start at all, so the plugin measured nothing;
- leaked: once a pass ended, a process still held a file (or its cwd) under that pass's temp dirs: most
  often a child that left the pass's tree (a detached daemon in its own session) and that its test's
  teardown did not stop, e.g. because the teardown's stop was the start the pass forced (ceo 09:4xZ
  2026-12-08: 87 orphaned serverproc daemons). Each holder is named by its pid and start time (the two
  name one process) so the operator can end it; the sweep signals none of them (apu #171 CSO B1, ceo
  ruling 22:2xZ 2026-12-21: a kill here would be a new signal-owner site). A foreign holder (a du or
  find walking the temp root) fails the sweep the same way: a false red the re-run clears. Known limit
  (#136 fwd 5183e80f CSO N3): only holders are looked at, so a pass's own detached daemon that moved its
  cwd away and holds nothing under the pass's dirs is not named; the meter counts its memory while the
  sweep runs. Where there is no /proc this is not measured, and the report says so.
A node that reached its forced start and passed swallowed the failure; it rendered nothing and is
listed as `swallowed`, not failed.

The sweep costs more than a FULL, so the FULL carries a cheap guard instead (apuq #111 CSO B2):
tests/env_render_census.txt lists the `path::function`s the static scans find a start in, and
tests/test_env_render_sweep.py fails when the scans and the list differ, so a new function with a
start fails the FULL even in a listed file (apuq #111 r2 CSO NIT 3). `--update-list` rewrites the
list, only on a sweep of the whole suite (a usage error otherwise) and only when it passes.

The exec passes and the exit pass depend only on the census, so they can run up to JOBS_MAX (2) at once
(`--jobs`, maintainer ruling 2026-12-08; the default is 1, serial, so no caller goes parallel unasked: #136 fwd
CSO N3); each pass already has its own work dir, junit report, log and
basetemp, and gets its own temp dir (TMPDIR, TMP, TEMP: a fresh dir under the sweep's own), so two
passes that use one fixed temp path do not see each other. The report is judged in pass order, so `--jobs 1` and `--jobs 2` give the
report of the serial sweep before it (pinned in the tests). Each pass runs in its own process group inside the sweep's session: a
timeout kills that pass's whole tree, and a failed pass or ^C kills the other running pass and starts no new one.

Every sweep samples the summed RSS of its whole process tree (the sweep process itself, the census, each
pass, their pytest and children) every 0.1 s and reports the peak with the passes running at it (`memory:` line). With
`--mem-budget-mib`, a peak above the budget, or no /proc to measure it, fails the sweep (maintainer rule
via maintainer 2026-12-08, after the pod's eviction at 11.7 GiB: 2 passes at once must fit ~4 GiB). The first
sample over the budget stops the sweep at once: the running passes are killed, no new pass starts, and the
report judges none of the killed passes (#136 fwd CSO N2).

Progress (task-5ce20f67: an apuq #127 merged-FULL sweep hit its 3600 s timeout with no output, so
nobody could tell which pass ran or hung): one flushed stderr line `env-render sweep: <stage>` at the start
and end of the census, each exec pass (`k of n`) and the exit pass (`exit pass: none` when it has no
child-pytest start), and after the judging. A line is a fixed template filled with numbers only (counts,
exit codes, seconds): never a path, node id, file name, env key or value, or canary. The report and its
summary stay on stdout, the summary last. At `--jobs 2` the lines of two passes interleave: each names
its pass, and a pass's `done` line is written when that pass ends, so a hung pass is the one with a
`start` line and no `done` line.

Usage: python3 tools/env_render_sweep.py [--root DIR] [--keep-pytest-plugins] [--json FILE]
       [--update-list] [--jobs N] [--mem-budget-mib MIB] [PATH ...]
Exit 0 when clean, 1 when a class above is not empty, 2 on a usage error.
"""

from __future__ import annotations

import argparse
from concurrent.futures import FIRST_EXCEPTION, ThreadPoolExecutor, wait
import json
import os
from pathlib import Path
import secrets
import shutil
import signal
import subprocess
import sys
import tempfile
import threading
import time
import xml.etree.ElementTree as ET

ROOT = Path(__file__).resolve().parents[1]
# The group signaller comes from THIS tree, not an installed apu of another commit (or none: `python3 -I
# tools/env_render_sweep.py --help` failed where apu is not installed; apu #171 CSO N1). Inserted after the
# script's own dir and before the stdlib; the tree's top level holds no module named like a stdlib one.
sys.path.insert(1, str(ROOT))
from apu.harness import _signal_group  # noqa: E402
PLUGIN = Path(__file__).resolve().with_name('env_render_sweep_plugin.py')
SCAN = Path(__file__).resolve().with_name('env_start_scan.py')
FIRST_KEY, LAST_KEY = 'AAA_FAKE_SWEEP_CANARY', 'zzz_FAKE_SWEEP_CANARY'
# os.execve / posix_spawn starts with an env that the sweep cannot force, each with its reason.
UNFORCEABLE_OK: dict[str, str] = {}
# `path::function`s with a scanned start that the census does not run (a skip), each with its reason.
NOT_EXECUTED_OK: dict[str, str] = {
    'tests/test_cooperative_cleanup_models.py::execute': ('scenario() replaces record.subprocess.Popen with a fake '
        '(tests/test_cooperative_cleanup_models.py:40), so this call never reaches a real start'),
}
CLASSES = ('shown', 'anywhere', 'unreached', 'unquiet', 'unforceable', 'unattributed', 'unidentified',
           'not-executed', 'deselected', 'census-failed', 'empty', 'leaked')
NO_FRAME = '<no suite frame>'
CENSUS_LIST = ROOT / 'tests' / 'env_render_census.txt'
_LIST_HEAD = ('# path::function of each env-passing or child-pytest start (the static scans in\n'
              '# tools/env_start_scan.py). Written by python3 tools/env_render_sweep.py --update-list\n'
              '# after a passing sweep of the whole suite; tests/test_env_render_sweep.py fails when the\n'
              '# scans and this differ.\n')
OUTSIDE_NODES = ('<collect>', '<between>')
# At most this many passes at once: 10 concurrent pytests on the pod's memory is the 2026-11-18 eviction
# risk.
JOBS_MAX = 2
# One pass's limit in seconds (a module value so the tests can shorten it).
PASS_TIMEOUT = 3000
# Each pass runs in its own process group, so a timeout or a stop kills its whole tree, not only its
# pytest. Not its own session: merged_full stops a sweep by its session id (merge-review early read (3)).
_OWN_GROUP = {'process_group': 0} if hasattr(os, 'killpg') else {}
# The passes now running, and whether the sweep is stopping (then no new pass starts). A pass is
# reaped only under _LIVE_LOCK, and killed only under it while unreaped, so a kill never reaches a group
# id that was freed and reused meanwhile (#136 CSO B1; the merged_full B1 class).
_LIVE: set = set()
_LIVE_LOCK = threading.Lock()
_STOPPING = threading.Event()
# The FULL's stand-in for this sweep: a pass deselects it, since the sweep is the check it stands in
# for, and with a stale list it would fail the census, so --update-list could never refresh the list.
# The plugin deselects this exact node id only: pytest's --deselect matches by prefix, so it also kept
# `..._extra`, `...2` and a parametrized `...[x]` out of every pass (apuq #112 CSO B1).
LIST_GUARD = 'tests/test_env_render_sweep.py::test_the_census_file_list_is_the_static_scan'


class _Quiet(dict):
    """The env of a pass: its repr shows only its size, so a failure of this tool cannot print it."""

    def __repr__(self):
        return f'<environment: {len(self)} variables>'


def junit_key(nodeid: str) -> tuple[str, str]:
    """The (classname, name) a junit report gives `nodeid`, as pytest's junitxml mangles it."""
    nodeid = nodeid.split('::[script:', 1)[0]
    path, *names = nodeid.split('::')
    if path.endswith('.py'):
        path = path[:-3]
    parts = [path.replace('/', '.').replace('\\', '.'), *names]
    return '.'.join(parts[:-1]), parts[-1]


def _shows(text: str, canaries) -> bool:
    return any(c in text for c in canaries)


def _kill_tree(proc) -> None:
    """Kills a pass: its whole process group where there is one, else its pytest. Call it holding
    _LIVE_LOCK. A pass already reaped is left alone: its group id may belong to another process by now."""
    if proc.returncode is not None:
        return
    try:
        if _OWN_GROUP:
            _signal_group(proc, signal.SIGKILL)  # apu's one group signaller: checks unreaped under its own lock
        else:
            proc.kill()
    except OSError:
        pass


def _reaped(proc) -> bool:
    """Whether the pass has ended; reaps it if so, under _LIVE_LOCK."""
    with _LIVE_LOCK:
        return proc.poll() is not None


def _end(proc) -> None:
    """Kills an unreaped pass's tree and reaps it, all under _LIVE_LOCK. Known limit (#136 fwd CSO N4): the
    wait has no timeout, so a pass leader stuck in uninterruptible sleep (D state) after SIGKILL holds the
    lock, and the meter and the other pass wait with it until the kernel lets it go. Kept as a documented
    limit (#136 fwd 5183e80f CSO N2, accepted): a bounded wait would leave an unreaped group id that could be
    freed and reused under a later kill."""
    with _LIVE_LOCK:
        _kill_tree(proc)
        proc.wait()


def _text(file) -> str:
    file.seek(0)
    return file.read().decode(errors='replace').replace('\r\n', '\n').replace('\r', '\n')


def _stop_live() -> None:
    """Starts no new pass and kills the running ones (a pass failed, or the sweep was interrupted)."""
    with _LIVE_LOCK:
        _STOPPING.set()
        for proc in _LIVE:
            _kill_tree(proc)


_PAGE = os.sysconf('SC_PAGE_SIZE') if hasattr(os, 'sysconf') else 4096


def _proc_table(with_start: bool = False):
    """{pid: (ppid, pgid, rss bytes)} of every process /proc shows, or None where there is no /proc.
    With `with_start`, each value also ends with the process's start time in clock ticks (with the pid,
    it names one process: a reused pid has another start time). A process that ends while it is read
    is left out."""
    if not os.path.isdir('/proc/self'):
        return None
    table = {}
    for name in os.listdir('/proc'):
        if not name.isdigit():
            continue
        try:
            with open(f'/proc/{name}/stat') as stat:
                fields = stat.read().rsplit(')', 1)[1].split()
            with open(f'/proc/{name}/statm') as statm:
                rss = int(statm.read().split()[1]) * _PAGE
        except (OSError, IndexError, ValueError):
            continue
        table[int(name)] = (int(fields[1]), int(fields[2]), rss) + ((int(fields[19]),) if with_start else ())
    return table


def tree_rss(top: int, groups=(), known: dict | None = None) -> int | None:
    """The summed RSS in bytes of `top`'s descendants (not `top` itself) and of every process in one
    of the process `groups` (a pass's tree that left it by a double fork stays in its group). None where
    there is no /proc. Pages two processes share count twice.

    A daemon in its own session whose parent exits has ppid 1 and its own group, so neither walk sees
    it while it still holds its memory (ceo 09:4xZ: 28 orphaned serverproc daemons per sweep). With a
    `known` dict {pid: start time}, kept by the caller across calls, every process once seen here is
    added to it and counted while it lives with the same start time. Without `known` (a single call),
    such a process is not counted: the sum is then a lower bound."""
    table = _proc_table(with_start=True)
    if table is None:
        return None
    children: dict[int, list[int]] = {}
    for pid, (ppid, _, _, _) in table.items():
        children.setdefault(ppid, []).append(pid)
    seen, todo = set(), list(children.get(top, ()))
    while todo:
        pid = todo.pop()
        if pid not in seen:
            seen.add(pid)
            todo.extend(children.get(pid, ()))
    groups = set(groups)
    seen.update(pid for pid, (_, pgid, _, _) in table.items() if pgid in groups and pid != top)
    if known is not None:
        for pid in seen:
            known[pid] = table[pid][3]
        seen.update(pid for pid, start in known.items() if pid in table and table[pid][3] == start and pid != top)
        for pid in [pid for pid, start in known.items() if pid not in table or table[pid][3] != start]:
            del known[pid]  # ended, or the pid now names another process
    return sum(table[pid][2] for pid in seen)


def _own_rss() -> int | None:
    """This process's RSS in bytes, or None where there is no /proc."""
    try:
        with open('/proc/self/statm') as statm:
            return int(statm.read().split()[1]) * _PAGE
    except (OSError, IndexError, ValueError):
        return None


def _under(link: str, dirs) -> bool:
    return any(link == d or link.startswith(d + os.sep) for d in dirs)


def _holds(pid: int, dirs) -> bool:
    """Whether process `pid` has its cwd or an open file under one of `dirs` (real paths). Reads only
    /proc/<pid>/cwd and /proc/<pid>/fd links; never its environment."""
    try:
        links = [os.readlink(f'/proc/{pid}/cwd')]
        links += [os.readlink(f'/proc/{pid}/fd/{fd}') for fd in os.listdir(f'/proc/{pid}/fd')]
    except OSError:  # ended, or not ours to read
        return False
    return any(_under(link, dirs) for link in links)


def _start_time(pid: int) -> int | None:
    """The start time of process `pid` in clock ticks (with the pid, it names one process), or None."""
    try:
        with open(f'/proc/{pid}/stat') as stat:
            return int(stat.read().rsplit(')', 1)[1].split()[19])
    except (OSError, IndexError, ValueError):
        return None


def leaked_holders(dirs) -> list[tuple[int, int | None]] | None:
    """Every process other than this one that still holds a file (or its cwd) under `dirs`, as (pid, start
    time) sorted by pid, or None where there is no /proc. Called once a pass has ended, before its temp dirs
    are removed: whatever still holds them is most often a process the pass started and nobody stopped (a
    test's detached daemon whose teardown stop was the forced start; ceo 09:4xZ). Each one fails the sweep
    as leaked. Nothing is signalled (apu #171 CSO B1): the pid and start time name the process for the
    operator, and a foreign holder (a seat's du/find walking the temp root) is never touched. Pid 1 and
    lower are never looked at."""
    if not os.path.isdir('/proc/self'):
        return None
    dirs = [os.path.realpath(d) for d in dirs]
    me, held = os.getpid(), []
    for name in os.listdir('/proc'):
        if not name.isdigit() or int(name) == me or int(name) <= 1:
            continue
        pid = int(name)
        if _holds(pid, dirs):
            held.append((pid, _start_time(pid)))
    return sorted(held)


class MemoryMeter:
    """Samples, every `interval` s while it is entered, the summed RSS of the sweep's whole process
    tree (the sweep process itself, every pass, its pytest and all their children) and keeps the peak,
    with how many passes ran at that sample and the sweep's own share of it (maintainer rule
    2026-12-08: the pod was evicted at 11.7 GiB). A spike shorter than `interval` can be missed: the
    peak is a sampled lower bound of the true peak, of a sum that itself reads shared pages twice.

    Each sample reads the passes and /proc while it holds _LIVE_LOCK, and sums only the groups of
    passes not yet reaped: no pass is reaped meanwhile, so no group id it names can have been freed and
    reused by another process (#136 CSO N2), and the pass count belongs to the same read (merge-review
    NIT2)."""

    def __init__(self, interval: float = 0.1, budget: int | None = None):
        self.interval, self.peak, self.peak_passes, self.samples = interval, 0, 0, 0
        self.peak_self = 0
        # Over `budget`, the first sample stops the sweep: it kills the running passes and starts no new
        # one (#136 fwd CSO N2), so an over-budget sweep does not run on until its end.
        self.budget, self.stopped = budget, False
        self.measured = os.path.isdir('/proc/self')
        self._stop, self._thread = threading.Event(), None
        self._known: dict = {}  # every process once in the tree, so an orphaned daemon is still counted

    def sample(self) -> None:
        with _LIVE_LOCK:
            running = [proc for proc in _LIVE if proc.returncode is None]
            groups = [proc.pid for proc in running] if _OWN_GROUP else []
            rss = tree_rss(os.getpid(), groups, known=self._known)
            own = _own_rss()
        if rss is None or own is None:
            return
        self.samples += 1
        if rss + own > self.peak:
            self.peak, self.peak_passes, self.peak_self = rss + own, len(running), own
        if self.budget is not None and rss + own > self.budget and not self.stopped:
            self.stopped = True
            _stop_live()  # takes _LIVE_LOCK itself: called after this sample let it go

    def _run(self) -> None:
        while not self._stop.is_set():
            self.sample()
            self._stop.wait(self.interval)

    def __enter__(self):
        if self.measured:
            self._thread = threading.Thread(target=self._run, name='sweep-memory-meter', daemon=True)
            self._thread.start()
        return self

    def __exit__(self, *exc):
        self._stop.set()
        if self._thread is not None:
            self._thread.join()
        return False

    def report(self, budget: int | None) -> dict:
        over = budget is not None and (not self.measured or not self.samples or self.peak > budget)
        return {'peak_bytes': self.peak, 'peak_passes': self.peak_passes, 'self_bytes': self.peak_self,
                'samples': self.samples,
                'measured': self.measured, 'budget_bytes': budget, 'over': over, 'stopped': self.stopped}


def _mib(n: int) -> str:
    return f'{n / 2**20:.1f} MiB'


def run_pass(root: Path, paths, mode: str, k: int, canaries, work: Path, keep_plugins: bool = False):
    """One pytest run of `paths` under the plugin. Returns a dict: code, the log records, per junit
    case whether it failed and whether it shows a canary, and whether the console or the junit report
    shows one. The canaries leave this function only as booleans."""
    work.mkdir(parents=True, exist_ok=True)
    plugdir = work / 'plug'
    plugdir.mkdir(exist_ok=True)
    shutil.copyfile(PLUGIN, plugdir / PLUGIN.name)
    log, report = work / 'starts.jsonl', work / 'report.xml'
    # Its own temp dir, short (beside the sweep's, not under `work`) for socket paths: passes run at
    # once must not share a fixed path in the temp dir (the cross-pass canary in the tests).
    tmp = tempfile.mkdtemp(prefix='sw-')
    env = _Quiet({FIRST_KEY: canaries[0]})
    env.update((k_, v) for k_, v in os.environ.items()
               if k_ not in ('PYTEST_ADDOPTS', 'PYTEST_PLUGINS') and not k_.startswith('APU_SWEEP_'))
    if keep_plugins and os.environ.get('PYTEST_PLUGINS'):
        env['PYTEST_PLUGINS'] = os.environ['PYTEST_PLUGINS']
    env.update(APU_SWEEP_MODE=mode, APU_SWEEP_K=str(k), APU_SWEEP_LOG=str(log), APU_SWEEP_ROOT=str(root),
               APU_SWEEP_GUARD=LIST_GUARD)
    env.update(TMPDIR=tmp, TMP=tmp, TEMP=tmp)
    env['PYTHONPATH'] = os.pathsep.join([str(plugdir), str(root / 'tests')]
                                        + [p for p in [os.environ.get('PYTHONPATH')] if p])
    env[LAST_KEY] = canaries[1]
    argv = [sys.executable, '-m', 'pytest', '-p', 'env_render_sweep_plugin', '-p', 'no:cacheprovider',
            '-vv', '-l', '--tb=long', '-rA', '-o', 'junit_logging=all',
            '-o', 'junit_log_passing_tests=true', '--junitxml', str(report), '--basetemp', str(work / 'bt'),
            '--rootdir', str(root), *paths]
    started = time.monotonic()
    proc = None
    # The output goes to unnamed temp files, not pipes: communicate() would reap the pass outside
    # _LIVE_LOCK. The worker polls under the lock instead.
    out, err = tempfile.TemporaryFile(), tempfile.TemporaryFile()
    try:
        with _LIVE_LOCK:
            if _STOPPING.is_set():
                raise RuntimeError('the sweep is stopping')
            proc = subprocess.Popen(argv, cwd=root, env=env, stdin=subprocess.DEVNULL, stdout=out, stderr=err,
                                    process_group=_OWN_GROUP.get('process_group'))
            _LIVE.add(proc)
        deadline = time.monotonic() + PASS_TIMEOUT
        while not _reaped(proc):
            if time.monotonic() >= deadline:
                raise TimeoutError
            time.sleep(0.2)
        stdout, stderr = _text(out), _text(err)
    except Exception:
        if proc is not None:
            _end(proc)
        raise RuntimeError(f'the {mode} pass (k={k}) could not run') from None
    except BaseException:  # an interrupt: the pass's group no longer gets the terminal's ^C
        if proc is not None:
            _end(proc)
        raise
    finally:
        out.close()
        err.close()
        if proc is not None:
            with _LIVE_LOCK:
                _LIVE.discard(proc)
        # The pass has ended (or was killed): what still holds its temp dirs left its tree, e.g. by a
        # new session, so no group kill reached it. Each holder is named and fails the sweep; none is
        # signalled (apu #171 CSO B1).
        leaked = leaked_holders([work / 'bt', tmp])
        shutil.rmtree(tmp, ignore_errors=True)
    seconds = time.monotonic() - started
    code, console_shows = proc.returncode, _shows(stdout + stderr, canaries)
    tail = [line for line in stdout.splitlines()[-3:] if not _shows(line, canaries)]
    del proc, env, stdout, stderr
    records = [json.loads(line) for line in log.read_text().splitlines()] if log.exists() else []
    cases, junit_shows = _junit_cases(report, canaries) if report.exists() else ({}, False)
    shutil.rmtree(work / 'bt', ignore_errors=True)
    return {'code': code, 'records': records, 'cases': cases, 'console_shows': console_shows,
            'junit_shows': junit_shows, 'seconds': round(seconds, 1), 'tail': tail, 'leaked': leaked}


def _parse_junit(report: Path, canaries):
    text = report.read_text()
    cases = {}
    for case in ET.fromstring(text).iter('testcase'):
        body = ET.tostring(case, encoding='unicode')
        cases[(case.get('classname', ''), case.get('name', ''))] = {
            'failed': case.find('failure') is not None or case.find('error') is not None,
            'skipped': case.find('skipped') is not None,
            'shows': _shows(body, canaries)}
    return cases, _shows(text, canaries)


def _junit_cases(report: Path, canaries):
    """Per junit case: failed, skipped, shows a canary; and whether the report shows one. The junit
    of the exit pass holds the whole env a child printed, so a parse error is raised here, outside the
    frame whose locals hold that text, and `from None` (apuq #111 CSO N4: -l renders the locals)."""
    try:
        return _parse_junit(report, canaries)
    except Exception:
        pass
    raise RuntimeError(f'the junit report {report.name} could not be parsed') from None


def _file(node: str) -> str:
    return node.split('::')[0]


def scanned_starts(root: Path) -> set[str]:
    """`path::function` of each function the static scans (env_passing_starts and child_pytest_sites
    in tools/env_start_scan.py) find an env-passing or child-pytest start in. Every suite, a fake
    one included, is scanned by this tool's own scans."""
    import importlib.util
    spec = importlib.util.spec_from_file_location('_env_render_sweep_scan', SCAN)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return set(module.env_passing_starts(root) | module.child_pytest_sites(root))


def _within(start: str, root: Path, paths) -> bool:
    """`start` (path::function) is in one of the swept `paths` (a directory, a file, or a node id,
    whose names must include the function)."""
    file, function = start.split('::', 1)
    for given in paths:
        given_file, *names = str(given).split('::')
        base = (root / given_file).resolve()
        target = (root / file).resolve()
        if (target == base or base in target.parents) and (not names or function in names):
            return True
    return False


def whole_suite(root: Path, paths) -> bool:
    return {(root / str(p)).resolve() for p in paths} == {(root / 'tests').resolve()}


def _census_list(root: Path) -> Path:
    return root / CENSUS_LIST.relative_to(ROOT)


def write_census_list(root: Path = ROOT) -> None:
    _census_list(root).write_text(_LIST_HEAD + ''.join(f'{f}\n' for f in sorted(scanned_starts(root))))


def census_list_drift(root: Path = ROOT) -> tuple[list[str], list[str]]:
    """(path::functions the scans find a start in that the committed list lacks, listed ones they do
    not).
    A missing list raises OSError: a guard with no list is no pass."""
    listed = {line.strip() for line in _census_list(root).read_text().splitlines()
              if line.strip() and not line.startswith('#')}
    scanned = scanned_starts(root)
    return sorted(scanned - listed), sorted(listed - scanned)


def run_passes(specs, jobs: int, started=None, ended=None):
    """run_pass(*spec) for each spec, at most `jobs` at once; the results in spec order. `started(i)` and
    `ended(i, result)`, when given, run in the pass's own thread right before and right after it."""
    def one(i):
        if started:
            started(i)
        result = run_pass(*specs[i])
        if ended:
            ended(i, result)
        return result
    if jobs == 1:
        return [one(i) for i in range(len(specs))]
    try:
        with ThreadPoolExecutor(max_workers=jobs) as pool:
            futures = [pool.submit(one, i) for i in range(len(specs))]
            try:
                # The first failure is raised at once, not after the passes before it end.
                done, _ = wait(futures, return_when=FIRST_EXCEPTION)
                for future in futures:
                    if future in done and future.exception() is not None:
                        future.result()
                return [future.result() for future in futures]
            except BaseException:  # one pass failed or ^C: the other running pass is killed, none starts
                for future in futures:
                    future.cancel()
                _stop_live()
                raise
    finally:
        _STOPPING.clear()  # after the pool has drained, so a later sweep starts its passes


class _BudgetStop(Exception):
    """The memory meter stopped the sweep over its budget (#136 fwd CSO N2)."""


def sweep(root: Path = ROOT, paths=('tests',), keep_plugins: bool = False, work: Path | None = None,
          not_executed_ok: dict[str, str] | None = None, jobs: int = 1, mem_budget: int | None = None):
    """Runs the census, then every exec pass and the exit pass, at most `jobs` at once; returns the
    report (see the module doc)."""
    if type(jobs) is not int or not 1 <= jobs <= JOBS_MAX:
        raise ValueError(f'jobs must be 1 to {JOBS_MAX}')
    if mem_budget is not None and (type(mem_budget) is not int or mem_budget <= 0):
        raise ValueError('mem_budget must be a positive number of bytes')
    not_executed_ok = NOT_EXECUTED_OK if not_executed_ok is None else not_executed_ok
    canaries = ('canary-first-' + secrets.token_hex(16), 'canary-last-' + secrets.token_hex(16))
    own = work is None
    work = Path(tempfile.mkdtemp(prefix='env-sweep-')) if own else work
    found = {c: set() for c in CLASSES}
    passes, swallowed = [], set()
    began = time.monotonic()

    def judge(name, result):
        shown = {f'{c}::{n}' for (c, n), case in result['cases'].items() if case['shows']}
        found['shown'].update(f'{name}: {s}' for s in sorted(shown))
        if (result['console_shows'] or result['junit_shows']) and not shown:
            found['anywhere'].add(name)
        passes.append({'pass': name, 'code': result['code'], 'seconds': result['seconds'],
                       'cases': len(result['cases'])})
        collections = [r for r in result['records'] if r['kind'] == 'collection']
        if not collections:
            found['deselected'].add(f'{name}: the plugin logged no collection')
        for r in collections:
            found['deselected'].update(f'{name}: {n}' for n in sorted(set(r['dropped']) | set(r['deselected']))
                                       if n != LIST_GUARD)
        if result.get('leaked'):
            held = ', '.join(f'pid {pid} (start {start})' for pid, start in result['leaked'])
            found['leaked'].add(f"{name}: {len(result['leaked'])} process(es) still held the pass's temp dirs "
                                f"after it ended: {held}. None was signalled: most often a detached child its "
                                "own teardown did not stop (end it by its pid, checking the start time); a du "
                                "or find walking the temp root is a false red, re-run")
        if junit_key(LIST_GUARD) in result['cases']:  # exactly the guard: it is dropped, never run
            found['deselected'].add(f'{name}: {LIST_GUARD} ran')

    # The meter runs over the census and every pass, so its peak is the sweep's, at --jobs 2 the two
    # passes at once included.
    meter = MemoryMeter(budget=mem_budget).__enter__()
    census_starts, not_executed = {'env': 0, 'child': 0, 'nodes': 0, 'max_k': 0}, []
    try:
        _progress('census-start')
        try:
            census = run_pass(root, list(paths), 'census', 0, canaries, work / 'census', keep_plugins)
        except RuntimeError:  # the meter can stop the sweep before the census starts (the sweep alone over budget)
            if meter.stopped:
                raise _BudgetStop from None
            raise
        if meter.stopped:  # over the memory budget: the census was killed, so nothing in it is judged
            raise _BudgetStop
        judge('census', census)
        if census['code'] != 0 or any(c['failed'] for c in census['cases'].values()):
            found['census-failed'].update(f'{c}::{n}' for (c, n), case in census['cases'].items()
                                          if case['failed'])
            found['census-failed'].add(f"exit {census['code']}: {' | '.join(census['tail'])}")
        starts = [r for r in census['records'] if r['kind'] == 'popen']
        most, census_site = {}, {}
        for r in starts:
            if r.get('n'):
                most[r['node']] = max(most.get(r['node'], 0), r['n'])
                census_site[(r['node'], r['n'])] = r.get('site')
        if not most:
            found['empty'].add('the census saw no start that passes an env: the plugin measured nothing')
        for r in starts:
            if r.get('rendering'):
                found['unquiet'].add(f"{r['node']} ({', '.join(sorted(set(r['rendering'])))})")
        for r in census['records']:
            if r['kind'] == 'unforceable' and r['node'] not in UNFORCEABLE_OK:
                found['unforceable'].add(f"{r['node']} ({r['call']})")
        for node in sorted(set(most) & set(OUTSIDE_NODES)):
            found['unattributed'].add(node)
            del most[node]
        found['unidentified'].update(r['node'] for r in starts if (r['env'] or r['child'])
                                     and r.get('site') == NO_FRAME and r['node'] not in OUTSIDE_NODES)
        order = list(dict.fromkeys(_file(r['node']) for r in census['records']
                                   if r['node'] not in OUTSIDE_NODES))
        max_k = max(most.values(), default=0)
        wanted = {k: {n for n, m in most.items() if m >= k} for k in range(1, max_k + 1)}
        children = {r['node'] for r in starts if r['child'] and r['node'] not in OUTSIDE_NODES}
        specs = [(root, [f for f in order if any(_file(n) == f for n in nodes)], 'exec', k, canaries,
                  work / f'exec{k}', keep_plugins) for k, nodes in wanted.items()]
        if children:
            specs.append((root, [f for f in order if any(_file(n) == f for n in children)], 'exit', 0,
                          canaries, work / 'exit', keep_plugins))
        _progress('census-done', census['code'], len(census['cases']), len(most), max_k, census['seconds'],
                  time.monotonic() - began)

        def started(i):  # in the pass's worker thread, right before its pytest starts
            _, files, mode, k = specs[i][:4]
            if mode == 'exec':
                _progress('exec-start', k, max_k, len(wanted[k]), len(files))
            else:
                _progress('exit-start', len(children), len(files))

        def ended(i, result):  # in the pass's worker thread, as soon as the pass ends
            mode, k = specs[i][2:4]
            if mode == 'exec':
                _progress('exec-done', k, max_k, result['code'], len(result['cases']), result['seconds'],
                          time.monotonic() - began)
            else:
                _progress('exit-done', result['code'], len(result['cases']), result['seconds'],
                          time.monotonic() - began)
        try:
            results = run_passes(specs, jobs, started, ended)
        except RuntimeError:
            if meter.stopped:
                raise _BudgetStop from None
            raise
        if meter.stopped:  # a pass ran while the budget was crossed and was killed: judge none of them
            raise _BudgetStop
        for k, nodes in wanted.items():
            result = results[k - 1]
            judge(f'exec k={k}', result)
            forced, shifted = set(), set()
            for r in result['records']:
                if r.get('forced') != 'exec' or r['node'] not in nodes:
                    continue
                want = census_site.get((r['node'], k))
                if r.get('site') == want:
                    forced.add(r['node'])
                else:  # a shifted start: this pass forced another one than the census k-th
                    shifted.add(r['node'])
                    found['unreached'].add(f"exec k={k}: {r['node']} (forced {r.get('site')}; "
                                           f'the census start {k} was {want})')
            found['unreached'].update(f'exec k={k}: {n}' for n in sorted(nodes - forced - shifted))
            swallowed.update(f'exec k={k}: {n}' for n in sorted(nodes & forced)
                             if not result['cases'].get(junit_key(n), {}).get('failed', True))
        if children:
            result = results[-1]
            judge('exit', result)
            forced = {r['node'] for r in result['records'] if r.get('forced') == 'exit'}
            found['unreached'].update(f'exit: {n}' for n in sorted(children - forced))
            swallowed.update(f'exit: {n}' for n in sorted(children & forced)
                             if not result['cases'].get(junit_key(n), {}).get('failed', True))
        else:
            _progress('exit-none')
        # A start in conftest.py, a fixture or a helper runs under another function's node: the
        # frames on its stack name each function it is in.
        executed = {where for r in census['records'] for where in r.get('where', ())}
        not_executed = sorted(s_ for s_ in scanned_starts(root) - executed if _within(s_, root, paths))
        found['not-executed'].update(f for f in not_executed if f not in not_executed_ok)
        census_starts = {'env': sum(1 for r in starts if r['env']), 'child': len(children),
                         'nodes': len(most), 'max_k': max(most.values(), default=0)}
        _progress('judged', time.monotonic() - began)
    except _BudgetStop:  # the report fails on the budget alone; the killed passes are not judged
        passes.clear()
        swallowed.clear()
        for judged in found.values():
            judged.clear()
    finally:
        meter.__exit__(None, None, None)
        _STOPPING.clear()  # a budget stop at --jobs 1 set it outside run_passes; the next sweep starts passes
        if own:
            shutil.rmtree(work, ignore_errors=True)
    del canaries
    memory = meter.report(mem_budget)
    return {'ok': not any(found.values()) and not memory['over'], 'memory': memory,
            'leak_check': 'measured' if os.path.isdir('/proc/self') else 'not measured (no /proc)',
            'found': {c: sorted(v) for c, v in found.items()},
            'swallowed': sorted(swallowed), 'not_executed': not_executed, 'passes': passes,
            'census': census_starts,
            'seconds': round(sum(p['seconds'] for p in passes), 1)}


# The progress lines: fixed templates, filled with numbers only (task-5ce20f67).
PROGRESS = {
    'census-start': 'census start',
    'census-done': 'census done: exit %d, %d cases, %d nodes, %d exec passes to run, %.1f s, %.1f s in all',
    'exec-start': 'exec pass %d of %d start: %d nodes, %d files',
    'exec-done': 'exec pass %d of %d done: exit %d, %d cases, %.1f s, %.1f s in all',
    'exit-start': 'exit pass start: %d nodes, %d files',
    'exit-done': 'exit pass done: exit %d, %d cases, %.1f s, %.1f s in all',
    'exit-none': 'exit pass: none (no child-pytest start)',
    'judged': 'judged: %.1f s in all',
}

_PROGRESS_LOCK = threading.Lock()


def _progress(stage: str, *numbers) -> None:
    """One flushed stderr line: PROGRESS[stage] filled with numbers (int or float, never bool or text), so no
    caller value can reach it and a refusal names only the stage. A broken stderr never fails the sweep."""
    if stage not in PROGRESS or any(type(n) not in (int, float) for n in numbers):
        raise TypeError(f'progress {stage if stage in PROGRESS else "?"}: numbers only')
    line = f'env-render sweep: {PROGRESS[stage] % numbers}'[:200]
    try:
        with _PROGRESS_LOCK:  # two pass threads write at once at --jobs 2: whole lines only
            print(line, file=sys.stderr, flush=True)
    except (OSError, ValueError):
        pass


def summary(report) -> str:
    return (f"env-render sweep: {'PASS' if report['ok'] else 'FAIL'}; census: {report['census']}; "
            f"total {report['seconds']} s")


def render(report, notes=()) -> str:
    """The report; its LAST line is the summary (the merged-FULL gate reads that line)."""
    lines = [f"  pass {p['pass']}: exit {p['code']}, {p['cases']} cases, {p['seconds']} s" for p in report['passes']]
    for name in CLASSES:
        for item in report['found'][name]:
            lines.append(f'{name}: {item}')
    lines += [f'swallowed (recorded, not failed): {s}' for s in report['swallowed']]
    lines += [f'not executed, with a reason (NOT_EXECUTED_OK): {f}' for f in report['not_executed']
              if f not in report['found']['not-executed']]
    if report.get('leak_check', 'measured') != 'measured':
        lines.append(f"leaked: {report['leak_check']}")
    memory = report.get('memory')
    if memory:
        budget = memory['budget_bytes']
        lines.append(f"memory: peak RSS of the sweep's process tree {_mib(memory['peak_bytes'])} "
                     f"({memory['peak_bytes']} bytes; the sweep itself {_mib(memory.get('self_bytes', 0))}) "
                     f"with {memory['peak_passes']} passes running, "
                     f"{memory['samples']} samples"
                     + ('' if memory['measured'] else ' (not measured: no /proc)')
                     + ('' if budget is None else f"; budget {_mib(budget)}: "
                        f"{'OVER' if memory['over'] else 'within'}")
                     + ('; the sweep was stopped there' if memory.get('stopped') else ''))
    return '\n'.join([*lines, *notes, summary(report)])


def main(argv=None) -> int:
    parser = argparse.ArgumentParser(description=__doc__.split('\n')[0])
    parser.add_argument('--root', type=Path, default=ROOT)
    parser.add_argument('--keep-pytest-plugins', action='store_true',
                        help='keep PYTEST_PLUGINS for the passes (a pod test-slot plugin); never inside a run')
    parser.add_argument('--json', type=Path, help='also write the report here as JSON')
    parser.add_argument('--update-list', action='store_true',
                        help=f'rewrite {CENSUS_LIST.relative_to(ROOT)} from the static scans, only if the sweep passes')
    parser.add_argument('--jobs', type=int, choices=range(1, JOBS_MAX + 1), default=1,
                        help=f'passes after the census at once (1 to {JOBS_MAX}; default 1, serial)')
    parser.add_argument('--mem-budget-mib', type=int, metavar='MIB',
                        help='fail when the peak RSS of the sweep\'s process tree exceeds this (or cannot be measured)')
    parser.add_argument('paths', nargs='*', default=['tests'])
    args = parser.parse_args(argv)
    if args.update_list and not whole_suite(args.root.resolve(), args.paths):
        print('--update-list needs a sweep of the whole suite (no PATH, or tests): a partial sweep '
              'cannot refresh the list', file=sys.stderr)
        return 2
    if args.mem_budget_mib is not None and args.mem_budget_mib <= 0:
        print('--mem-budget-mib must be a positive number', file=sys.stderr)
        return 2
    budget = None if args.mem_budget_mib is None else args.mem_budget_mib * 2**20
    report = sweep(args.root.resolve(), args.paths, args.keep_pytest_plugins, jobs=args.jobs, mem_budget=budget)
    notes = []
    if args.update_list and report['ok']:
        write_census_list(args.root.resolve())
        notes.append(f'wrote {_census_list(args.root.resolve())}')
    print(render(report, notes))
    if args.json:
        args.json.write_text(json.dumps(report, indent=1))
    return 0 if report['ok'] else 1


if __name__ == '__main__':
    sys.exit(main())
