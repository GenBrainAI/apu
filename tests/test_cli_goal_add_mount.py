"""T3 through APU's mounted CLI, with persisted source and unchanged-store controls."""
import json
import os
from pathlib import Path
import socket
import sqlite3
import subprocess
import sys

import apuq
import pytest

from daemon_teardown import stop_server
from quiet_env import QuietEnv, quiet, quiet_start

pytestmark = pytest.mark.skipif(sys.platform == 'win32', reason='owner socket requires POSIX')


def _run(env, *args):
    with quiet_start():
        return quiet(subprocess.run([sys.executable, '-m', 'apu', *args], env=env,
                                   capture_output=True, text=True, timeout=60,
                                   stdin=subprocess.DEVNULL))


def test_goal_add_mount_and_atomic_refusal(tmp_path):
    env = QuietEnv({key: os.environ[key] for key in ('PATH', 'LANG', 'LC_ALL', 'TMPDIR')
                    if key in os.environ})
    env.update(HOME=str(tmp_path), APUQ_HOME=str(tmp_path / 'apuq'),
               APU_TOKEN_FILE=str(tmp_path / 'owner.tok'),
               PYTHONPATH=os.pathsep.join((str(Path(__file__).resolve().parents[1]),
                                          str(Path(apuq.__file__).resolve().parent.parent))))
    help_result = _run(env, 'goal', 'add', '--help')
    assert help_result.returncode == 0, 'APU does not mount goal add'
    with socket.socket() as sock:
        sock.bind(('127.0.0.1', 0))
        port = sock.getsockname()[1]
    try:
        started = _run(env, 'server', 'start', '--detach', '--port', str(port))
        assert started.returncode == 0, 'queue server failed to start'
        created = _run(env, 'queue', 'create', 'stocks')
        assert created.returncode == 0, 'queue setup failed'
        checks = tmp_path / 'checks.yaml'
        checks.write_text('- check: positive\n- check: negative\n  known_negative: true\n')
        data = tmp_path / 'rows.csv'
        rows = [{'ticker': f'T{i}', 'name': f'Name{i}'} for i in range(5)]
        data.write_text('ticker,name\n' + ''.join(f'{r["ticker"]},{r["name"]}\n' for r in rows))
        args = ('goal', 'add', 'stocks', '--from', str(data), '--template',
                'Summarize {ticker} ({name})', '--acceptance', str(checks))
        result = _run(env, *args)
        expected = [f'stocks:{i+1}\tSummarize T{i} (Name{i})' for i in range(5)]
        added = result.returncode == 0 and result.stdout.splitlines() == expected
        assert added, 'APU goal add did not return the five refs and filled text'
        count_ok = 'added 5 goals to stocks' in result.stderr
        assert count_ok, 'APU goal add omitted its count'
        database = tmp_path / 'apuq' / 'local' / 'apuq.db'

        def stored():
            with sqlite3.connect(f'file:{database}?mode=ro', uri=True) as conn:
                return conn.execute('SELECT id,goal,source FROM goals WHERE queue="stocks" ORDER BY id').fetchall()

        before = stored()
        correct = [(r[0], r[1]) for r in before] == [
            (i+1, f'Summarize T{i} (Name{i})') for i in range(5)]
        sources_ok = [list(json.loads(r[2]).items()) for r in before] == [list(r.items()) for r in rows]
        assert correct and sources_ok, 'reader store differs from CLI text or ordered source rows'
        listed = _run(env, 'goal', 'list', 'stocks', '--state', 'todo', '-q')
        listed_ok = listed.returncode == 0 and listed.stdout.splitlines() == [f'stocks:{i+1}' for i in range(5)]
        assert listed_ok, 'APU goal list differs from persisted goals'
        invalid_state = _run(env, 'goal', 'list', 'stocks', '--state', 'bogus')
        state_refused = invalid_state.returncode == 2 and 'bogus' in invalid_state.stderr
        assert state_refused, 'APU goal list did not refuse an invalid state'
        data.write_text('ticker,name\nT5,Five\n,Six\n')
        refused = _run(env, *args)
        correct_refusal = refused.returncode == 2 and 'ticker' in refused.stderr and 'row 2' in refused.stderr
        assert correct_refusal, 'invalid row did not produce the required diagnostic'
        unchanged = stored() == before
        assert unchanged, 'invalid batch changed the reader store'
    finally:
        stop_server(lambda *a: _run(env, *a), tmp_path)
