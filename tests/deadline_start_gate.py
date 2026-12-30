"""Test-only controlled startup delay; executed only in the test PID namespace."""
import os
from pathlib import Path
import sys
import time

root = Path(sys.argv[1])
(root / 'startup-entered').write_text('ready')
deadline = time.monotonic() + 120
while not (root / 'allow-startup').exists():
    if time.monotonic() >= deadline:
        raise SystemExit('startup gate watchdog expired')
    time.sleep(.01)
os.execvp(sys.argv[2], sys.argv[2:])  # launch: execs the command its own test passes after the startup gate
