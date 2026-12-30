"""Harness CLIs never inherit apu's stdin. `codex exec` with a positional prompt still reads a piped stdin to
EOF, so under any non-tty caller (apu work under a supervisor, CI, a parent agent's shell) an open pipe hung the
run until killed. Each fake below blocks reading stdin to EOF before answering, like that codex."""

from __future__ import annotations

import os
import subprocess
import sys
import threading
from pathlib import Path

import pytest
import yaml

from test_codex_harness import bare_repo
from quiet_env import QuietEnv, quiet_start

pytestmark = pytest.mark.skipif(sys.platform == "win32", reason="POSIX stubs")
ROOT = Path(__file__).resolve().parent.parent
TIMEOUT = float(os.environ.get("APU_STDIN_TEST_TIMEOUT", "60"))
BLOCK = "#!{python}\nimport json, pathlib, sys\nsys.stdin.read()  # blocks until EOF, like codex exec\n"
FAKES = {
    "claude": BLOCK + "print(json.dumps({'type': 'result', 'is_error': False, 'result': 'stdin-closed'}))\n",
    "codex": BLOCK + "a = sys.argv[1:]\npathlib.Path(a[a.index('--output-last-message') + 1]).write_text('stdin-closed')\n",
    "cursor-agent": BLOCK + "print(json.dumps({'type': 'result', 'subtype': 'success', 'is_error': False, "
                            "'result': 'stdin-closed'}))\n",
}


@pytest.mark.parametrize("harness,model", [("claude-code", {"provider": "anthropic", "id": "claude-test"}),
                                           ("codex", {"provider": "openai", "id": "gpt-test"}),
                                           ("cursor", {"provider": "cursor", "id": "cursor-test"})])
def test_harness_finishes_while_apus_stdin_is_an_open_pipe(tmp_path, harness, model):
    bin_dir = tmp_path / "bin"
    bin_dir.mkdir()
    for name, body in FAKES.items():
        (bin_dir / name).write_text(body.replace("{python}", sys.executable))
        (bin_dir / name).chmod(0o755)
    spec = tmp_path / "agent.yaml"
    spec.write_text(yaml.safe_dump({"name": "s", "model": model, "harness": {"name": harness},
                                    "repos": [{"url": bare_repo(tmp_path, "alpha"), "path": "alpha"}]}))
    with quiet_start():
        proc = subprocess.Popen([sys.executable, "-m", "apu", "run", str(spec), "--prompt", "hi"], cwd=ROOT,
                                stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=subprocess.DEVNULL,
                                env=QuietEnv({**os.environ, "PATH": f"{bin_dir}{os.pathsep}{os.environ['PATH']}",
                                     "PYTHONPATH": str(ROOT), "APU_CACHE": str(tmp_path / "cache"),
                                     "APU_HOME": str(tmp_path / "home")}))
    killed = threading.Event()

    def kill() -> None:
        killed.set()
        proc.kill()

    timer = threading.Timer(TIMEOUT, kill)
    timer.start()
    try:
        out = proc.stdout.read()  # apu's stdin stays an open pipe the whole time
        code = proc.wait()
    finally:
        timer.cancel()
        proc.stdin.close()
    assert not killed.is_set(), f"apu run --harness {harness} hung on an open stdin pipe"
    diagnostic_ok = code == 0 and out.decode().splitlines()[0] == 'stdin-closed'
    assert diagnostic_ok, 'subprocess output check failed'
