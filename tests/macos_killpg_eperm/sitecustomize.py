"""A Linux stand-in for macOS's answer to killpg of a group with no live member: EPERM (cycle-7 Mac report).

On macOS, killpg of a process group whose members have all exited, with the leader still an unreaped zombie,
fails with EPERM (seeds/secrev/cycle7-apu-killpg-eperm.md on the board; Apple Developer Forums thread 815194).
Linux delivers it and returns 0, so a Linux run never meets the macOS error. Put this directory first on
PYTHONPATH and every Python started with it (apu itself, and any child interpreter) gets an os.killpg that
raises PermissionError(EPERM) when every process in the target group is a zombie, and otherwise calls the real
killpg unchanged. It is a model of the macOS behaviour, not the kernel. A member that exits between the /proc
scan and the real call is seen as alive, so the stand-in errs towards the Linux result, never a false EPERM.
Linux only: it reads /proc, and on any other platform it changes nothing.
"""
import errno
import os
import sys


def _group_states(pgid):
    """The state letter of every process in group pgid, read from /proc/<pid>/stat."""
    states = []
    for entry in os.listdir('/proc'):
        if not entry.isdigit():
            continue
        try:
            with open(f'/proc/{entry}/stat', 'rb') as stat:
                fields = stat.read().rsplit(b')', 1)[1].split()
        except OSError:
            continue  # it exited during the scan
        if int(fields[2]) == pgid:
            states.append(fields[0])
    return states


def killpg(pgid, sig):
    states = _group_states(pgid)
    if states and all(state == b'Z' for state in states):
        log = os.environ.get('APU_EPERM_STANDIN_LOG')
        if log:  # lets a test see that the macOS answer was really given, not only that nothing failed
            with open(log, 'a') as record:
                record.write(f'eperm {sig}\n')
        raise PermissionError(errno.EPERM, os.strerror(errno.EPERM))
    # kill(-pgid) is killpg(pgid) on Linux: the caller's own group signal, passed through unchanged.
    return os.kill(-pgid, sig)  # signal-owner: forwards the caller's killpg of its own group when a member lives


# Loaded as sitecustomize (this directory first on PYTHONPATH), it replaces os.killpg in that interpreter, the way
# the suite's killpg spies are installed (monkeypatch.setattr). Imported under another name (the in-process
# tests), it only defines killpg, and the test patches it in where it needs it.
if __name__ == 'sitecustomize' and sys.platform == 'linux' and os.path.isdir('/proc'):
    setattr(os, 'killpg', killpg)
