"""Every test module is skipped, never errored, when a real Windows pytest collects it (W-COLLECT).

secrev's platform-assumption scan of apu 4b4a5426 found tests/test_fix_work_sigterm.py:70, a skipif that called
os.geteuid() when the module was imported. On Windows that is a collection error, not a skip. This is the check
bagent got for the same class (its tests/test_windows_collect.py), over every apu test module.

The projection: a child `pytest --collect-only` loads a plugin that first imports every apu module and zoneinfo
with the real platform. zoneinfo reads sysconfig on its first import, so a pydantic first import under a faked
win32 would fail in the stdlib (secrev's artefact on test_fix_worker_sigterm.py). Then, while each test_*.py
module is imported, fcntl, termios, tty, pty, pwd, grp and resource are unimportable, os lacks its POSIX-only
names, and sys.platform is 'win32'. No test body runs. The child's summary line must show no error.
A POSIX-only module guards itself before its first POSIX-only line with
`if sys.platform == 'win32': raise unittest.SkipTest(...)`, which pytest reports as a skip.

What it does not claim: it is a projection, not Windows. A Windows-only failure inside a test body, or in a
name this list doesn't remove, is not seen. Neither is one in tests/conftest.py, which pytest loads before
collection with the real platform, or in a helper module that is not named test_*.py (g032_script_runner,
cleanup_wait_driver, ...) when the real platform imports it first; a helper first imported by a test module is
projected with that module. asyncio, sysconfig, unittest.mock and zoneinfo are imported unprojected, so a
Windows-only failure in their own import is not seen either.
"""
from pathlib import Path
import os
import subprocess
import sys

from quiet_env import QuietEnv, quiet, quiet_start

ROOT = Path(__file__).resolve().parents[1]
POSIX_MODULES = ('fcntl', 'termios', 'tty', 'pty', 'pwd', 'grp', 'resource')
POSIX_NAMES = ('getuid', 'geteuid', 'getgid', 'getegid', 'getpgid', 'killpg', 'setsid', 'fork', 'openpty',
               'mkfifo', 'O_NOFOLLOW', 'O_DIRECTORY', 'O_NOCTTY', 'waitid')
PLUGIN = '''import importlib
import os
import pkgutil
import sys

import pytest

POSIX_MODULES = %r
POSIX_NAMES = %r


def pytest_configure(config):
    # Imported with the real platform first: each one reads sys.platform or a POSIX-only module when first
    # imported, and a test module that pulls it in under the faked win32 would fail in the stdlib, not in
    # its own code (unittest.mock imports asyncio, whose win32 path needs _overlapped; secrev on bagent #234).
    import asyncio
    import sysconfig
    import unittest.mock
    import zoneinfo
    import apu
    for info in pkgutil.walk_packages(apu.__path__, 'apu.'):
        if info.name.endswith('__main__'):
            continue
        try:
            importlib.import_module(info.name)
        except Exception:
            pass


@pytest.hookimpl(hookwrapper=True)
def pytest_make_collect_report(collector):
    path = getattr(collector, 'path', None)
    projected = (type(collector).__name__ == 'Module' and path is not None and path.suffix == '.py'
                 and path.name.startswith('test_'))
    modules, names, platform = {}, {}, sys.platform
    if projected:
        for name in POSIX_MODULES:
            modules[name] = sys.modules.get(name)
            sys.modules[name] = None
        for name in POSIX_NAMES:
            if hasattr(os, name):
                names[name] = getattr(os, name)
                delattr(os, name)
        sys.platform = 'win32'
    try:
        yield
    finally:
        if projected:
            sys.platform = platform
            for name, module in modules.items():
                if module is None:
                    sys.modules.pop(name, None)
                else:
                    sys.modules[name] = module
            for name, value in names.items():
                setattr(os, name, value)
''' % (POSIX_MODULES, POSIX_NAMES)

