"""Tests for apu fetch. No network: every repo is a local bare repo behind file://."""

from __future__ import annotations

import os
import subprocess
import sys
import time
from pathlib import Path

import pytest
import yaml

from apu import cache as cache_mod
from apu.cache import BucketSource, normalize_url, repo_key
from apu.cli import main
from apu.schema import validate
from quiet_env import QuietEnv, quiet, quiet_start

ROOT = Path(__file__).resolve().parent.parent

GIT_ENV = {
    "GIT_AUTHOR_NAME": "apu-test",
    "GIT_AUTHOR_EMAIL": "apu-test@example.invalid",
    "GIT_COMMITTER_NAME": "apu-test",
    "GIT_COMMITTER_EMAIL": "apu-test@example.invalid",
}


def git(*args: str, cwd: Path | None = None) -> str:
    env = QuietEnv(os.environ, **GIT_ENV)
    with quiet_start():
        return subprocess.run(["git", *args], cwd=cwd, env=env, check=True, capture_output=True, text=True).stdout


def make_repo(tmp_path: Path, name: str, content: str) -> str:
    """A bare repo with one commit on main; returns its file:// URL."""
    bare = tmp_path / "remotes" / f"{name}.git"
    src = tmp_path / "src" / name
    src.mkdir(parents=True)
    git("init", "--quiet", "-b", "main", str(src))
    (src / "README.md").write_text(content)
    git("add", "README.md", cwd=src)
    git("commit", "--quiet", "-m", "init", cwd=src)
    git("clone", "--quiet", "--bare", str(src), str(bare))
    return bare.as_uri()


def agent_yaml(tmp_path: Path, repos: list[dict], files: list[dict] | None = None) -> Path:
    data = {"name": "test-agent", "model": {"provider": "anthropic", "id": "claude-opus-5-5"}, "repos": repos}
    if files is not None:
        data["files"] = files
    path = tmp_path / "agent.yaml"
    path.write_text(yaml.safe_dump(data))
    return path


@pytest.fixture
def cache_dir(tmp_path, monkeypatch) -> Path:
    root = tmp_path / "cache"
    monkeypatch.setenv("APU_CACHE", str(root))
    return root


@pytest.fixture
def git_calls(monkeypatch) -> list[list[str]]:
    """Record every git call apu.cache makes."""
    calls: list[list[str]] = []
    real = cache_mod._git

    def spy(args, cwd=None):
        calls.append(list(args))
        return real(args, cwd=cwd)

    monkeypatch.setattr(cache_mod, "_git", spy)
    return calls


def clones(calls: list[list[str]]) -> list[list[str]]:
    return [c for c in calls if c and c[0] == "clone"]


def no_partial(root: Path) -> list[Path]:
    return [p for p in root.rglob(".tmp-*")] if root.exists() else []


# --- validator accepts file:// ------------------------------------------------

def test_validator_accepts_file_url(tmp_path):
    # G018: file:// must name an existing local git repository, so use a real one.
    url = make_repo(tmp_path, "alpha", "alpha\n")
    data = {"name": "a", "model": {"provider": "p", "id": "m"}, "repos": [{"url": url}]}
    assert validate(data) == []


def test_validator_still_refuses_non_url():
    data = {"name": "a", "model": {"provider": "p", "id": "m"}, "repos": [{"url": "/srv/git/repo.git"}]}
    assert [e.path for e in validate(data)] == ["repos[0].url"]


# --- (1) first fetch clones, second is a HIT with no clone ----------------------

def test_first_fetch_clones_second_hits(tmp_path, cache_dir, git_calls, capsys):
    url_a = make_repo(tmp_path, "alpha", "alpha\n")
    url_b = make_repo(tmp_path, "beta", "beta\n")
    path = agent_yaml(tmp_path, [{"url": url_a, "ref": "main", "path": "a"}, {"url": url_b}])

    assert main(["fetch", str(path)]) == 0
    out = capsys.readouterr().out
    assert f"MISS {url_a} (cloned)" in out and f"MISS {url_b} (cloned)" in out
    assert len([c for c in clones(git_calls) if "--mirror" in c]) == 2
    assert (cache_dir / "repos" / f"{repo_key(url_a)}.git" / "HEAD").is_file()
    assert (cache_dir / "work" / "test-agent" / "a" / "README.md").read_text() == "alpha\n"
    assert (cache_dir / "work" / "test-agent" / "beta" / "README.md").read_text() == "beta\n"

    git_calls.clear()
    assert main(["fetch", str(path)]) == 0
    out = capsys.readouterr().out
    assert out.splitlines()[:2] == [f"HIT {url_a}", f"HIT {url_b}"]
    assert "MISS" not in out
    assert git_calls == []  # no clone, no fetch, no git call of any kind
    assert out.splitlines()[-1].startswith("fetched test-agent: 2 hit, 0 cloned")


