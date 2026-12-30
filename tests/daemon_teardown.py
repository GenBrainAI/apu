"""No test daemon outlives its test (apu #171 CSO N1).

stop_server() is the one teardown of a detached `apu server`. It runs `server stop` up to STOP_ATTEMPTS times
(a failed start of the stop's child, which quiet_start() turns into RuntimeError, or a stop that exits non-zero,
is tried again). Then it proves the server is gone: `server status` must exit 7, the contract
tests/test_cli_server_mount.py asserts. A server still up fails the test, which names each process still holding
the test's dir by pid and start time.

no_leak() is the backstop tests/conftest.py runs after every test. Whatever still holds a file (or its cwd) under
the test's tmp_path once every fixture has been torn down is a process the test started and nobody stopped, so the
test errors and names it. This turns the env-render sweep's leaked list into a red in every FULL, not only in a sweep.

Nothing here signals a process (apu #171 CSO B1): a pid read back from /proc may already name another process, and
a foreign holder must never be touched. The pid and start time name the process for the operator.
"""

import importlib.util
import os
import sys
import time
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[1]
STOP_ATTEMPTS = 3
# How long a holder may take to exit once its stop has returned, before it counts as leaked (s).
GRACE = 3.0
_SWEEP = []


def _sweep():
    """tools/env_render_sweep.py, loaded once from this tree, for its leaked_holders(). sys.path is put back as it
    was: the tool inserts the tree's root for its own imports, and the suite must not resolve imports through it."""
    if not _SWEEP:
        # The tool imports apu.harness after putting this tree first on sys.path. Import it here first, through
        # the suite's own sys.path, so the tool binds the apu the suite tests (an installed one), never the
        # tree's copy.
        import apu.harness  # noqa: F401
        saved = list(sys.path)
        try:
            spec = importlib.util.spec_from_file_location('daemon_teardown_sweep', ROOT / 'tools' / 'env_render_sweep.py')
            module = importlib.util.module_from_spec(spec)
            spec.loader.exec_module(module)
        finally:
            sys.path[:] = saved
        _SWEEP.append(module)
    return _SWEEP[0]


def holders(dirs, grace=GRACE):
    """(pid, start time) of every other process still holding a file or its cwd under `dirs`, read again every
    0.1 s for up to `grace` s until none is left; [] when none is, and also where there is no /proc to read."""
    if not os.path.isdir('/proc/self'):
        return []
    dirs, end = [str(d) for d in dirs], time.monotonic() + grace
    while True:
        held = _sweep().leaked_holders(dirs) or []
        if not held or time.monotonic() >= end:
            return held
        time.sleep(0.1)


def named(held):
    return ', '.join(f'pid {pid} start {start}' for pid, start in held)


def no_leak(root, what):
    held = holders([root])
    if held:
        pytest.fail(f'{what}: still held after teardown by {named(held)} (pid, start time in clock ticks). '
                    'Nothing was signalled: stop it with the command that started it, or as the operator. '
                    f'If the holder is not this test\'s (a du, find or governor walking the temp root for more '
                    f'than {GRACE:g} s), it is foreign: re-run the test.',
                    pytrace=False)


def attempt(run, *args, attempts=STOP_ATTEMPTS):
    """run(*args) until it exits 0, at most `attempts` times; a failed start (RuntimeError from quiet_start())
    is tried again. The last result, or None when no start succeeded."""
    result = None
    for _ in range(attempts):
        try:
            result = run(*args)
        except RuntimeError:
            continue
        if result.returncode == 0:
            break
    return result


def stop_server(run, root, attempts=STOP_ATTEMPTS):
    """Stop the detached server that `run` (the site's own CLI runner, run(*args) -> CompletedProcess) reaches,
    and prove it is gone: `server status` exits 7. `root` is the test's dir the server's state lives under.
    Returns the stop's result; fails the test, naming the holders under `root`, when the server is still up."""
    stopped = attempt(run, 'server', 'stop', attempts=attempts)
    code = None
    for _ in range(attempts):
        try:
            code = run('server', 'status').returncode
        except RuntimeError:
            continue
        break
    if code != 7:
        held = holders([root], grace=0)
        shown = 'none, every start failed' if code is None else code
        pytest.fail(f'the fixture server is still up after {attempts} stops (status exit {shown}): '
                    f'{named(held) or "no holder under its dir"}. Nothing was signalled.', pytrace=False)
    assert stopped is not None and stopped.returncode == 0, 'the fixture server stop did not exit 0'
    return stopped
