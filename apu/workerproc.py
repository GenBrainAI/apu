"""One local worker. argv contains identity and configuration references only."""
from __future__ import annotations

import argparse
import os
from pathlib import Path
import signal

from apuq.cli import client, local, secrets
from apuq.cli.out import CliError, emit
from apu.work import QueueClient, WorkError, idle_timeout, work
from apu.workercred import read_credential


def main(argv=None):
    parser = argparse.ArgumentParser()
    parser.add_argument('--queue', required=True)
    parser.add_argument('--identity', required=True)
    parser.add_argument('--agent', required=True)
    parser.add_argument('--credential-fd', required=True, type=int)
    parser.add_argument('--idle-timeout', type=idle_timeout, default=None)
    args = parser.parse_args(argv)
    fd = None
    record = None
    code = 1
    stopping = False
    last_error = None

    def stop(_number, _frame):
        nonlocal stopping
        stopping = True
        signal.signal(signal.SIGTERM, signal.SIG_IGN)
        signal.signal(signal.SIGINT, signal.SIG_IGN)
        raise KeyboardInterrupt

    signal.signal(signal.SIGTERM, stop)
    signal.signal(signal.SIGINT, stop)
    try:
        credential = read_credential(args.credential_fd)
        from apu.workers import agent_file, _queue_path
        agent, spec = agent_file(args.agent)
        directory = local.worker_dir(args.queue, create=True)
        fd = local.take_lock(directory / (args.identity + '.lock'), args.identity)
        record = dict(identity=args.identity, queue=args.queue, pid=os.getpid(),
                      started_at=local.process_start(os.getpid()), state='starting', last_error=None, exit_code=None)
        local.write_presence(args.queue, args.identity, record)
        args.client = QueueClient(client.resolve_target() + _queue_path(args.queue),
                                  token=credential)
        args.queue = args.client.origin + args.client.queue_path
        args.token_file = None
        args.legacy_goals = False
        args.max_tasks = 0
        args.poll_interval = .2
        args.heartbeat_interval = 30
        args.task_timeout = 300
        args.harness = None
        record['state'] = 'running'
        local.write_presence(record['queue'], args.identity, record)
        code = work(spec, agent.parent, args)
    except KeyboardInterrupt:
        code = 130
        last_error = dict(reason_code='stopped', message='worker stopped', retry_after=None)
    except CliError as exc:
        emit(exc, 'apu')
        code = exc.code
    except WorkError as exc:
        from apu.failure import retry_after, local_message
        from apu.work import _release_reason
        reason = _release_reason(exc)[1]  # the reason_code the release carried
        reset = retry_after(exc)
        # The child's bounded local excerpt when it sent one (ExecutionRefused.local), else this error's own text.
        excerpt = getattr(exc, 'local', None)
        message = local_message(excerpt if isinstance(excerpt, str) and excerpt else exc)
        last_error = dict(reason_code=reason, message=message, retry_after=reset)
        code = 130 if reason == 'stopped' else 6 if reason == 'limit' else 1
        because = message
        if reason == 'limit':
            because += '; retry_after=' + (reset or 'unknown') + '; run this after then'
        emit(CliError(code, 'the worker did not answer its goal', because,
                      ('worker', 'start', '--queue', record['queue'] if record else args.queue)), 'apu')
    finally:
        if record is not None:
            record.update(state='stopped' if code in (0, 130) else 'failed', exit_code=code,
                          last_error=None if code == 0 else (last_error or
                          dict(reason_code='stopped' if stopping else 'harness_error',
                               message='worker stopped' if stopping else 'worker execution failed', retry_after=None)))
            try:
                local.write_presence(record['queue'], args.identity, record)
            finally:
                if fd is not None:
                    os.close(fd)
        elif fd is not None:
            os.close(fd)
    return code


if __name__ == '__main__':
    raise SystemExit(main())