def test_refresh_fetches_and_updates_checkout(tmp_path, cache_dir, git_calls, capsys):
    url = make_repo(tmp_path, "alpha", "v1\n")
    path = agent_yaml(tmp_path, [{"url": url, "ref": "main"}])
    assert main(["fetch", str(path)]) == 0
    src = tmp_path / "src" / "alpha"
    (src / "README.md").write_text("v2\n")
    git("commit", "--quiet", "-am", "v2", cwd=src)
    git("push", "--quiet", url, "main", cwd=src)

    assert main(["fetch", str(path)]) == 0  # no --refresh: stays on v1
    assert (cache_dir / "work" / "test-agent" / "alpha" / "README.md").read_text() == "v1\n"
    git_calls.clear()
    assert main(["fetch", "--refresh", str(path)]) == 0
    assert ["fetch", "--prune", "--quiet"] in git_calls
    assert not [c for c in clones(git_calls) if "--mirror" in c]
    assert (cache_dir / "work" / "test-agent" / "alpha" / "README.md").read_text() == "v2\n"
    diagnostic_ok = bool(f"HIT {url}" in capsys.readouterr().out)
    assert diagnostic_ok, 'diagnostic check failed: tests/test_fetch.py:139'


# --- (2) second fetch under 2 s ------------------------------------------------
# The command is timed in-process: on a loaded host the interpreter start alone has
# measured 0.7-4 s for `python -m apu --help`, which is not the fetch. The CLI run
# below checks the command's own timing line, which covers validation and fetch.

def test_second_fetch_under_two_seconds(tmp_path, cache_dir, capsys):
    url = make_repo(tmp_path, "alpha", "alpha\n")
    mem = tmp_path / "mem"
    mem.mkdir()
    for i in range(50):
        (mem / f"f{i}.md").write_text(f"note {i}\n")
    path = agent_yaml(tmp_path, [{"url": url}], [{"src": "mem", "dest": "/m/"}])
    assert main(["fetch", str(path)]) == 0
    diagnostic_ok = bool(f"MISS {url} (cloned)" in capsys.readouterr().out)
    assert diagnostic_ok, 'diagnostic check failed: tests/test_fetch.py:155'

    t0 = time.monotonic()
    assert main(["fetch", str(path)]) == 0
    elapsed = time.monotonic() - t0
    diagnostic_ok = bool(f"HIT {url}" in capsys.readouterr().out)
    assert diagnostic_ok, 'diagnostic check failed: tests/test_fetch.py:160'
    assert elapsed < 2.0, f"second fetch took {elapsed:.2f}s"


def test_cli_second_fetch_reports_hit_and_time(tmp_path, cache_dir):
    url = make_repo(tmp_path, "alpha", "alpha\n")
    path = agent_yaml(tmp_path, [{"url": url}])
    env = QuietEnv(os.environ, APU_CACHE=str(cache_dir))
    cmd = [sys.executable, "-m", "apu", "fetch", str(path)]
    with quiet_start():
        first = quiet(subprocess.run(cmd, capture_output=True, text=True, cwd=ROOT, env=env))
    diagnostic_ok = bool(first.returncode == 0)
    assert diagnostic_ok, 'diagnostic check failed: tests/test_fetch.py:170'
    diagnostic_ok = bool(f"MISS {url} (cloned)" in first.stdout)
    assert diagnostic_ok, 'diagnostic check failed: tests/test_fetch.py:171'
    with quiet_start():
        second = quiet(subprocess.run(cmd, capture_output=True, text=True, cwd=ROOT, env=env))
    diagnostic_ok = bool(second.returncode == 0)
    assert diagnostic_ok, 'diagnostic check failed: tests/test_fetch.py:173'
    lines = second.stdout.splitlines()
    diagnostic_ok = lines[0] == f'HIT {url}'
    assert diagnostic_ok, 'subprocess output check failed'
    try:
        seconds = float(lines[-1].split(" in ", 1)[1].split("s ", 1)[0])
    except ValueError:
        raise ValueError("invalid subprocess timing number") from None
    assert seconds < 2.0


