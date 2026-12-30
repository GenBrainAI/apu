"""T7/G07: real CLI parity against a private fixture server and exact handler identity."""
import argparse
import os
from pathlib import Path
import re
import socket
import subprocess
import sys
import unittest

if sys.platform == "win32":
    raise unittest.SkipTest("POSIX only: APUQ CLI imports grp")

import pytest

from apu.cli import main
from apuq.cli import tree
from daemon_teardown import stop_server
from quiet_env import QuietEnv, quiet, quiet_start

CASES = [('add', None), ('watch', 'Q-T6'), ('result', 'Q-T7'), ('export', 'Q-T7')]


@pytest.fixture(autouse=True)
def isolated_home(tmp_path, monkeypatch):
    # Applies before missing-handler skips as well as in-process parser tests.
    for name, path in [('HOME', tmp_path), ('APUQ_HOME', tmp_path / 'apuq'),
                       ('APU_TOKEN_FILE', tmp_path / 'owner.tok')]:
        monkeypatch.setenv(name, str(path))


def command_for(verb, waiting):
    rows = [c for c in tree.COMMANDS if c.noun == 'goal' and c.verb == verb and c.phase <= tree.PHASE]
    if not rows:
        assert waiting, 'goal add must exist in the pinned APUQ'
        pytest.skip(f'waiting on {waiting}: goal {verb} handler absent from pinned APUQ')
    assert len(rows) == 1
    return rows[0]


def run_cli(env, *args):
    with quiet_start():
        return quiet(subprocess.run([sys.executable, '-m', 'apu', *args], env=env,
                                    capture_output=True, text=True, timeout=60,
                                    stdin=subprocess.DEVNULL))


@pytest.fixture
def fixture_server(tmp_path):
    env = QuietEnv(PATH=str(Path(sys.executable).parent) + ':' + os.defpath,
                   LANG='C.UTF-8', HOME=str(tmp_path), APUQ_HOME=str(tmp_path / 'apuq'),
                   APU_TOKEN_FILE=str(tmp_path / 'owner.tok'), TMPDIR=str(tmp_path))
    with socket.socket() as sock:
        sock.bind(('127.0.0.1', 0))
        port = sock.getsockname()[1]
    started = run_cli(env, 'server', 'start', '--detach', '--port', str(port))
    if started.returncode == 4 and 'because: / is owned by another user' in started.stderr:
        pytest.fail('private fixture server refused: because: / is owned by another user')
    assert started.returncode == 0, 'private fixture server must start'
    try:
        for queue, protocol in [('q', 'goals'), ('notes', 'conversation')]:
            created = run_cli(env, 'queue', 'create', queue, '--protocol', protocol)
            assert created.returncode == 0, 'fixture queue must be created'
        checks = tmp_path / 'checks.yaml'
        checks.write_text('- check: answer exists\n- check: empty answer refused\n  known_negative: true\n')
        csv = tmp_path / 'goals.csv'
        csv.write_text('name\nfixture\n')
        # Real core transitions create a stable answered goal for future Q-T6/T7
        # handlers. No fake handler, dispatch or HTTP response is used here.
        from apuq import APUQ, SQLiteStore
        core = APUQ(SQLiteStore(str(tmp_path / 'apuq' / 'local' / 'apuq.db')))
        owner = core.queue('q').owner
        goal = core.add_goal(owner, 'q', 'fixture seed', acceptance=[{'check': 'answer exists'},
            {'check': 'empty answer refused', 'known_negative': True}])
        claimed = core.claim(owner, goal.ref)
        core.evidence(owner, goal.ref, {'answer': 'fixture answer'},
                      claim_generation=claimed.claim_generation)
        yield env, checks, csv, goal.ref
    finally:
        stop_server(lambda *a: run_cli(env, *a), tmp_path)


def same_result(full, short, expected):
    assert full.returncode == short.returncode == expected, 'full and short exit codes must match expected'
    # Add creates distinct IDs on the same server; normalize only that stdout field.
    normalize = lambda text: re.sub(r'\bq:\d+\b', 'q:N', text)
    stdout_equal = normalize(full.stdout) == normalize(short.stdout)
    assert stdout_equal is True, 'full and short stdout must match'
    stderr_equal = full.stderr == short.stderr
    assert stderr_equal is True, 'full and short stderr must match byte for byte'


@pytest.mark.parametrize('scenario,expected', [('success', 0), ('missing', 3),
                                               ('conversation', 2), ('template', 2)])
