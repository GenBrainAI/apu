"""Gate the real client deadline at child entry; cleanup never signals PID records."""
from contextlib import contextmanager
import os
from pathlib import Path
import subprocess
import threading
from threading import Timer as WatchdogTimer
import time

WATCHDOG = float(os.environ.get('APU_CLIENT_TEST_WATCHDOG', '120'))
NEVER_ENTERS = os.environ.get('APU_CLIENT_TEST_NEVER_ENTERS') == '1'      # the wait for the child's entry fails at once, however fast it is


def until(predicate, reason):
    limit = time.monotonic() + WATCHDOG
    while not predicate():
        assert time.monotonic() < limit, reason
        time.sleep(.01)


class Scene:
    def __init__(self, record):
        self.record = record
        self.proc = None
        self.child = None
        self.lock = threading.Lock()
        self.deadline_fired = threading.Event()
        self.watchdog_fired = threading.Event()

    def ready(self):
        try:
            child = int(Path(str(self.record) + '.child').read_text())
            entered = int(Path(str(self.record) + '.ready').read_text())
        except (FileNotFoundError, ValueError):
            return False
        diagnostic_ok = bool(child == entered and child > 1)
        assert diagnostic_ok, 'child entry disagrees with the launched fixture'
        self.child = child
        return True

    def retired(self):
        with self.lock:
            if self.child is None:
                return True
            try:
                os.waitpid(self.child, os.WNOHANG)  # namespace init reaps the orphan
            except ChildProcessError:
                pass
            try:
                os.kill(self.child, 0)  # existence only; never authorizes a signal
            except ProcessLookupError:
                self.child = None
                return True
            return False

    def cleanup(self):
        # This private control path is embedded in our fixture, not inferred from
        # a PID. No kill/killpg/Popen.kill, including on the watchdog failure path.
        if self.proc is not None:
            Path(str(self.record) + '.stop').write_text('stop')
            self.proc.wait(timeout=WATCHDOG)
            self.proc.stdout.close()
        until(self.retired, 'client fixture did not accept its exit request')

    def expired(self):
        self.watchdog_fired.set()
        self.cleanup()

    def assert_clean(self):
        assert self.deadline_fired.is_set(), 'product deadline did not fire'
        assert not self.watchdog_fired.is_set(), 'watchdog ended a child the product left alive'
        diagnostic_ok = bool(self.child is not None)
        assert diagnostic_ok, 'client child entry was not observed'
        until(self.retired, 'client child outlived the product deadline')
        assert not self.watchdog_fired.is_set(), 'watchdog cleanup cannot satisfy the deadline test'


@contextmanager
def deadline_after_entry(record, monkeypatch):
    scene = Scene(record)
    timer_factory, popen = threading.Timer, subprocess.Popen
    timers = []
    class ReadyTimer:
        def __init__(self, interval, function):
            def fire():
                scene.deadline_fired.set()
                function()
            self.timer = timer_factory(interval, fire)
            self.armed = False
            timers.append(self)
        def start(self): self.armed = True
        def cancel(self): self.timer.cancel()
    class Output:
        def __init__(self, stream): self.stream = stream
        def __getattr__(self, name): return getattr(self.stream, name)
        def read(self, size=-1):
            if size == 1:
                assert len(timers) == 1 and timers[0].armed, 'product did not arm its deadline'
                assert not NEVER_ENTERS, 'client child did not enter its fixture'
                until(scene.ready, 'client child did not enter its fixture')
                timers[0].timer.start()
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
            watchdog.join()
            scene.cleanup()