# --- (3) known-negative: a repo that does not exist -----------------------------

def test_missing_repo_fails_naming_field_and_leaves_no_entry(tmp_path, cache_dir, capsys):
    # G018 refuses a file:// URL that is not an existing git repo at validation time,
    # before any clone: the field is still named and nothing partial is left behind.
    good = make_repo(tmp_path, "alpha", "alpha\n")
    missing = (tmp_path / "remotes" / "does-not-exist.git").as_uri()
    path = agent_yaml(tmp_path, [{"url": good}, {"url": missing}])

    assert main(["fetch", str(path)]) == 1
    err = capsys.readouterr().err
    diagnostic_ok = bool(err.startswith("repos[1].url: file:// must point at a git repository\n"))
    assert diagnostic_ok, 'diagnostic check failed: tests/test_fetch.py:197'
    diagnostic_ok = bool("invalid; nothing fetched" in err)
    assert diagnostic_ok, 'diagnostic check failed: tests/test_fetch.py:198'
    assert not (cache_dir / "repos" / f"{repo_key(missing)}.git").exists()
    assert not (cache_dir / "work" / "test-agent" / "does-not-exist").exists()
    assert no_partial(cache_dir) == []
    # an invalid file fetches nothing, not even the repo that exists
    assert not (cache_dir / "repos" / f"{repo_key(good)}.git").exists()
    # the control: the same existing repo alone does get its entry
    path = agent_yaml(tmp_path, [{"url": good}])
    assert main(["fetch", str(path)]) == 0
    assert (cache_dir / "repos" / f"{repo_key(good)}.git").is_dir()


def test_unknown_ref_fails_naming_field(tmp_path, cache_dir, capsys):
    url = make_repo(tmp_path, "alpha", "alpha\n")
    path = agent_yaml(tmp_path, [{"url": url, "ref": "no-such-branch"}])
    assert main(["fetch", str(path)]) == 1
    diagnostic_ok = bool(capsys.readouterr().err.startswith("error: repos[0].ref: unknown ref 'no-such-branch'"))
    assert diagnostic_ok, 'diagnostic check failed: tests/test_fetch.py:208'
    assert not (cache_dir / "work" / "test-agent" / "alpha").exists()
    assert no_partial(cache_dir) == []


def test_invalid_yaml_refuses_to_start(tmp_path, cache_dir, git_calls, capsys):
    path = agent_yaml(tmp_path, [{"url": "not a url"}])
    assert main(["fetch", str(path)]) == 1
    err = capsys.readouterr().err
    diagnostic_ok = bool("repos[0].url: must be a git URL" in err and "nothing fetched" in err)
    assert diagnostic_ok, 'diagnostic check failed: tests/test_fetch.py:224'
    assert git_calls == []
    assert not cache_dir.exists()


def test_path_escaping_cache_is_refused(tmp_path, cache_dir, capsys):
    url = make_repo(tmp_path, "alpha", "alpha\n")
    path = agent_yaml(tmp_path, [{"url": url, "path": "../escape"}])
    assert main(["fetch", str(path)]) == 1
    # The file alone shows it, so the refusal is validate's line (2026-11-14), before the cache is touched.
    diagnostic_ok = bool(capsys.readouterr().err.startswith("repos[0].path: must be a relative path"))
    assert diagnostic_ok, 'diagnostic check failed: tests/test_fetch.py:226'
    assert not cache_dir.exists()
    # fetch's own guard still refuses it for a caller that did not validate first.
    with pytest.raises(cache_mod.FetchError, match=r"repos\[0\]\.path: must be a relative path"):
        cache_mod.fetch(yaml.safe_load(path.read_text()), cache_dir, base=tmp_path)
    assert not (cache_dir.parent / "escape").exists()


# --- (4) files are stored by hash, the same content once ------------------------