@pytest.mark.parametrize('quiet_flag', [False, True])
def test_add_real_cli_parity(fixture_server, scenario, expected, quiet_flag):
    env, checks, csv, _ = fixture_server
    queue = {'missing': 'missing', 'conversation': 'notes'}.get(scenario, 'q')
    args = [queue, 'fixture goal', '--acceptance', str(checks)]
    if scenario == 'template':
        args = [queue, '--from', str(csv), '--template', '{absent}', '--acceptance', str(checks)]
    if quiet_flag:
        args.append('-q')
    before = run_cli(env, 'goal', 'list', 'q', '-q')
    full = run_cli(env, 'goal', 'add', *args)
    short = run_cli(env, 'add', *args)
    same_result(full, short, expected)
    after = run_cli(env, 'goal', 'list', 'q', '-q')
    assert before.returncode == after.returncode == 0, 'fixture queue must remain readable'
    if scenario == 'success':
        distinct_receipts = bool(full.stdout) and full.stdout != short.stdout
        assert distinct_receipts is True, 'known-negative detects distinct created IDs'
        two_goals_added = len(after.stdout.splitlines()) == len(before.stdout.splitlines()) + 2
        assert two_goals_added is True, 'both forms must create a goal'
    else:
        no_receipts = not full.stdout and not short.stdout
        assert no_receipts is True, 'refusal must produce no receipt'
        queue_unchanged = before.stdout == after.stdout
        assert queue_unchanged is True, 'known-negative: refusal must not add goals'
        reason = {'missing': 'no queue named missing', 'conversation': 'conversation', 'template': 'template'}[scenario]
        names_reason = reason in full.stderr
        assert names_reason is True, 'refusal must identify the intended input error'


@pytest.mark.parametrize('verb,waiting', CASES[1:])
def test_read_alias_real_cli_parity(verb, waiting, request):
    command_for(verb, waiting)
    # Resolve the server only after a missing-handler skip, with isolation already active.
    env, _, _, ref = request.getfixturevalue('fixture_server')
    args = [ref] if verb == 'result' else ['q']
    if verb == 'watch':
        args.append('--until-done')
    full = run_cli(env, 'goal', verb, *args)
    short = run_cli(env, verb, *args)
    same_result(full, short, 0)
    has_output = bool(full.stdout)
    assert has_output is True, 'answered fixture must produce successful output'


@pytest.mark.parametrize('verb,waiting', CASES)
def test_alias_same_handler(verb, waiting, monkeypatch, tmp_path):
    command = command_for(verb, waiting)
    reached = []
    # Observe parser routing only; real APUQ rows and argument builders remain intact.
    monkeypatch.setattr(tree, 'dispatch', lambda args: reached.append(args._command) or 0)
    args = ['q:1'] if verb == 'result' else ['q']
    if verb == 'add':
        args += ['fixture goal', '--acceptance', str(tmp_path / 'checks.yaml')]
    assert main(['goal', verb, *args]) == 0
    assert main([verb, *args]) == 0
    assert reached[0] is reached[1] is command
    assert reached[0].handler is command.handler


@pytest.mark.parametrize('verb,waiting', CASES)
def test_alias_usage_names_both_forms(verb, waiting, capsys):
    command_for(verb, waiting)
    for prefix in (['goal', verb], [verb]):
        with pytest.raises(SystemExit) as exc:
            main([*prefix, '--help'])
        assert exc.value.code == 0
        # Help is purpose first, then the USAGE paragraph (APUQ help layout, T8/G04).
        paragraphs = capsys.readouterr().out.split('\n\n')
        usage = next((p for p in paragraphs if p.lower().startswith('usage:')), '')
        assert f'apu goal {verb}' in usage
        assert f'apu {verb}' in usage


def test_goal_noun_without_verbs_does_not_crash(monkeypatch, capsys):
    # Defensive parser-shape control only; no substitute Q-T6/T7 handlers.
    monkeypatch.setattr(tree, 'mount', lambda sub, prog: sub.add_parser('goal'))
    with pytest.raises(SystemExit) as exc:
        main(['goal', '--help'])
    assert exc.value.code == 0
    assert 'apu goal' in capsys.readouterr().out


def test_alias_usage_preserves_literal_percent(monkeypatch, capsys):
    mount = tree.mount
    def with_percent(sub, prog):
        mount(sub, prog)
        goal = sub.choices['goal']
        verbs = next(a for a in goal._actions if isinstance(a, argparse._SubParsersAction))
        # The shortcut is its own parser on the same command row (tree.mount), so both get the flag.
        for parser in (verbs.choices['add'], sub.choices['add']):
            parser.add_argument('--percent-control', metavar='VALUE%')
    monkeypatch.setattr(tree, 'mount', with_percent)
    for prefix in (['goal', 'add'], ['add']):
        with pytest.raises(SystemExit) as exc:
            main([*prefix, '--help'])
        assert exc.value.code == 0
        output = capsys.readouterr().out
        percent_preserved = 'VALUE%' in output and 'VALUE%%' not in output
        assert percent_preserved is True, 'usage must preserve one literal percent'
