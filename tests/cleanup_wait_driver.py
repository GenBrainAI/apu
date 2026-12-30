"""Test-only real CLI driver: expose the cleanup wait, never time a second SIGINT.

Run only inside the required PID namespace. The Popen subclass still starts and
owns real children. A watchdog bounds a missing test signal; it is not success.
"""
import os
import subprocess
import sys
import time
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from apu import cli, harness

WATCHDOG = 120


def until(predicate, stop=None):
    deadline = time.monotonic() + WATCHDOG
    while True:
        if stop is not None and stop.exists():
            os._exit(0)  # cooperative exit of this driver itself; never signal a PID
        if predicate():
            return
        if time.monotonic() >= deadline:
            raise AssertionError('cleanup handshake watchdog expired')
        time.sleep(.01)


def main():
    root, spec = map(Path, sys.argv[1:])
    real_popen = subprocess.Popen
    real_stop = harness._stop_group
    real_wait_unreaped = harness._wait_unreaped

    def hold_grace():
        try:
            (root / 'grace-entered').write_text('ready')
            until(lambda: False, root / 'fixture-stop')  # the second SIGINT must interrupt this actual call
        except KeyboardInterrupt:
            (root / 'grace-interrupted').write_text('observed')
            raise

    class ObservedOutput:
        def __init__(self, stream, pid):
            self.stream, self.pid = stream, pid

        def __getattr__(self, name):
            return getattr(self.stream, name)

        def read(self, size=-1):
            if size == 1:
                # Called from inside supervise's try/finally, not from Popen's
                # constructor: the first interrupt must not race that boundary.
                (root / 'input-wait-entered').write_text(str(self.pid))
            return self.stream.read(size)

    class ObservedPopen(real_popen):
        def __init__(self, *args, **kwargs):
            super().__init__(*args, **kwargs)
            if kwargs.get('start_new_session') and self.stdout is not None:
                self.stdout = ObservedOutput(self.stdout, self.pid)

    def observed_wait_unreaped(proc, timeout):
        if timeout == harness.CHILD_GRACE:  # _stop_group's grace wait, with or without os.waitid
            hold_grace()
        return real_wait_unreaped(proc, timeout)

    def stop_after_permission(proc):
        if (root / 'hold-cleanup').exists():
            (root / 'cleanup-pending').write_text('ready')
            until(lambda: (root / 'allow-cleanup').exists(), root / 'fixture-stop')
        return real_stop(proc)

    subprocess.Popen = ObservedPopen
    harness._stop_group = stop_after_permission
    harness._wait_unreaped = observed_wait_unreaped
    return cli.main(['run', str(spec), '--prompt', 'hi'])


if __name__ == '__main__':
    sys.exit(main())
