"""`apu work` on macOS without os.waitid (Python < 3.13) refuses at start, by name, before any claim.

Python adds os.waitid on macOS in 3.13. Without it, execute()'s child-ownership check refused only after a goal
was claimed ("non-reaping child ownership observation unavailable"), so every claimed goal failed and fleet
workers exited 1 with no hint of the cause. Now `apu work` says what it needs before it builds a queue client.
macOS is simulated on any host: apu.work sees sys.platform 'darwin' and os.waitid is removed.
The platform is patched only where apu.work reads it (a sys proxy on that module), never the global sys.platform:
cli.main lazily imports apuq.cli -> fastapi -> pydantic -> zoneinfo -> sysconfig, which on Python 3.11 names its
data module from sys.platform, so a global patch raised ModuleNotFoundError _sysconfigdata__darwin_... whenever this
file was the first in its process to import apuq.cli (apu #161 13b merged FULL, 2026-12-09).
Controls: darwin WITH os.waitid, and a non-darwin host without it, both reach the queue client (the existing
waitid refusal in execute() stays the backstop there).
"""

from __future__ import annotations

import os
import signal
import sys
from pathlib import Path

import pytest
import yaml

from apu import cli, work
from tests.test_run import bare_repo

NEEDS = "apu work on macOS needs Python 3.13 or later (os.waitid); this is "


class ReachedQueue(Exception):
    pass


class _WorkSys:
    """sys as apu.work sees it: one platform overridden, everything else the real sys."""

    def __init__(self, platform: str):
        self.platform = platform

    def __getattr__(self, name):
        return getattr(sys, name)


def simulate_platform(monkeypatch, platform: str) -> None:
    monkeypatch.setattr(work, "sys", _WorkSys(platform))


@pytest.fixture
def agent(tmp_path: Path, monkeypatch) -> Path:
    monkeypatch.setenv("APU_CACHE", str(tmp_path / "cache"))
    path = tmp_path / "agent.yaml"
    path.write_text(yaml.safe_dump({"name": "t-agent", "model": {"provider": "anthropic", "id": "m"},
                                    "repos": [{"url": bare_repo(tmp_path, "demo", {"f.txt": "f"})}]}))
    return path


@pytest.fixture
def no_queue(monkeypatch):
    saved = {n: signal.getsignal(n) for n in (signal.SIGINT, signal.SIGTERM)}

    def queue_client(*_a, **_kw):
        raise ReachedQueue()

    monkeypatch.setattr(work, "QueueClient", queue_client)
    yield
    for number, handler in saved.items():
        signal.signal(number, handler)


def run_work(agent: Path, tmp_path: Path) -> int:
    token = tmp_path / "token"
    token.write_text("t")
    return cli.main(["work", str(agent), "--queue", "http://127.0.0.1:9/queues/w",
                     "--token-file", str(token), "--max-tasks", "1"])


def test_darwin_without_waitid_refuses_at_start_with_the_version(agent, no_queue, tmp_path, monkeypatch, capsys):
    simulate_platform(monkeypatch, "darwin")
    monkeypatch.delattr(os, "waitid", raising=False)
    code = run_work(agent, tmp_path)
    text = capsys.readouterr().err
    version = "%d.%d.%d" % sys.version_info[:3]
    diagnostic_ok = bool(code == 1 and (NEEDS + version) in text)
    assert diagnostic_ok, "apu work on darwin without os.waitid did not refuse at start, by name and version"


def test_darwin_with_waitid_reaches_the_queue(agent, no_queue, tmp_path, monkeypatch):
    simulate_platform(monkeypatch, "darwin")
    monkeypatch.setattr(os, "waitid", lambda *a: None, raising=False)
    with pytest.raises(ReachedQueue):
        run_work(agent, tmp_path)


def test_non_darwin_without_waitid_reaches_the_queue(agent, no_queue, tmp_path, monkeypatch):
    simulate_platform(monkeypatch, "linux")
    monkeypatch.delattr(os, "waitid", raising=False)
    with pytest.raises(ReachedQueue):
        run_work(agent, tmp_path)
