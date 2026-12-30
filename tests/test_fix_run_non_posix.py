"""`apu run` where there is no SIGHUP and no POSIX process groups (Windows): no AttributeError.

`_cmd_run` named `signal.SIGHUP` unconditionally, so every valid `apu run` on Windows died with a traceback
before running anything. Now the echo harness runs there, and a harness that supervises a CLI child in its
own process group (claude-code, codex, cursor, ritma) is refused by name before any repo, work dir or child,
as `apu work` already refuses. Windows is simulated: SIGHUP is removed and apu.harness.posix() says no.
Control: on POSIX the SIGHUP handler is still installed and nothing is refused.
"""

from __future__ import annotations

import signal
import subprocess
from pathlib import Path

import pytest
import yaml

from apu import cli, harness
from tests.test_run import bare_repo


@pytest.fixture
def agent(tmp_path: Path, monkeypatch) -> Path:
    monkeypatch.setenv("APU_CACHE", str(tmp_path / "cache"))
    path = tmp_path / "agent.yaml"
    path.write_text(yaml.safe_dump({"name": "t-agent", "model": {"provider": "anthropic", "id": "m"},
                                    "repos": [{"url": bare_repo(tmp_path, "demo", {"f.txt": "f"})}]}))
    return path


@pytest.fixture
def keep_handlers():
    names = [n for n in ("SIGHUP", "SIGTERM") if hasattr(signal, n)]
    saved = {n: signal.getsignal(getattr(signal, n)) for n in names}
    numbers = {n: getattr(signal, n) for n in names}
    yield
    for n in names:
        signal.signal(numbers[n], saved[n])


@pytest.fixture
def windows_like(monkeypatch, keep_handlers):
    monkeypatch.delattr(signal, "SIGHUP", raising=False)
    monkeypatch.setattr(harness, "posix", lambda: False, raising=False)


def test_echo_harness_runs_without_sighup(agent, windows_like, capsys):
    assert cli.main(["run", str(agent), "--prompt", "hi", "--harness", "echo"]) == 0
    assert capsys.readouterr().out.splitlines()[0] == "demo"


@pytest.mark.parametrize("name", ["claude-code", "codex", "cursor"])
def test_cli_harness_is_refused_by_name_before_any_child(agent, windows_like, capsys, monkeypatch, tmp_path, name):
    def no_child(*a, **kw):
        raise AssertionError("a harness child was started")

    monkeypatch.setattr(subprocess, "Popen", no_child)
    assert cli.main(["run", str(agent), "--prompt", "hi", "--harness", name]) == 1
    err = capsys.readouterr().err
    diagnostic_ok = bool(f"harness {name}" in err and "POSIX" in err and "Traceback" not in err)
    assert diagnostic_ok, "expected a named POSIX refusal for the harness and no traceback"
    assert not (tmp_path / "cache").exists()  # refused before the repos


@pytest.mark.skipif(not hasattr(signal, "SIGHUP"), reason="POSIX signals")
def test_posix_still_installs_the_hangup_handler_and_refuses_nothing(agent, keep_handlers, capsys):
    signal.signal(signal.SIGHUP, signal.SIG_DFL)
    assert cli.main(["run", str(agent), "--prompt", "hi", "--harness", "echo"]) == 0
    assert callable(signal.getsignal(signal.SIGHUP))
