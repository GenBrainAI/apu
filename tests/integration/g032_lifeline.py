"""Hold one child of a g032 script and stop it when that script goes away (11-18 residual on apu #92).

Usage: python -I g032_lifeline.py ARGV...  with stdin a pipe whose only writer is the script.
The script starts this shim with start_new_session, so the shim leads a new group and the child shares it: a group
kill of the shim (g032_crash.py's worker crash) still reaches the child. The child gets stdin from /dev/null.
When the pipe reaches EOF (the script closed it, or ended in any way, SIGKILL included) the shim stops its child:
SIGTERM, GRACE_SECONDS, then SIGKILL. SIGINT and SIGTERM sent to the shim are passed on to the child. The shim
signals only the child it holds, through its Popen, so the signal-ownership guard applies unchanged; and a pipe EOF
works on macOS too, unlike Linux's parent-death signal.

One thread (the main one) does all reaping and all signalling (CSO NIT 1 on 86494673): with two threads, one could
signal in the gap between the other's waitpid reap and returncode being set, and hit a reused pid. The signal
handler only queues the signal; the loop sends it while the child is still unreaped.
"""
import os
import select
import signal
import subprocess
import sys
import time

GRACE_SECONDS = 5
POLL_SECONDS = 0.1


def main():
    pending = []

    def forward(sig, _frame):
        pending.append(sig)  # sent by the loop below, never from here

    # Before Popen (secrev NIT 1 on apu #95): a TERM between Popen and the handlers would take the default action,
    # kill the shim and leave its child unheld. Queued here, it is sent by the loop once the child exists.
    signal.signal(signal.SIGINT, forward)
    signal.signal(signal.SIGTERM, forward)
    child = subprocess.Popen(sys.argv[1:], stdin=subprocess.DEVNULL)  # launch: the child argv the g032 runner hands this shim
    lifeline_open, kill_at = True, None
    while child.poll() is None:
        # Unreaped here, and only this thread reaps, so the pid is still the child's for every signal below.
        while pending:
            child.send_signal(pending.pop(0))
        if lifeline_open:
            # The raw fd, never sys.stdin.buffer (a reader blocked in the buffered object aborts the interpreter
            # at exit); select bounds the wait so the loop keeps polling the child.
            ready, _, _ = select.select([0], [], [], POLL_SECONDS)
            if ready and not os.read(0, 4096):
                lifeline_open, kill_at = False, time.monotonic() + GRACE_SECONDS
                child.terminate()
        else:
            if kill_at is not None and time.monotonic() >= kill_at:
                kill_at = None
                child.kill()
            time.sleep(POLL_SECONDS)
    code = child.returncode
    sys.exit(128 - code if code < 0 else code)


if __name__ == '__main__':
    main()