UNGUARDED = 'import fcntl\n\n\ndef test_x():\n    pass\n'
GUARDED = ('import sys\nimport unittest\n\nif sys.platform == "win32":\n'
           '    raise unittest.SkipTest("POSIX only: fcntl")\n\nimport fcntl\n\n\ndef test_x():\n    pass\n')


def collect(tmp_path, target, projected=True):
    plugins = tmp_path / 'plugins'
    plugins.mkdir(exist_ok=True)
    (plugins / 'win_collect.py').write_text(PLUGIN)
    # The child only collects, so it takes no test slot of its own (as test_door_platform_skip does).
    env = QuietEnv({k: v for k, v in os.environ.items() if k not in ('PYTHONPATH', 'PYTEST_PLUGINS')})
    env['PYTHONPATH'] = os.pathsep.join([str(plugins), str(ROOT)])
    # As a clean `pip install . pytest` venv: no installed plugin may preload modules the projection depends on
    # (secrev on bagent #234: pytest-asyncio/anyio preloaded asyncio there and hid 90 false errors).
    env['PYTEST_DISABLE_PLUGIN_AUTOLOAD'] = '1'
    argv = [sys.executable, '-m', 'pytest', str(target), '--collect-only', '-q', '-rs', '-p', 'no:cacheprovider']
    if projected:
        argv += ['-p', 'win_collect']
    with quiet_start():
        done = subprocess.run(argv,  # launch: this interpreter's pytest, collect-only, argv built above
                              cwd=ROOT, env=env, capture_output=True, text=True, timeout=600)
    return quiet(done)


def summary(done):
    """The child's last non-blank stdout line. Called inside the bool() that asserts on it, so no test frame
    holds child output as a local for `-l` to render."""
    lines = [line for line in done.stdout.splitlines() if line.strip()]
    return lines[-1] if lines else ''


def test_every_test_module_collects_without_error_under_the_windows_projection(tmp_path):
    done = collect(tmp_path, ROOT / 'tests')
    diagnostic_ok = bool(' collected' in summary(done) and 'error' not in summary(done))
    assert diagnostic_ok, 'a test module errors at collection under the Windows projection; run it to see which'
    diagnostic_ok = bool(done.returncode == 0)
    assert diagnostic_ok, 'the projected collect-only run must exit 0'


def test_an_unguarded_posix_import_is_a_collection_error_under_the_projection(tmp_path):
    # Known-negative: the projection must turn `import fcntl` into the error a real Windows run reports.
    mutant = tmp_path / 'cases' / 'test_wc_unguarded.py'
    mutant.parent.mkdir()
    mutant.write_text(UNGUARDED)
    done = collect(tmp_path, mutant)
    diagnostic_ok = bool('1 error' in summary(done))
    assert diagnostic_ok, 'an unguarded import fcntl must error under the projection'


def test_the_same_module_collects_without_the_projection(tmp_path):
    # Control: on this host the unguarded mutant collects, so the error above is the projection's.
    mutant = tmp_path / 'cases' / 'test_wc_unguarded.py'
    mutant.parent.mkdir()
    mutant.write_text(UNGUARDED)
    done = collect(tmp_path, mutant, projected=False)
    diagnostic_ok = bool('1 test collected' in summary(done) and 'error' not in summary(done))
    assert diagnostic_ok, 'without the projection the mutant must collect its one test'


def test_a_guarded_module_is_skipped_under_the_projection(tmp_path):
    guarded = tmp_path / 'cases' / 'test_wc_guarded.py'
    guarded.parent.mkdir()
    guarded.write_text(GUARDED)
    done = collect(tmp_path, guarded)
    # A collect-only run counts no skips in its summary line; -rs lists the module's skip above it.
    diagnostic_ok = bool('error' not in summary(done) and 'SKIPPED [1]' in done.stdout
                         and 'POSIX only: fcntl' in done.stdout)
    assert diagnostic_ok, 'the module guard must make the projected collect a skip, not an error'
