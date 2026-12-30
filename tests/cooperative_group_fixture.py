"""Private fixture exit requests; PID observations never authorize cleanup signals."""
from pathlib import Path
import os
import sys


def alive(pid):
    assert type(pid) is int and pid > 1, 'invalid fixture process ID'
    # Namespace init adopts our orphaned fixtures. Reap before probing, and never
    # translate a namespace PID through the host's /proc mount.
    try:
        reaped, _ = os.waitpid(pid, os.WNOHANG)
        if reaped == pid:
            return False
    except ChildProcessError:
        pass
    try:
        os.kill(pid, 0)
    except ProcessLookupError:
        return False
    return True


def request_stop(root):
    (Path(root) / 'fixture-stop').write_text('stop')


def cooperative_stub(root, *, grandchild=False, stubborn=False):
    bindir = root / 'bin'
    bindir.mkdir()
    child = '''import os, sys, time
from pathlib import Path
root = Path(sys.argv[1])
(root / 'grandchild.pid').write_text(str(os.getpid()))
while not (root / 'fixture-stop').exists():
    time.sleep(.01)
'''
    body = f'''#!{sys.executable}
import os, signal, subprocess, sys, time
from pathlib import Path
root = Path({str(root)!r})
stop = root / 'fixture-stop'
if stop.exists():
    sys.exit(0)
if {stubborn!r}:
    signal.signal(signal.SIGINT, signal.SIG_IGN)
    signal.signal(signal.SIGTERM, signal.SIG_IGN)
(root / 'claude-group-env').write_text(os.environ.get('APU_HARNESS_GROUP_FILE', 'unset'))
(root / 'claude.pid').write_text(str(os.getpid()))
(root / 'parent.pid').write_text(str(os.getppid()))
child = subprocess.Popen([sys.executable, '-c', {child!r}, str(root)]) if {grandchild!r} else None
while not stop.exists():
    time.sleep(.01)
if child is not None:
    child.wait(timeout=120)
'''
    executable = bindir / 'claude'
    executable.write_text(body)
    executable.chmod(0o755)
    return bindir
