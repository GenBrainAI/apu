#!/usr/bin/env python3
"""Two installed APU cores and bundled APUQ; trusted fixtures, zero model calls."""
import argparse
from collections import Counter
import hashlib
import importlib.metadata
import json
import os
from pathlib import Path
import re
import secrets
import socket
import sqlite3
import subprocess
import sys
import sysconfig
import tempfile
import time
import urllib.error
import urllib.request


# Names the fixture environment may carry. __CF_USER_TEXT_ENCODING is added by macOS to every process.
FIXTURE_ENV_ALLOWED = frozenset({'PATH', 'HOME', 'LANG', 'APU_HOME', 'TMPDIR', 'SYSTEMROOT', '__CF_USER_TEXT_ENCODING'})


def leaked_names(names):
    return sorted(set(names) - FIXTURE_ENV_ALLOWED)


def installed_pin(unverified=False):
    """Refuse, before any goal exists, an installed APUQ that is not the commit APU pins."""
    site = sorted({sysconfig.get_paths()[k] for k in ('purelib', 'platlib')})
    # Site-packages only: a checkout's stale apu.egg-info from `pip install .` can carry another pin.
    found = {name: list(importlib.metadata.distributions(name=name, path=site)) for name in ('apu', 'apuq')}
    assert all(len(d) == 1 for d in found.values()), f'apu and apuq must each be installed once in {site}'
    apu, apuq = found['apu'][0], found['apuq'][0]
    pin = [r for r in apu.requires or [] if r.startswith('apuq[http] @ git+')]
    match = re.search(r'@([0-9a-f]{40})$', pin[0]) if len(pin) == 1 else None
    assert match, apu.requires
    direct = json.loads(apuq.read_text('direct_url.json') or '{}')
    installed = direct.get('vcs_info', {}).get('commit_id')
    if installed is None and unverified:
        return pin[0], {'verified': False, 'pinned': match.group(1), 'installed_commit': None,
                        'note': 'APUQ was not installed from a git link; its bytes are not shown to be the pin'}
    assert installed == match.group(1), (f'refused: apu pins apuq@{match.group(1)} but apuq@{installed} is installed'
                                         + ('' if installed else '; use --unverified-apuq-provenance for a local wheel'))
    return pin[0], {'verified': True, 'pinned': match.group(1), 'installed_commit': installed}


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--install', type=Path, metavar='VENV',
                        help='Create a new venv and pip install this APU checkout with its pinned APUQ')
    parser.add_argument('--require-refusal-records', action='store_true',
                        help='Require persisted audit schema and verify SQLite/HTTP refusal readback')
    parser.add_argument('--unverified-apuq-provenance', action='store_true',
                        help='Run with an APUQ not installed from a git link (e.g. a local wheel); the report says unverified')
    args = parser.parse_args()
    source = Path(__file__).resolve().parents[2]
    if args.install:
        destination = args.install.absolute()
        if destination.exists():
            parser.error('installation destination must not exist')
        subprocess.run([sys.executable, '-m', 'venv', str(destination)], check=True)
        python = destination / ('Scripts/python.exe' if os.name == 'nt' else 'bin/python')
        subprocess.run([str(python), '-m', 'pip', 'install', str(source)], check=True, stdout=sys.stderr)  # launch: the installed venv's Python running pip
        subprocess.run([str(python), str(Path(__file__).resolve()),  # launch: the installed venv's Python rerunning this script
            *(['--require-refusal-records'] if args.require_refusal_records else []),
            *(['--unverified-apuq-provenance'] if args.unverified_apuq_provenance else [])], cwd=destination, check=True)
        return
    assert __debug__, 'run without -O'
    pin, provenance = installed_pin(args.unverified_apuq_provenance)
    processes, streams = [], []
    tokens = {name: secrets.token_urlsafe(48) for name in ('owner', 'verifier', 'w/1', 'w/2', 'outsider')}
    with tempfile.TemporaryDirectory(prefix='g032-installed-') as temporary:
        root = Path(temporary)
        def private(path, value):
            fd = os.open(path, os.O_CREAT | os.O_EXCL | os.O_WRONLY, 0o600)
            with os.fdopen(fd, 'w') as stream:
                stream.write(value)
        for name, token in tokens.items():
            private(root/(name.replace('/', '-')+'.token'), token)
        private(root/'tokens.json', json.dumps({'version': 1, 'identities': {
            name: hashlib.sha256(token.encode()).hexdigest() for name, token in tokens.items()}}))
        # Fixture processes get a minimal environment, never the operator's HOME, login or credentials
        # (RS-0001): PATH to find tools, a private HOME, a fixed locale, and nothing else from this session.
        fixture_home = root/'home'; fixture_home.mkdir(mode=0o700)
        env = {'PATH': os.environ.get('PATH', os.defpath), 'HOME': str(fixture_home), 'LANG': 'C.UTF-8'}
        if os.name == 'nt':
            env['SYSTEMROOT'] = os.environ.get('SYSTEMROOT', r'C:\Windows')
        def launch(argv, name, extra=None):
            stream = (root/(name+'.log')).open('w+')
            streams.append(stream)
            process = subprocess.Popen(argv, cwd=root, env={**env, **(extra or {})},  # launch: the apu commands this scenario builds for launch()
                                       stdout=stream, stderr=subprocess.STDOUT)
            processes.append(process)
            return process, stream
        with socket.socket() as sock:
            sock.bind(('127.0.0.1', 0))
            port = sock.getsockname()[1]
        base = f'http://127.0.0.1:{port}'
        def api(method, path, actor='owner', body=None, expected=200):
            request = urllib.request.Request(base+path, method=method,
                headers={'Authorization': 'Bearer '+tokens[actor], 'Content-Type': 'application/json'},
                data=None if body is None else json.dumps(body).encode())
            try:
                response = urllib.request.urlopen(request, timeout=10)
            except urllib.error.HTTPError as error:
                response = error
            with response:
                value = json.load(response)
                diagnostic_ok = bool(response.status == expected)
                assert diagnostic_ok, 'diagnostic check failed: tests/integration/g032_installed_joint.py:105'
            return value
        def snapshot():
            with sqlite3.connect(f'file:{root / "queue.db"}?mode=ro', uri=True) as db:
                db.row_factory = sqlite3.Row
                return {table: [dict(row) for row in db.execute('SELECT * FROM '+table+' ORDER BY '+order)]
                        for table, order in (('goals', 'queue,id'), ('log', 'seq'))}
        try:
            server, _ = launch([sys.executable, '-m', 'apuq', 'serve', '--db', str(root/'queue.db'),
                '--tokens', str(root/'tokens.json'), '--host', '127.0.0.1', '--port', str(port)], 'server')
            deadline = time.monotonic()+30
            while True:
                assert server.poll() is None, 'server exited before readiness'
                try:
                    if api('GET', '/whoami')['identity'] == 'owner': break
                except (OSError, urllib.error.URLError): pass
                assert time.monotonic() < deadline, 'readiness timeout'
                time.sleep(.05)
            api('POST', '/queues', body={'name': 'joint', 'apu_type': 'w'}, expected=201)
            if args.require_refusal_records:
                with sqlite3.connect(f'file:{root / "queue.db"}?mode=ro', uri=True) as db:
                    assert db.execute("SELECT name FROM sqlite_master WHERE type='table' AND name='refusals'").fetchone(), 'required refusal records unavailable in installed APUQ'
            api('POST', '/queues/joint/grants', body={'principal': 'verifier', 'right': 'verify'}, expected=201)
            refs = []
            for core in (1, 2):
                refs.append(api('POST', '/queues/joint/goals', body={'goal': f'offline-{core}',
                    'assignee': f'w/{core}', 'verifier': 'verifier', 'size': 'S',
                    'acceptance': [{'check': 'fixture response stored'},
                        {'check': 'duplicate close refused', 'known_negative': True}]}, expected=201)['ref'])
            repo = root/'fixture'
            subprocess.run(['git', 'init', '-q', str(repo)], check=True)
            (repo/'README').write_text('Trusted offline fixture\n')
            subprocess.run(['git', '-C', str(repo), 'add', 'README'], check=True)
            subprocess.run(['git', '-C', str(repo), '-c', 'user.name=Fixture', '-c',
                'user.email=fixture@example.invalid', 'commit', '-qm', 'fixture'], check=True)
            spec = root/'agent.json'
            spec.write_text(json.dumps({'name': 'joint', 'model': {'provider': 'anthropic', 'id': 'fixture'},
                'harness': {'name': 'claude-code'}, 'repos': [{'url': repo.as_uri(), 'path': 'fixture'}]}))
            binaries = root/'bin'; binaries.mkdir()
            fake = binaries/'claude'
            seen_env = root/'fake-claude-env.jsonl'
            fake.write_text(f'#!{sys.executable}\nimport json,os,sys\n'
                f'open({str(seen_env)!r},"a").write(json.dumps({{"names":sorted(os.environ),"home":os.environ.get("HOME")}})+"\\n")\n'
                'print(json.dumps({"result":sys.stdin.read()}))\n')
            fake.chmod(0o700)
            def worker(actor):
                return launch([sys.executable, '-m', 'apu', 'work', str(spec), '--queue', base+'/queues/joint',
                    '--token-file', str(root/(actor.replace('/', '-')+'.token')), '--legacy-goals',
                    '--max-tasks', '1', '--idle-timeout', '2', '--poll-interval', '.1'], actor.replace('/', '-'),
                    {'PATH': str(binaries)+os.pathsep+env.get('PATH', ''),
                     'APU_HOME': str(root/('home-'+actor.replace('/', '-'))), 'TMPDIR': str(root)})
            before = snapshot()
            missing = api('POST', '/queues/joint/claim', 'outsider', expected=403)
            assert missing['missing_grant'] == {'right': 'run', 'queue': 'joint', 'principal': 'outsider'}
            denied, log = worker('outsider')
            assert denied.wait(timeout=30) != 0
            log.flush(); log.seek(0)
            assert 'missing grant: run on joint for outsider' in log.read()
            assert snapshot() == before, 'denied core changed store'
            workers = [worker('w/1'), worker('w/2')]
            for process, _ in workers:
                assert process.wait(timeout=30) == 0, 'fixture core failed'
            # The fake claude saw only the minimal fixture environment: nothing else from this session
            # (a canary set by the caller, if any, never arrives) and never the operator's HOME.
            seen = [json.loads(line) for line in seen_env.read_text().splitlines()]
            assert len(seen) >= 2, 'fake claude did not run for both cores'
            extra_names = leaked_names(n for record in seen for n in record['names'])
            assert not extra_names, f'fixture environment carries session variables: {extra_names}'
            assert all(record['home'] == str(fixture_home) for record in seen), 'fixture saw a HOME other than its own'
            fixture_env = sorted({n for record in seen for n in record['names']})
            self_refusals = []
            for core, ref in enumerate(refs, 1):
                goal = api('GET', '/goals/'+ref)
                assert goal['state'] == 'testing' and goal['worker'] == f'w/{core}'
                assert f'offline-{core}' in json.dumps(goal['evidence'])
                self_refusals.append(api('POST', '/goals/'+ref+'/transition', f'w/{core}',
                                        {'action': 'pass'}, expected=403))
                api('POST', '/goals/'+ref+'/transition', 'verifier',
                    {'action': 'pass', 'note': 'Offline fixture result read back by separate verifier identity'})
            before = snapshot()
            duplicate = api('POST', '/goals/'+refs[0]+'/transition', 'verifier', {'action': 'pass'}, expected=409)
            diagnostic_ok = bool(duplicate['error'] == 'StateRefused')
            assert diagnostic_ok, 'diagnostic check failed: tests/integration/g032_installed_joint.py:187'
            diagnostic_ok = bool(snapshot() == before)
            assert diagnostic_ok, 'diagnostic check failed: tests/integration/g032_installed_joint.py:188'
            reader = api('GET', '/queues/joint/goals')['goals']
            store = snapshot()
            assert len(reader) == len(store['goals']) == 2
            for row, wire in zip(store['goals'], sorted(reader, key=lambda g: g['id'])):
                assert row['state'] == wire['state'] == 'done'
                assert json.loads(row['evidence']) == wire['evidence']
                events = api('GET', '/goals/'+wire['ref']+'/log')['log']
                durable = [e for e in store['log'] if e['goal_id'] == row['id']]
                assert [e['event'] for e in events] == [e['event'] for e in durable]
                assert Counter(e['event'] for e in durable)['claim'] == 1
                assert Counter(e['event'] for e in durable)['evidence'] == 1
            persisted_refusals = None
            if args.require_refusal_records:
                with sqlite3.connect(f'file:{root / "queue.db"}?mode=ro', uri=True) as db:
                    db.row_factory = sqlite3.Row
                    persisted_refusals = [dict(row) for row in db.execute('SELECT * FROM refusals ORDER BY seq')]
                diagnostic_ok = bool(len(persisted_refusals) == 5)
                assert diagnostic_ok, 'diagnostic check failed: tests/integration/g032_installed_joint.py:205'
                assert all(set(row) == {'seq', 'at', 'identity', 'queue', 'op', 'code', 'reason'}
                           and row['queue'] == 'joint' for row in persisted_refusals)
                assert Counter((r['identity'], r['op'], r['code'], r['reason']) for r in persisted_refusals) == Counter({
                    ('outsider', 'claim', 403, 'missing_grant'): 2,
                    ('w/1', 'verify', 403, 'wrong_role'): 1,
                    ('w/2', 'verify', 403, 'wrong_role'): 1,
                    ('verifier', 'verify', 409, 'wrong_state'): 1})
                assert api('GET', '/queues/joint/refusals')['refusals'] == persisted_refusals
            report = {'result': 'pass', 'persisted_refusals': persisted_refusals, 'model_calls': 0, 'apuq_requirement': pin,
                'fixture_env_names': fixture_env,
                'apuq_provenance': provenance,
                'reader_path': 'GET /queues/joint/goals -> SQLite goals; GET /goals/{ref}/log -> SQLite log',
                'queue_store': store, 'refusals': {'missing_grant': missing, 'self_pass': self_refusals, 'duplicate_close': duplicate},
                'error_record_policy': ('SQLite refusals compared with owner HTTP reader' if args.require_refusal_records else
                    'Persisted refusal readback not requested; HTTP refusals and success log only'),
                'scope': 'legacy goals with trusted fixture executable; no rolling/model/CSO acceptance'}
        finally:
            for process in processes:
                if process.poll() is None:
                    process.terminate()
                    try: process.wait(timeout=5)
                    except subprocess.TimeoutExpired: process.kill(); process.wait(timeout=5)
            for stream in streams:
                stream.flush(); stream.seek(0)
                text = stream.read(); stream.close()
                diagnostic_ok = bool(not any(token in text for token in tokens.values()))
                assert diagnostic_ok, 'diagnostic check failed: tests/integration/g032_installed_joint.py:235'
        output = json.dumps(report, sort_keys=True)
        diagnostic_ok = bool(not any(token in output for token in tokens.values()))
        assert diagnostic_ok, 'diagnostic check failed: tests/integration/g032_installed_joint.py:237'
        print(output)


if __name__ == '__main__':
    main()