def test_files_stored_by_hash_once(tmp_path, cache_dir, capsys):
    import hashlib
    import json

    url = make_repo(tmp_path, "alpha", "alpha\n")
    mem = tmp_path / "mem"
    (mem / "sub").mkdir(parents=True)
    (mem / "one.md").write_text("same\n")
    (mem / "sub" / "two.md").write_text("same\n")
    (mem / "three.md").write_text("different\n")
    single = tmp_path / "single.txt"
    single.write_text("same\n")
    files = [{"src": "mem", "dest": "/agent-data/memory/"}, {"src": single.as_uri(), "dest": "/etc/x.txt"}]
    path = agent_yaml(tmp_path, [{"url": url}], files)

    assert main(["fetch", str(path)]) == 0
    out = capsys.readouterr().out
    same = hashlib.sha256(b"same\n").hexdigest()
    diff = hashlib.sha256(b"different\n").hexdigest()
    blobs = sorted(p.name for p in (cache_dir / "blobs").iterdir())
    assert blobs == sorted([same, diff])  # four files, two contents, two blobs
    assert (cache_dir / "blobs" / same).read_bytes() == b"same\n"
    assert "2 new blob(s), 2 cached blob(s)" in out

    manifest = json.loads((cache_dir / "work" / "test-agent" / ".apu-files.json").read_text())
    assert manifest["files"][0]["blobs"] == [
        {"name": "one.md", "sha256": same},
        {"name": "sub/two.md", "sha256": same},
        {"name": "three.md", "sha256": diff},
    ]
    assert manifest["files"][1] == {"src": single.as_uri(), "dest": "/etc/x.txt", "blobs": [{"name": "", "sha256": same}]}

    assert main(["fetch", str(path)]) == 0
    diagnostic_ok = bool("0 new blob(s), 4 cached blob(s)" in capsys.readouterr().out)
    assert diagnostic_ok, 'diagnostic check failed: tests/test_fetch.py:264'
    assert sorted(p.name for p in (cache_dir / "blobs").iterdir()) == sorted([same, diff])


def test_bucket_scheme_is_a_clear_stub(tmp_path, cache_dir, capsys):
    url = make_repo(tmp_path, "alpha", "alpha\n")
    path = agent_yaml(tmp_path, [{"url": url}], [{"src": "bucket://apu/memory/", "dest": "/m/"}])
    assert main(["fetch", str(path)]) == 1
    err = capsys.readouterr().err
    diagnostic_ok = bool(err.startswith("error: files[0].src: bucket:// sources are not implemented in apu v1"))
    assert diagnostic_ok, 'diagnostic check failed: tests/test_fetch.py:282'
    with pytest.raises(NotImplementedError, match="bucket://"):
        list(BucketSource("bucket://x/y").walk())


def test_unsupported_scheme_and_missing_file(tmp_path, cache_dir, capsys):
    url = make_repo(tmp_path, "alpha", "alpha\n")
    path = agent_yaml(tmp_path, [{"url": url}], [{"src": "s3://bucket/x/", "dest": "/m/"}])
    assert main(["fetch", str(path)]) == 1
    diagnostic_ok = bool(capsys.readouterr().err.startswith("error: files[0].src: scheme s3:// is not supported in v1"))
    assert diagnostic_ok, 'diagnostic check failed: tests/test_fetch.py:282'
    path = agent_yaml(tmp_path, [{"url": url}], [{"src": "nope.txt", "dest": "/m/"}])
    assert main(["fetch", str(path)]) == 1
    diagnostic_ok = bool(capsys.readouterr().err.startswith("error: files[0].src: does not exist"))
    assert diagnostic_ok, 'diagnostic check failed: tests/test_fetch.py:285'


# --- keys ------------------------------------------------------------------------

def test_normalized_url_shares_one_mirror():
    assert normalize_url("https://GitHub.com/Org/Repo.git/") == "https://github.com/Org/Repo"
    assert repo_key("https://github.com/o/r.git") == repo_key("https://GITHUB.com/o/r")
    assert normalize_url("git@github.com:o/r.git") == "ssh://git@github.com/o/r"
    assert repo_key("file:///a/r.git") != repo_key("file:///a/r")


def test_cache_root_default(monkeypatch):
    monkeypatch.delenv("APU_CACHE", raising=False)
    assert cache_mod.cache_root() == Path.home() / ".cache" / "apu"
    assert cache_mod.cache_root({"APU_CACHE": "/x/y"}) == Path("/x/y")
