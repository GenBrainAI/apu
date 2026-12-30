"""Every test writes only under its tmp_path, never the user's home.

APU_HOME (the registry), APU_CACHE (the repo cache, else ~/.cache/apu) and PIP_CACHE_DIR (pip's cache, else
~/.cache/pip, used by the wheel test) all point at temp dirs. A child process a test starts inherits them.
"""

import pytest

from daemon_teardown import no_leak


@pytest.fixture(autouse=True)
def apu_home(no_leaked_daemon, tmp_path, monkeypatch):
    # no_leaked_daemon comes first, so its check runs last: after monkeypatch has given back the clock a test replaced.
    home = tmp_path / "apu-home"
    monkeypatch.setenv("APU_HOME", str(home))
    monkeypatch.setenv("APU_CACHE", str(tmp_path / "apu-cache"))
    monkeypatch.setenv("PIP_CACHE_DIR", str(tmp_path / "pip-cache"))
    return home


@pytest.fixture(autouse=True)
def no_leaked_daemon(tmp_path):
    """After every other fixture of the test is torn down, nothing may still hold its tmp_path: a holder is a
    process the test started and nobody stopped (a detached server or worker). The test errors, naming it by
    pid and start time; nothing is signalled (tests/daemon_teardown.py, apu #171 CSO N1)."""
    yield
    no_leak(tmp_path, 'this test\'s tmp_path')
