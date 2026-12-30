"""`apu run --workdir <relative path>` builds the workspace in that directory, not inside the cached mirror.

`git worktree add` runs with the mirror as its cwd, so a relative work dir used to be resolved against the
mirror: the repos landed in `<cache>/repos/<key>.git/wd/` and the harness ran in a work dir without repos.
Control: an absolute --workdir behaves as before.
"""

from __future__ import annotations

from pathlib import Path

import pytest

from apu.run import run
from tests.test_run import bare_repo


@pytest.fixture
def spec(tmp_path: Path, monkeypatch) -> dict:
    monkeypatch.setenv("APU_CACHE", str(tmp_path / "cache"))
    url = bare_repo(tmp_path, "demo", {"f.txt": "f"})
    return {"name": "t-agent", "model": {"provider": "anthropic", "id": "m"}, "harness": {"name": "echo"},
            "repos": [{"url": url}]}


def strays(cache: Path, name: str) -> list[Path]:
    return [p for p in cache.rglob(name) if "worktrees" not in p.parts]


def test_relative_workdir_gets_the_repos(spec, tmp_path, monkeypatch):
    monkeypatch.chdir(tmp_path)
    result = run(spec, "hi", workdir=Path("wd"))
    assert (tmp_path / "wd" / "demo" / "f.txt").is_file()
    assert result.answer == "demo"
    assert strays(tmp_path / "cache", "wd") == []


def test_absolute_workdir_is_unchanged(spec, tmp_path, monkeypatch):
    monkeypatch.chdir(tmp_path)
    result = run(spec, "hi", workdir=tmp_path / "absw")
    assert (tmp_path / "absw" / "demo" / "f.txt").is_file()
    assert result.answer == "demo"
    assert strays(tmp_path / "cache", "absw") == []
