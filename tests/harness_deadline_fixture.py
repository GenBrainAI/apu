"""Evidence-gated deadline on the real harness; all signal runs need a PID namespace.

The real product timeout callback remains responsible for ending the fixture. A
separate watchdog can only fail the test; its cleanup can never count as success.
"""
from contextlib import contextmanager
import json
import os
from pathlib import Path
import subprocess
import sys
import threading
from threading import Timer as WatchdogTimer
import time

WATCHDOG = float(os.environ.get('APU_DEADLINE_TEST_WATCHDOG', '120'))


def until(predicate, reason):
    end = time.monotonic() + WATCHDOG
    while not predicate():
        assert time.monotonic() < end, reason
        time.sleep(.01)


def validate_targets(ids, complete=False):
    valid = (type(ids) is list and all(type(pid) is int and pid > 1 for pid in ids)
             and len(set(ids)) == len(ids) and (not complete or len(ids) == 2))
    assert valid, 'invalid fixture process IDs'


def stub(root):
    bindir = root / 'bin'
    bindir.mkdir()
    path = bindir / 'claude'
    # Both processes keep stdout open indefinitely. Neither a finite fixture
    # lifetime nor output EOF can hide a missing group kill.
    path.write_text('#!' + sys.executable + '\n' +
                    'import json, os, time\nfrom pathlib import Path\n' +
                    'child = os.fork()\n' +
                    'if child:\n' +
                    f'    Path({str(root / "deadline-ready")!r}).write_text(json.dumps([os.getpid(), child]))\n' +
                    f'while not Path({str(root / "deadline-stop")!r}).exists():\n    time.sleep(.01)\n')
    path.chmod(0o755)
    return bindir


class Scene:
    def __init__(self, root):
        self.root, self.proc = root, None
        self.ids = []
        self.targets_lock = threading.Lock()
        self.deadline_fired = threading.Event()
        self.watchdog_fired = threading.Event()

    def stop_owned(self):
        # Never turn a numeric readiness record into signalling authority. The
        # fixture alone observes this private control path; even failure cleanup
        # cannot kill a process whose PID has been reused. The product callback
        # remains the only source of deadline signals in this test.
        if self.proc is not None:
            (self.root / 'deadline-stop').write_text('stop')
            if (self.root / 'hold-startup').exists():
                (self.root / 'allow-startup').write_text('cleanup')
            self.proc.wait(timeout=WATCHDOG)
            if self.proc.stdout is not None:
                self.proc.stdout.close()
        until(self.retire_gone, 'fixture exit request did not finish cleanup')

    def retire_gone(self):
        # Retire each observed exit immediately, not only when all have exited.
        # Readiness is consumed once; cleanup never reloads its historical IDs.
        with self.targets_lock:
            validate_targets(self.ids)
            self.ids = [pid for pid in self.ids if not self.gone(pid)]
            return not self.ids

    def expired(self):
        self.watchdog_fired.set()
        self.stop_owned()

    @staticmethod
    def gone(pid):
        assert type(pid) is int and pid > 1, 'invalid fixture process ID'
        # PID namespace init can reap our orphaned fixture grandchild. On macOS
        # its adopter reaps it instead; signal 0 still probes the owned PID.
        try:
            os.waitpid(pid, os.WNOHANG)
        except ChildProcessError:
            pass
        try:
            os.kill(pid, 0)
        except ProcessLookupError:
            return True
        return False

    def assert_clean(self):
        assert self.deadline_fired.is_set(), 'the product deadline did not fire'
        assert not self.watchdog_fired.is_set(), 'watchdog ended a fixture the product deadline left alive'
        validate_targets(self.ids, complete=True)
        until(self.retire_gone, 'deadline left a fixture process alive')
        assert not self.watchdog_fired.is_set(), 'watchdog cleanup cannot count as product cleanup'


@contextmanager
def observed_deadline(root, monkeypatch):
    scene = Scene(root)
    timer_factory, popen = threading.Timer, subprocess.Popen
    timers = []

    class ReadyTimer:
        def __init__(self, interval, function):
            def fire():
                scene.deadline_fired.set()
                function()  # the live product callback, including its group signal
            self.timer = timer_factory(interval, fire)
            self.armed = False
            timers.append(self)
        def start(self):
            self.armed = True
        def cancel(self):
            self.timer.cancel()

    class Output:
        def __init__(self, stream):
            self.stream = stream
        def __getattr__(self, name):
            return getattr(self.stream, name)
        def read(self, size=-1):
            if size == 1:
                assert len(timers) == 1 and timers[0].armed, 'product did not arm its deadline'
                if (root / 'hold-startup').exists():
                    until(lambda: (root / 'startup-entered').exists(), 'startup gate was not entered')
                    (root / 'allow-startup').write_text('observed')
                def ready():
                    try:
                        ids = json.loads((root / 'deadline-ready').read_text())
                        validate_targets(ids, complete=True)
                        assert ids[0] == scene.proc.pid, 'readiness did not name the owned harness'
                        scene.ids = ids
                        return True
                    except (FileNotFoundError, ValueError):
                        return False
                until(ready, 'harness fixture did not publish readiness')
                assert scene.ids[0] == scene.proc.pid, 'readiness did not name the owned harness'
                record = os.environ.get('APU_HARNESS_GROUP_FILE')
                if record:
                    assert not Path(record).exists(), 'obsolete group record must not be published'
                timers[0].timer.start()  # after startup and product _record_group, at its stdout read
            return self.stream.read(size)

    def observed_popen(*args, **kwargs):
        proc = popen(*args, **kwargs)
        if kwargs.get('start_new_session') and proc.stdout is not None:
            scene.proc = proc
            proc.stdout = Output(proc.stdout)
        return proc

    watchdog = WatchdogTimer(WATCHDOG, scene.expired)
    watchdog.daemon = True
    with monkeypatch.context() as patch:
        patch.setattr(threading, 'Timer', ReadyTimer)
        patch.setattr(subprocess, 'Popen', observed_popen)
        watchdog.start()
        try:
            yield scene
        finally:
            watchdog.cancel()
            watchdog.join()  # cancel cannot stop an already-running callback
            scene.stop_owned()
