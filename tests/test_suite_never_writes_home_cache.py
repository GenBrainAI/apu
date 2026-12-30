"""The suite must never write the repo cache under the user's real HOME.

`apu run` resolves its cache with apu.cache.cache_root(): $APU_CACHE, else ~/.cache/apu. tests/conftest.py
points APU_HOME at a temp dir but not APU_CACHE, so every test that runs apu (tests/test_owners.py,
tests/test_worker_signal_ownership.py) adds a ~40-file bare mirror under ~/.cache/apu/repos, under a fresh
key per tmp_path. One seat held 34,899 such files.

The probe runs one such test in a child pytest with HOME set to an empty dir. The child loads the suite's
own conftest, so this passes for a fixture fix that sets either APU_CACHE or HOME.
"""

from __future__ import annotations

import os
import subprocess
import sys
from pathlib import Path

from quiet_env import QuietEnv, quiet, quiet_start

ROOT = Path(__file__).resolve().parents[1]
LEAKER = "tests/test_owners.py::test_owner_always_runs_and_enqueues"


def _entries(d: Path) -> list[str]:
    return sorted(str(p.relative_to(d)) for p in d.rglob("*")) if d.exists() else []


def _child(tmp_path: Path, name: str, extra: dict[str, str]) -> Path:
    home = tmp_path / name / "home"
    home.mkdir(parents=True)
    env = QuietEnv({k: v for k, v in os.environ.items() if k not in ("APU_CACHE", "PYTEST_PLUGINS", "PYTEST_ADDOPTS")})
    env.update(HOME=str(home), **extra)
    with quiet_start():
        proc = quiet(subprocess.run(
            [sys.executable, "-m", "pytest", "-q", "-p", "no:cacheprovider", "--basetemp", str(tmp_path / name / "bt"), LEAKER],
            cwd=ROOT, env=env, stdin=subprocess.DEVNULL, capture_output=True, text=True, timeout=300,
        ))
    assert proc.returncode == 0, f"child pytest failed (rc {proc.returncode}); rerun the child command by hand to see its output"
    return home


def test_a_test_that_runs_apu_leaves_nothing_under_home(tmp_path):
    home = _child(tmp_path, "plain", {})
    leaked = _entries(home / ".cache" / "apu")
    assert leaked == [], f"{LEAKER} wrote {len(leaked)} entries under HOME/.cache/apu: {leaked[:5]}"
    assert _entries(home) == [], "the child pytest wrote something under HOME"


def test_known_negative_a_patched_cache_keeps_home_clean_and_the_test_reaches_the_cache(tmp_path):
    cache = tmp_path / "kn-cache"
    home = _child(tmp_path, "kn", {"APU_CACHE": str(cache)})
    assert _entries(home / ".cache" / "apu") == []
    assert _entries(home) == [], "the child pytest wrote something under HOME"
    # The mirror lands in the patched cache, or (once the suite's conftest pins the cache) in the child's basetemp.
    reached = list(cache.glob("repos/*.git")) + list((tmp_path / "kn" / "bt").rglob("repos/*.git"))
    assert reached, "the leaking test no longer reaches the repo cache: the probe measures nothing"
