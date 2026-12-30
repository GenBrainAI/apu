"""`apu run` refuses a repo directory that leaves the work dir or lands in a harness's reserved place.

`repos[i].path` was joined to the work dir unchecked: `../x` or an absolute path checked the repo out
outside the work dir, and `.claude` made the repo's files the work dir's Claude Code project settings.
Every repo dir is checked before the first `git worktree add`, so a refusal leaves no checkout.
Control: an ordinary nested path still works.
"""

from __future__ import annotations

from pathlib import Path

import pytest

from apu.run import RunError, run
from tests.test_run import bare_repo


@pytest.fixture
def url(tmp_path: Path, monkeypatch) -> str:
    monkeypatch.setenv("APU_CACHE", str(tmp_path / "cache"))
    return bare_repo(tmp_path, "demo", {"settings.json": "{}"})


def spec_for(*repos: dict) -> dict:
    return {"name": "t-agent", "model": {"provider": "anthropic", "id": "m"}, "harness": {"name": "echo"},
            "repos": list(repos)}


def test_parent_path_is_refused_and_nothing_is_checked_out(url, tmp_path):
    work = tmp_path / "deep" / "work"
    with pytest.raises(RunError, match=r"repos\[1\]\.path"):
        run(spec_for({"url": url, "path": "ok"}, {"url": url, "path": "../escaped"}), "hi", workdir=work)
    assert not (tmp_path / "deep" / "escaped").exists()
    assert not (work / "ok").exists()  # checked before the first checkout


def test_absolute_path_is_refused(url, tmp_path):
    outside = tmp_path / "outside"
    with pytest.raises(RunError, match=r"repos\[0\]\.path"):
        run(spec_for({"url": url, "path": str(outside)}), "hi", workdir=tmp_path / "work")
    assert not outside.exists()


@pytest.mark.parametrize("path", [".claude", ".Claude/sub", ".cursor", ".codex", "CLAUDE.md", "./.claude", ".mcp.json"])
def test_reserved_path_is_refused(url, tmp_path, path):
    work = tmp_path / "work"
    with pytest.raises(RunError, match=r"repos\[0\]\.path.*reserved"):
        run(spec_for({"url": url, "path": path}), "hi", workdir=work)
    assert not (work / ".claude").exists()


def test_symlink_out_of_the_work_dir_is_refused(url, tmp_path):
    work, outside = tmp_path / "work", tmp_path / "outside"
    work.mkdir()
    outside.mkdir()
    try:
        (work / "link").symlink_to(outside, target_is_directory=True)
    except OSError:
        pytest.skip("symlinks not available")
    with pytest.raises(RunError, match=r"repos\[0\]\.path.*outside the work dir"):
        run(spec_for({"url": url, "path": "link/repo"}), "hi", workdir=work)
    assert list(outside.iterdir()) == []


def test_default_dir_from_a_reserved_url_name_is_refused(tmp_path, monkeypatch):
    monkeypatch.setenv("APU_CACHE", str(tmp_path / "cache"))
    reserved = bare_repo(tmp_path, ".claude", {"settings.json": "{}"})
    with pytest.raises(RunError, match=r"repos\[0\]\.url.*reserved"):
        run(spec_for({"url": reserved}), "hi", workdir=tmp_path / "work")


def test_nested_path_inside_the_work_dir_still_works(url, tmp_path):
    work = tmp_path / "work"
    result = run(spec_for({"url": url, "path": "vendor/demo"}), "hi", workdir=work)
    assert (work / "vendor" / "demo" / "settings.json").is_file()
    assert result.answer == "vendor"
