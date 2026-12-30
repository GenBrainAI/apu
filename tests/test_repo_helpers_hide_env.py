"""A test whose repo-helper child fails to start must not print the environment.

The repo helpers (`bare_repo` and `git`, which build a git env from os.environ) and the direct starts
next to them (tests/test_fetch.py:172/177, tests/test_run.py:283/284, tests/test_encoding.py:23) pass a
copy of the whole env to `subprocess.run`. When that start fails, `-l` renders stdlib's `env_list`
local and every dict local holding the env, so a failure report prints every value in it. team-apu's
census at apu main 0105f23a found 50 test functions in 8 files doing so.

Each case runs one node as a child pytest under -vv -l --tb=long with two fake canary keys in its env
(one sorts first, one last, so a truncated repr still shows one), and a plugin that makes the start at
one named site run a program that does not exist: fork/exec then fails in the parent with `env_list`
built, as a real failed start does. The case asserts the plugin forced that site (else it measures
nothing), the node failed, and no canary was printed. The known-negative shows the same instrument
finds the canary when a test does render its env.
"""

from __future__ import annotations

import os
import re
import secrets
import subprocess
import sys
from pathlib import Path

import pytest

from quiet_env import QuietEnv, quiet_start

ROOT = Path(__file__).resolve().parents[1]

# Forces the first start, made with an env, whose stack holds a frame of FORCE_SITE (`path|text`: a file
# under FORCE_ROOT, at a line holding that text), and writes FORCE_MARK when it does. Sites are named by
# their source text, not a line number, so the same case reaches the same start before and after a wrap.
FORCE_PLUGIN = '''
import linecache, os, subprocess, sys

ROOT = os.path.realpath(os.environ["FORCE_ROOT"]) + os.sep
PATH, TEXT = os.environ["FORCE_SITE"].split("|", 1)
MARK = os.environ["FORCE_MARK"]
MISSING = "/nonexistent/apu-repo-helper-forced-start"
_EXECUTE_CHILD = subprocess.Popen._execute_child
_done = []


def _at_site():
    frame = sys._getframe(2)
    while frame is not None:
        path = os.path.realpath(frame.f_code.co_filename)
        if path == ROOT + PATH and TEXT in linecache.getline(path, frame.f_lineno):
            return True
        frame = frame.f_back
    return False


def _execute_child(self, args, executable, *rest):
    env = rest[4]
    if env is not None and not _done and _at_site():
        _done.append(1)
        open(MARK, "w").close()
        args, executable = [MISSING], MISSING
    return _EXECUTE_CHILD(self, args, executable, *rest)


subprocess.Popen._execute_child = _execute_child
'''

# (site the plugin forces, node it runs): every repo-helper family and direct start in the census's 8 files.
T_RUN, T_FETCH, T_CODEX = ('tests/test_run.py::test_refresh_picks_up_a_new_commit',
                            'tests/test_fetch.py::test_cli_second_fetch_reports_hit_and_time',
                            'tests/test_codex_harness.py::test_existing_agents_md_is_not_overwritten')
CASES = [
    ('tests/test_run.py|subprocess.run(["git", *cmd]', T_RUN),  # bare_repo
    ('tests/test_run.py|"git", "commit", "-qam"', T_RUN),  # was :283
    ('tests/test_run.py|"git", "push", "-q"', T_RUN),  # was :284
    ('tests/test_fetch.py|subprocess.run(["git", *args]', T_FETCH),  # git()
    ('tests/test_fetch.py|first = ', T_FETCH),  # was :172
    ('tests/test_fetch.py|second = ', T_FETCH),  # was :177
    ('tests/test_codex_harness.py|subprocess.run(["git", *cmd]', T_CODEX),  # bare_repo
    ('tests/client_deadline_fixture.py|proc = popen(*args, **kwargs)',
     'tests/test_codex_harness.py::test_max_seconds_stops_codex_and_everything_it_started'),
    ('tests/test_send.py|subprocess.run(["git", *cmd]', 'tests/test_send.py::SendFlow::test_send_builds_and_answers_offline'),
    ('tests/test_cloud_place_fakecloud.py|subprocess.run(["git", *cmd]',
     'tests/test_cloud_place_fakecloud.py::FakeCloudConformance::test_place_conformance'),
    ('tests/test_build_workspace.py|subprocess.run(["git", *cmd]',
     'tests/test_build_workspace.py::BuildWorkspace::test_materializes_repo_context_and_mcp'),
    ('tests/test_send_wiring.py|subprocess.run(["git", *cmd]',
     'tests/test_send_wiring.py::SendWiring::test_send_wires_two_repos_offline_and_the_answer_names_both'),
    ('tests/test_encoding.py|subprocess.run(args, cwd=ROOT', 'tests/test_encoding.py::test_invalid_utf8_cli'),
]


def _run(tmp_path: Path, site: str, node: str, root: Path = ROOT) -> tuple[bool, bool, bool]:
    """(forced, failed, shown) for `node` with its start at `site` forced to fail exec."""
    first, last = 'canary-first-' + secrets.token_hex(16), 'canary-last-' + secrets.token_hex(16)
    plugdir = tmp_path / 'plug'
    plugdir.mkdir(exist_ok=True)
    (plugdir / 'force_site_plugin.py').write_text(FORCE_PLUGIN)
    mark = tmp_path / 'forced'
    env = QuietEnv({k: v for k, v in os.environ.items() if k not in ('PYTEST_PLUGINS', 'PYTEST_ADDOPTS')})
    env.update(AAA_FAKE_CANARY_TOKEN=first, zzz_FAKE_CANARY_TOKEN=last, FORCE_ROOT=str(root), FORCE_SITE=site,
               FORCE_MARK=str(mark))
    env['PYTHONPATH'] = os.pathsep.join([str(plugdir)] + [p for p in [env.get('PYTHONPATH')] if p])
    with quiet_start():
        proc = subprocess.run(
            [sys.executable, '-m', 'pytest', '-p', 'force_site_plugin', '-p', 'no:cacheprovider', '-vv', '-l',
             '--tb=long', '--basetemp', str(tmp_path / 'bt'), node],
            cwd=ROOT, env=env, stdin=subprocess.DEVNULL, capture_output=True, text=True, timeout=600)
    output = proc.stdout + proc.stderr
    failed = proc.returncode == 1 and re.search(r'(?<![0-9])1 (failed|error)\b', proc.stdout) is not None
    shown = first in output or last in output
    del proc, output
    return mark.exists(), failed, shown


@pytest.mark.parametrize('site,node', CASES, ids=[f'{site.split("|")[0]}-{i}' for i, (site, _) in enumerate(CASES)])
def test_a_failed_repo_helper_start_does_not_print_the_env(tmp_path, site, node):
    forced, failed, shown = _run(tmp_path, site, node)
    assert forced, f'the plugin never reached {site}, so this measures nothing'
    assert failed, 'the forced start did not fail the node, so this measures nothing'
    assert not shown, f'a failed start at {site} printed the environment'


def test_known_negative_the_instrument_finds_an_env_a_test_does_render(tmp_path):
    standin = tmp_path / 'standin' / 'test_standin.py'
    standin.parent.mkdir()
    standin.write_text('import os, subprocess\n\n'
                       'def test_x():\n'
                       '    env = dict(os.environ)\n'
                       "    subprocess.run(['true'], env=env, check=True)\n")
    forced, failed, shown = _run(tmp_path, "test_standin.py|subprocess.run(['true']", str(standin), root=standin.parent)
    assert forced and failed and shown, 'the instrument missed an env the stand-in renders'
