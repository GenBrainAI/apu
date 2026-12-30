"""Local worker lifecycle, using APUQ's credential store and presence format."""
from __future__ import annotations

import os
from pathlib import Path
import signal
import subprocess
import sys
import time
from urllib.parse import quote

from apuq.cli import client, local
from apuq.cli.out import CliError, NO, USAGE, NOT_FOUND, render
from apu.workercred import credential_pipe, worker_environment
from apu.harness import ChildStart


def mount(sub):
    from apuq.cli.tree import Command
    noun = sub.add_parser('worker', help='start, list and stop local workers')
    verbs = noun.add_subparsers(dest='worker_verb', required=True)
    for verb, handler in (('start', start), ('list', list_), ('stop', stop)):
        parser = verbs.add_parser(verb, help=handler.__doc__)
        parser.add_argument('--queue')
        if verb == 'start':
            from apu.work import idle_timeout
            parser.add_argument('--agent', default='./agent.yaml', metavar='FILE')
            parser.add_argument('--count', type=int, default=1)
            parser.add_argument('--detach', action='store_true')
            parser.add_argument('--idle-timeout', type=idle_timeout, default=None)
        elif verb == 'list':
            parser.add_argument('-q', '--quiet', action='store_true')
        else:
            parser.add_argument('names', nargs='*')
        parser.set_defaults(_command=Command('worker', verb, 'P0', handler, handler.__doc__, None), _prog='apu')


def agent_file(target):
    from apu.cli import _load
    from apu.schema import validate
    path = Path(target)
    if not path.is_file():
        hint = path.with_suffix('.yaml')
        raise CliError(NOT_FOUND, 'the agent file was not found',
                       'agent names resolve from P1; --agent takes a FILE in P0',
                       f'apu worker start --queue Q --agent ./{hint}')
    spec, code = _load(str(path))
    if code:
        raise CliError(USAGE, 'the agent file is invalid', 'the agent file could not be read as YAML')
    errors = validate(spec)
    if errors:
        raise CliError(USAGE, 'the agent file is invalid', ''.join(ch if ch.isprintable() else '?' for ch in '; '.join(map(str, errors))))
    return path.resolve(), spec


def _owner():
    from apuq.cli.queue import _owner as owner
    return owner()


def _queue_path(queue):
    from apuq.names import queue_problem
    if queue_problem(queue):
        raise CliError(USAGE, 'the queue name is invalid', 'queue must be a single safe path component')
    return '/queues/' + quote(queue, safe='')


def _issue(directory, owner, queue, identity, protocol):
    # Q-T4 owns issue/reissue, rollback on store failure, and home-bound token storage.
    rights = ('view', 'run', 'write') if protocol == 'conversation' else ('view', 'run')
    client.issue_worker(queue, identity, rights)


def _wait_started(queue, identity, proc, seconds=10):
    """Return once the worker runs, or has ended with its last record written; refuse any other end or a late start."""
    deadline = time.monotonic() + seconds
    while True:
        # Asked before the record is read: a worker writes its last record before it ends, so a record read after
        # its end is the last one. The other way round a worker that fails at once was reported as never started.
        ended = proc.poll() is not None
        record = local.read_presence(queue, identity)
        if (record and record['pid'] == proc.pid and ((record['state'] == 'running' and local.worker_running(queue, identity))
                     or (record['state'] in ('failed', 'stopped') and type(record.get('exit_code')) is int))):
            return
        if ended or time.monotonic() >= deadline:
            raise CliError(NO, 'the worker did not become running', identity)
        time.sleep(.05)


