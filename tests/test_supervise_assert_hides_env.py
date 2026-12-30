"""An assert raised inside harness.supervise must not print the child's environment (apu #139 CSO N1).

quiet_start() lets an AssertionError leave as itself (it is a test's outcome, tests/quiet_env.py
OUTCOMES), so the exception keeps every frame above the assert. A test fixture that asserts inside
the product's own call (client_deadline_fixture's Output.read calls until(), which asserts at its
watchdog) raises through harness.supervise, and -l renders supervise's `child_env` local. With the
watchdog at 0.05 s, test_codex_harness.py's max_seconds test printed the env in 3 lines at apu
9496d20e. The product side is apu #140 (the child env is a ChildEnv, whose repr is a count).

The case runs that node as a child pytest under -vv -l --tb=long with two fake canary keys in its env
(one sorts first, one last), asserts the node failed on the watchdog (else it measures nothing) and
that no canary was printed. The known-negative runs a stand-in that asserts with a plain-dict env
local in the same way, and finds the canary.
"""

from __future__ import annotations

import os
import re
import secrets
import subprocess
import sys
from pathlib import Path

from quiet_env import QuietEnv, quiet_start

ROOT = Path(__file__).resolve().parents[1]
NODE = 'tests/test_codex_harness.py::test_max_seconds_stops_codex_and_everything_it_started'
WATCHDOG_ASSERT = 'client child did not enter its fixture'


def _run(tmp_path: Path, node: str, cwd: Path = ROOT) -> tuple[bool, bool]:
    """(failed on the watchdog assert, shown) for `node`, whose wait for the client's child fails at once."""
    first, last = 'canary-first-' + secrets.token_hex(16), 'canary-last-' + secrets.token_hex(16)
    env = QuietEnv({k: v for k, v in os.environ.items() if k not in ('PYTEST_PLUGINS', 'PYTEST_ADDOPTS')})
    env.update(AAA_FAKE_CANARY_TOKEN=first, zzz_FAKE_CANARY_TOKEN=last, APU_CLIENT_TEST_NEVER_ENTERS='1')
    with quiet_start():
        proc = subprocess.run(
            [sys.executable, '-m', 'pytest', '-p', 'no:cacheprovider', '-vv', '-l', '--tb=long',
             '--basetemp', str(tmp_path / 'bt'), node],
            cwd=cwd, env=env, stdin=subprocess.DEVNULL, capture_output=True, text=True, timeout=600)
    output = proc.stdout + proc.stderr
    failed = (proc.returncode == 1 and re.search(r'(?<![0-9])1 failed\b', proc.stdout) is not None
              and WATCHDOG_ASSERT in output)
    shown = first in output or last in output
    del proc, output
    return failed, shown


def test_an_assert_inside_supervise_does_not_print_the_child_env(tmp_path):
    failed, shown = _run(tmp_path, NODE)
    assert failed, 'the node did not fail on the watchdog assert, so this measures nothing'
    assert not shown, 'an assert raised through harness.supervise printed the environment'


def test_known_negative_the_instrument_finds_a_plain_env_above_the_assert(tmp_path):
    standin = tmp_path / 'standin' / 'test_standin.py'
    standin.parent.mkdir()
    standin.write_text(
        'import os\n'
        'from quiet_env import quiet_start\n\n'
        'def supervise(child_env):\n'
        f'    assert os.environ["APU_CLIENT_TEST_NEVER_ENTERS"] != "1", {WATCHDOG_ASSERT!r}\n\n'
        'def test_x():\n'
        '    with quiet_start():\n'
        '        supervise(dict(os.environ))\n')
    (standin.parent / 'conftest.py').write_text(f'import sys\nsys.path.insert(0, {str(ROOT / "tests")!r})\n')
    failed, shown = _run(tmp_path, str(standin), cwd=standin.parent)
    assert failed and shown, 'the instrument missed an env a plain-dict frame above the assert renders'