def start(args):
    """Start workers from an agent file."""
    from apu.work import WorkError, check_platform, SUPPORTED_PROTOCOLS
    if not args.queue:
        raise CliError(USAGE, 'the worker was not started', '--queue is required',
                       ('worker', 'start', '--queue', 'Q'))
    path = _queue_path(args.queue)
    if args.count < 1:
        raise CliError(USAGE, 'the worker was not started', '--count must be positive')
    agent, spec = agent_file(args.agent)
    try:
        check_platform()
    except WorkError as exc:
        raise CliError(USAGE, 'the worker was not started', str(exc)) from None
    directory, owner = _owner()
    protocol = client.call_owner(directory, path, token=owner).get('protocol')
    if protocol not in SUPPORTED_PROTOCOLS:
        raise CliError(USAGE, 'the worker was not started', f'queue protocol {protocol!r} is not supported')
    worker_dir = local.worker_dir(args.queue, create=True)
    children = []
    names = []
    try:
        with local.lifecycle(worker_dir):
            index = 1
            for _ in range(args.count):
                while True:
                    identity = f'{args.queue}-w{index}'
                    index += 1
                    record = local.read_presence(args.queue, identity)
                    # Losing a presence record does not release a live worker's lock.
                    if record is None and not os.path.lexists(worker_dir / (identity + '.lock')):
                        break
                    if not local.worker_running(args.queue, identity):
                        break
                _issue(directory, owner, args.queue, identity, protocol)
                fd = local.open_private_append(worker_dir / (identity + '.log')) if args.detach else None
                credential_fd = None
                try:
                    credential_fd = credential_pipe(identity)
                    argv = [sys.executable, '-m', 'apu.workerproc', '--queue', args.queue,
                            '--identity', identity, '--agent', str(agent), '--idle-timeout',
                            'none' if args.idle_timeout is None else str(args.idle_timeout),
                            '--credential-fd', str(credential_fd)]
                    owner_path = os.environ.get('APU_TOKEN_FILE')
                    if any((owner_path and owner_path in arg) or owner.reveal() in arg for arg in argv):
                        raise CliError(USAGE, 'the worker was not started',
                                       'its arguments contain an owner credential reference')
                    child_env = worker_environment(owner)
                    with ChildStart(argv, child_env):
                        proc = subprocess.Popen(argv, env=child_env, pass_fds=(credential_fd,),
                                                stdin=subprocess.DEVNULL, stdout=fd, stderr=fd, start_new_session=True)
                finally:
                    if credential_fd is not None:
                        os.close(credential_fd)
                    if fd is not None:
                        os.close(fd)
                children.append(proc)
                _wait_started(args.queue, identity, proc)
                names.append(identity)
        if args.detach:
            print('\n'.join(names))
            return 0
        codes = [proc.wait() for proc in children]
        # A stopped record confirms an intentional stop, rather than treating every 130 as success.
        for i, code in enumerate(codes):
            if code == 130:
                record = local.read_presence(args.queue, names[i])
                codes[i] = 0 if record and record['state'] == 'stopped' else 1
        return 6 if 6 in codes else int(any(c != 0 for c in codes))
    except KeyboardInterrupt:
        _stop_children(children)
        return 130
    except BaseException:
        _stop_children(children)
        raise


def _stop_children(children):
    for proc in children:
        if proc.poll() is None:
            proc.send_signal(signal.SIGTERM)  # held, unreaped Popen created by this parent; one pid only
    for proc in children:
        try:
            proc.wait(timeout=20)
        except subprocess.TimeoutExpired:
            raise CliError(NO, 'a worker has not stopped', 'cleanup exceeded 20 seconds') from None


def _records(queue=None):
    root = local.local_dir().parent / 'workers'
    queues = [queue] if queue else sorted(p.name for p in root.iterdir()) if root.exists() else []
    for name in queues:
        directory = local.worker_dir(name)
        if not directory.exists():
            continue
        for path in sorted(directory.glob('*.json')):
            record = local.read_presence(name, path.stem)
            if record is not None:
                yield record


def list_(args):
    """List local workers and their current goals."""
    rows = []
    records = list(_records(args.queue))
    goals = {}
    roles = {}
    if records:
        directory, owner = _owner()
        for queue in sorted({r['queue'] for r in records}):
            protocol = client.call_owner(directory, _queue_path(queue), token=owner).get('protocol')
            roles[queue] = 'worker+write' if protocol == 'conversation' else 'worker'
            reply = client.call_owner(directory, _queue_path(queue) + '/goals?state=in_progress', token=owner)
            for goal in reply.get('goals', []):
                goals[goal.get('worker')] = goal.get('ref')
    for record in records:
        running = local.worker_running(record['queue'], record['identity'])
        rows.append({'identity': record['identity'], 'queue': record['queue'],
                     'state': 'running' if running else record['state'] if record['state'] != 'running' else 'stopped',
                     'role': roles.get(record['queue'], 'worker'), 'goal': goals.get(record['identity'])})
    render(rows, ('identity', 'queue', 'state', 'role', 'goal'), 'ids' if args.quiet else 'table')
    return 0


def stop(args):
    """Stop recorded workers and wait for their locks to be released."""
    records = list(_records(args.queue))
    selected = [r for r in records if not args.names or r['identity'] in args.names]
    missing = set(args.names) - {r['identity'] for r in selected}
    if missing:
        raise CliError(NOT_FOUND, 'a worker was not found', ', '.join(sorted(missing)), ('worker', 'list'))
    for record in selected:
        local.signal_worker(record['queue'], record['identity'])
    deadline = time.monotonic() + 20
    while any(local.worker_running(r['queue'], r['identity']) for r in selected):
        if time.monotonic() >= deadline:
            raise CliError(NO, 'workers have not stopped', 'a worker still holds its lock after 20 seconds')
        time.sleep(.05)
    return 0
