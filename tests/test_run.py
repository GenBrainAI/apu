"""Tests for apu run. No network, no model: local bare repos over file:// and the echo harness."""

from __future__ import annotations

import io
import json
import os
import shutil
import subprocess
import sys
from pathlib import Path

import pytest
import yaml

from apu import cache as cache_mod
from apu import cli, harness
from quiet_env import QuietEnv, quiet_start

ROOT = Path(__file__).resolve().parent.parent
GIT_ENV = QuietEnv({**os.environ, "GIT_AUTHOR_NAME": "t", "GIT_AUTHOR_EMAIL": "t@t", "GIT_COMMITTER_NAME": "t", "GIT_COMMITTER_EMAIL": "t@t"})


def bare_repo(tmp: Path, name: str, files: dict[str, str]) -> str:
    src = tmp / f"{name}-src"
    src.mkdir()
    for rel, body in files.items():
        (src / rel).write_text(body)
    with quiet_start():
        for cmd in (["init", "-q", "-b", "main"], ["add", "."], ["commit", "-q", "-m", "init"]):
            subprocess.run(["git", *cmd], cwd=src, check=True, env=GIT_ENV)
    bare = tmp / f"{name}.git"
    with quiet_start():
        subprocess.run(["git", "clone", "-q", "--bare", str(src), str(bare)], check=True)
    return bare.as_uri()


def write_spec(tmp: Path, repos: list[dict], **extra) -> Path:
    spec = {
        "name": "t-agent",
        "model": {"provider": "anthropic", "id": "claude-opus-5-5"},
        "harness": {"name": "echo"},
        "repos": repos,
        **extra,
    }
    path = tmp / "agent.yaml"
    path.write_text(yaml.safe_dump(spec))
    return path


@pytest.fixture(autouse=True)
def cache_dir(tmp_path, monkeypatch) -> Path:
    """Every run test gets its own repo cache (APU_CACHE), never ~/.cache/apu."""
    root = tmp_path / "cache"
    monkeypatch.setenv("APU_CACHE", str(root))
    return root


@pytest.fixture
def git_calls(monkeypatch) -> list[list[str]]:
    """Record every git call apu.run and apu.cache make (both go through cache._git)."""
    seen: list[list[str]] = []
    real = cache_mod._git

    def spy(args, cwd=None, **kw):
        seen.append(list(args))
        return real(args, cwd=cwd, **kw)

    monkeypatch.setattr(cache_mod, "_git", spy)
    return seen


@pytest.fixture
def two_repos(tmp_path: Path) -> list[dict]:
    a = bare_repo(tmp_path, "alpha", {"CLAUDE.md": "alpha context\n", "a.txt": "a"})
    b = bare_repo(tmp_path, "beta", {"b.txt": "b"})
    return [{"url": a, "ref": "main", "path": "alpha-dir"}, {"url": b}]


@pytest.fixture
def calls(monkeypatch) -> list:
    seen: list = []
    orig = harness.EchoHarness.run

    def spy(self, *args, **kwargs):
        seen.append(args)
        return orig(self, *args, **kwargs)

    monkeypatch.setattr(harness.EchoHarness, "run", spy)
    return seen


def test_run_echo_names_both_repos_and_prints_timing(tmp_path, two_repos):
    spec = write_spec(
        tmp_path,
        two_repos,
        context=["alpha-dir/CLAUDE.md"],
        mcp=[{"name": "hub", "url": "https://example.invalid/mcp"}, {"name": "local", "command": "srv --flag x"}],
    )
    work = tmp_path / "work"
    proc = subprocess.run(
        [sys.executable, "-m", "apu", "run", str(spec), "--prompt", "which repos?", "--workdir", str(work)],
        capture_output=True, text=True, cwd=ROOT,
    )
    diagnostic_ok = bool(proc.returncode == 0)
    assert diagnostic_ok, 'diagnostic check failed: tests/test_run.py:102'
    lines = proc.stdout.splitlines()
    diagnostic_ok = lines[:2] == ['alpha-dir', 'beta']
    assert diagnostic_ok, 'subprocess output check failed'
    diagnostic_ok = lines[2:4] == [f"CACHE MISS {two_repos[0]['url']}", f"CACHE MISS {two_repos[1]['url']}"]
    assert diagnostic_ok, 'subprocess output check failed'
    diagnostic_ok = lines[-2].startswith('TIMING create->first-token ') and lines[-2].endswith('s')
    assert diagnostic_ok, 'subprocess output check failed'
    diagnostic_ok = lines[-1].startswith('TIMING create->answer ') and lines[-1].endswith('s')
    assert diagnostic_ok, 'subprocess output check failed'
    try:
        float(lines[-1].split()[-1][:-1])
    except ValueError:
        raise ValueError("invalid subprocess timing number") from None
    # work dir: clones, context file, MCP config
    assert (work / "alpha-dir" / "a.txt").read_text() == "a"
    assert (work / "beta" / "b.txt").exists()
    assert "@alpha-dir/CLAUDE.md" in (work / "CLAUDE.md").read_text()
    cfg = json.loads((work / ".mcp.json").read_text())
    diagnostic_ok = bool(cfg == {"mcpServers": {
        "hub": {"type": "http", "url": "https://example.invalid/mcp"},
        "local": {"type": "stdio", "command": "srv", "args": ["--flag", "x"]},
    }})
    assert diagnostic_ok, 'diagnostic check failed: tests/test_run.py:114'


def test_unreachable_repo_fails_before_harness(tmp_path, two_repos, calls, capsys):
    missing = (tmp_path / "does-not-exist.git").as_uri()
    spec = write_spec(tmp_path, [two_repos[0], {"url": missing}])
    code = cli.main(["run", str(spec), "--prompt", "hi", "--workdir", str(tmp_path / "work")])
    err = capsys.readouterr().err
    assert code == 1
    # G018: a missing file:// repo is now refused at validation, still before any harness call
    diagnostic_ok = bool(("repos[1].url: not reachable" in err) or ("repos[1].url: file:// must point at a git repository" in err))
    assert diagnostic_ok, 'diagnostic check failed: tests/test_run.py:129'
    diagnostic_ok = bool(calls == [])
    assert diagnostic_ok, 'diagnostic check failed: tests/test_run.py:128'  # the adapter was never invoked
    assert not (tmp_path / "work").exists()  # nothing prepared either


def test_echo_spy_sees_the_call_when_repos_are_fine(tmp_path, two_repos, calls, capsys):
    """Control for the known-negative: the same spy does record a call on a good spec."""
    spec = write_spec(tmp_path, two_repos)
    assert cli.main(["run", str(spec), "--prompt", "hi", "--workdir", str(tmp_path / "w")]) == 0
    assert len(calls) == 1
    diagnostic_ok = bool("TIMING create->answer" in capsys.readouterr().out)
    assert diagnostic_ok, 'diagnostic check failed: tests/test_run.py:137'


def test_invalid_yaml_is_refused_before_repo_check(tmp_path, calls, capsys):
    spec = write_spec(tmp_path, [{"url": "not a url"}])
    assert cli.main(["run", str(spec), "--prompt", "hi"]) == 1
    diagnostic_ok = bool("repos[0].url: must be a git URL" in capsys.readouterr().err)
    assert diagnostic_ok, 'diagnostic check failed: tests/test_run.py:143'
    diagnostic_ok = bool(calls == [])
    assert diagnostic_ok, 'diagnostic check failed: tests/test_run.py:144'


def test_unsupported_harness_named(tmp_path, two_repos, capsys):
    spec = write_spec(tmp_path, two_repos, harness={"name": "dsh"})
    assert cli.main(["run", str(spec), "--prompt", "hi"]) == 1
    diagnostic_ok = bool("harness.name: harness dsh: not supported in v1" in capsys.readouterr().err)
    assert diagnostic_ok, 'diagnostic check failed: tests/test_run.py:150'


def test_claude_code_refuses_unresolved_key_secret(tmp_path, two_repos, monkeypatch, capsys):
    monkeypatch.setattr(harness.subprocess, "run", lambda *a, **k: pytest.fail("claude must not run"))
    spec = write_spec(tmp_path, two_repos, secrets=[
        {"name": "GITHUB_TOKEN", "ref": "secret://gcp/gh"},
        {"name": "ANTHROPIC_API_KEY", "ref": "secret://gcp/anthropic"},
    ])
    assert cli.main(["run", str(spec), "--harness", "claude-code", "--prompt", "hi"]) == 1
    err = capsys.readouterr().err
    diagnostic_ok = bool("secrets[1] (ANTHROPIC_API_KEY): harness claude-code needs it" in err)
    assert diagnostic_ok, 'diagnostic check failed: tests/test_run.py:168'
    diagnostic_ok = bool("not resolved in v1" in err)
    assert diagnostic_ok, 'diagnostic check failed: tests/test_run.py:169'


def test_claude_code_command_line(tmp_path):
    spec = yaml.safe_load((ROOT / "examples" / "maintainer.yaml").read_text())
    cmd = harness.ClaudeCodeHarness().command("p", spec, tmp_path / ".mcp.json")
    assert cmd == ["claude", "-p", "--output-format", "json", "--mcp-config", str(tmp_path / ".mcp.json"), "--model", "claude-opus-5-5"]
    spec["model"] = {"provider": "openai", "id": "gpt-x"}
    assert "--model" not in harness.ClaudeCodeHarness().command("p", spec, tmp_path / ".mcp.json")


def test_claude_code_parses_json_answer(tmp_path, monkeypatch):
    class P:
        pid = 99999999  # as a real Popen; not a child of this process, so waitid reports it gone
        returncode = None

        def __init__(self, cmd, **k):
            seen.update(cmd=cmd, cwd=k["cwd"])
            self.stdout = io.BytesIO(json.dumps({"type": "result", "is_error": False, "result": "agent-hub\nwebsite"}).encode())

        def wait(self):
            self.returncode = 0
            return 0

        def poll(self):
            return self.wait()

        def kill(self):
            raise AssertionError("a fake Popen must never be signalled")

        send_signal = kill

    seen: dict = {}
    firsts: list = []
    monkeypatch.setattr(harness.shutil, "which", lambda _: "/bin/claude")
    monkeypatch.setattr(harness.subprocess, "Popen", P)

    def no_signal(*_):  # CSO BLOCKING 1 on a0bdea1b: a mock pid must never reach a group signal, on any platform
        raise AssertionError("a fake Popen's pid must never be signalled")
    monkeypatch.setattr(harness.os, "killpg", no_signal)
    spec = {"name": "x", "model": {"provider": "anthropic", "id": "claude-opus-5-5"}, "repos": []}
    answer = harness.ClaudeCodeHarness().run("p", tmp_path, spec, tmp_path / ".mcp.json", on_first_output=lambda: firsts.append(1))
    diagnostic_ok = bool(answer == "agent-hub\nwebsite")
    assert diagnostic_ok, 'diagnostic check failed: tests/test_run.py:188'
    assert seen["cwd"] == tmp_path
    assert firsts == [1]  # first stdout byte reported once


# --- G015: runs start from the repo cache --------------------------------------

def test_second_run_hits_the_cache_and_makes_no_clone(tmp_path, two_repos, git_calls, calls, capsys):
    spec = write_spec(tmp_path, two_repos)
    assert cli.main(["run", str(spec), "--prompt", "hi", "--workdir", str(tmp_path / "w1")]) == 0
    out1 = capsys.readouterr().out
    assert [ln for ln in out1.splitlines() if ln.startswith("CACHE")] == [f"CACHE MISS {r['url']}" for r in two_repos]
    assert len([c for c in git_calls if c[0] == "clone" and "--mirror" in c]) == 2  # control: the spy sees clones

    git_calls.clear()
    assert cli.main(["run", str(spec), "--prompt", "hi", "--workdir", str(tmp_path / "w2")]) == 0
    out2 = capsys.readouterr().out.splitlines()
    assert out2[:2] == ["alpha-dir", "beta"]
    assert [ln for ln in out2 if ln.startswith("CACHE")] == [f"CACHE HIT {r['url']}" for r in two_repos]
    assert [c for c in git_calls if c[0] in ("clone", "fetch", "ls-remote")] == []  # no clone, no network
    assert any(c[:2] == ["worktree", "add"] for c in git_calls)
    assert (tmp_path / "w2" / "alpha-dir" / "a.txt").read_text() == "a"
    assert out2[-2].startswith("TIMING create->first-token ") and out2[-1].startswith("TIMING create->answer ")
    assert len(calls) == 2


def test_refresh_with_deleted_repo_fails_naming_field_before_harness(tmp_path, two_repos, calls, capsys):
    spec = write_spec(tmp_path, two_repos)
    assert cli.main(["run", str(spec), "--prompt", "hi", "--workdir", str(tmp_path / "w1")]) == 0
    assert len(calls) == 1
    capsys.readouterr()
    # The remote breaks after the first fetch. It keeps its repo shape (HEAD + objects/), so the G018
    # validator still accepts the file:// URL, but its refs and objects are gone, so a fetch fails.
    remote = Path(two_repos[1]["url"][len("file://"):])
    for sub in ("refs", "objects"):
        shutil.rmtree(remote / sub)
        (remote / sub).mkdir()
    (remote / "packed-refs").unlink(missing_ok=True)

    # control: without --refresh the run still answers from the cache
    assert cli.main(["run", str(spec), "--prompt", "hi", "--workdir", str(tmp_path / "w2")]) == 0
    diagnostic_ok = bool(f"CACHE HIT {two_repos[1]['url']}" in capsys.readouterr().out)
    assert diagnostic_ok, 'diagnostic check failed: tests/test_run.py:229'
    assert len(calls) == 2

    code = cli.main(["run", str(spec), "--refresh", "--prompt", "hi", "--workdir", str(tmp_path / "w3")])
    err = capsys.readouterr().err
    assert code == 1
    # the broken remote is refused naming repos[1] (fetch error, or its ref is gone) before any harness call
    diagnostic_ok = bool(("repos[1].url: cannot fetch" in err) or ("repos[1].ref:" in err))
    assert diagnostic_ok, 'diagnostic check failed: tests/test_run.py:245'
    assert len(calls) == 2  # the adapter was not invoked for the refused run
    assert not (tmp_path / "w3").exists()  # nothing prepared either


def test_refresh_picks_up_a_new_commit(tmp_path, cache_dir, capsys):
    url = bare_repo(tmp_path, "gamma", {"g.txt": "v1"})
    spec = write_spec(tmp_path, [{"url": url}])
    assert cli.main(["run", str(spec), "--prompt", "hi", "--workdir", str(tmp_path / "w1")]) == 0
    src = tmp_path / "gamma-src"
    (src / "g.txt").write_text("v2")
    with quiet_start():
        subprocess.run(["git", "commit", "-qam", "v2"], cwd=src, check=True, env=GIT_ENV)
        subprocess.run(["git", "push", "-q", url, "main"], cwd=src, check=True, env=GIT_ENV)
    assert cli.main(["run", str(spec), "--prompt", "hi", "--workdir", str(tmp_path / "w2")]) == 0
    assert (tmp_path / "w2" / "gamma" / "g.txt").read_text() == "v1"  # cached, not refreshed
    assert cli.main(["run", str(spec), "--refresh", "--prompt", "hi", "--workdir", str(tmp_path / "w3")]) == 0
    assert (tmp_path / "w3" / "gamma" / "g.txt").read_text() == "v2"
    capsys.readouterr()


# --- G022: files[i] at its dest in the work dir ---------------------------------

import hashlib


def sha256(path: Path) -> str:
    return hashlib.sha256(path.read_bytes()).hexdigest()


@pytest.fixture
def cache_env(cache_dir) -> Path:
    """The per-test APU_CACHE root (set by the autouse cache_dir fixture)."""
    return cache_dir


def example_files() -> list[dict]:
    spec = yaml.safe_load((ROOT / "examples" / "maintainer.yaml").read_text())
    return [{"src": str(ROOT / "examples" / f["src"]), "dest": f["dest"]} for f in spec["files"]]


def all_files(root: Path) -> list[str]:
    return sorted(p.relative_to(root).as_posix() for p in root.rglob("*") if p.is_file() or p.is_symlink())


def test_example_seed_note_lands_at_dest_from_the_cache(tmp_path, two_repos, cache_env, calls):
    files = example_files()
    assert files[0]["dest"] == "memory/seed-note.md"
    spec = write_spec(tmp_path, two_repos, files=files[:1])
    work = tmp_path / "work"
    assert cli.main(["run", str(spec), "--prompt", "hi", "--workdir", str(work)]) == 0
    src = ROOT / "examples" / "files" / "seed-note.md"
    placed = work / "memory" / "seed-note.md"
    assert placed.is_file() and not placed.is_symlink()
    assert sha256(placed) == sha256(src)
    assert (cache_env / "blobs" / sha256(src)).is_file()  # copied from blobs/<sha256>
    assert len(calls) == 1


def test_files_copied_from_blob_not_source(tmp_path, two_repos, cache_env, monkeypatch):
    """The source is read once (into blobs/); the dest is written from the blob."""
    from apu import cache as cache_mod

    note = tmp_path / "note.md"
    note.write_text("from the blob\n")
    opened: list[str] = []
    real_open = open

    def spy_open(file, *a, **k):
        opened.append(os.fspath(file))
        return real_open(file, *a, **k)

    monkeypatch.setattr("builtins.open", spy_open)
    spec = write_spec(tmp_path, two_repos, files=[{"src": str(note), "dest": "notes/"}])
    work = tmp_path / "w"
    assert cli.main(["run", str(spec), "--prompt", "hi", "--workdir", str(work)]) == 0
    assert opened.count(str(note)) == 1
    assert (work / "notes" / "note.md").read_text() == "from the blob\n"
    assert any(p.startswith(str(cache_env / "blobs")) for p in opened)


def test_absolute_dest_is_mapped_under_workdir_with_a_note(tmp_path, two_repos, cache_env, capsys):
    note = tmp_path / "n.md"
    note.write_text("n\n")
    spec = write_spec(tmp_path, two_repos, files=[{"src": str(note), "dest": "/agent-data/memory/"}])
    work = tmp_path / "w"
    assert cli.main(["run", str(spec), "--prompt", "hi", "--workdir", str(work)]) == 0
    assert (work / "agent-data" / "memory" / "n.md").read_text() == "n\n"
    err = capsys.readouterr().err
    diagnostic_ok = bool(err.count("files[0].dest: absolute '/agent-data/memory/'") == 1)
    assert diagnostic_ok, 'diagnostic check failed: tests/test_run.py:333'


def test_dotdot_dest_is_refused_before_harness(tmp_path, two_repos, cache_env, calls, capsys):
    note = tmp_path / "n.md"
    note.write_text("n\n")
    good = {"src": str(note), "dest": "ok/n.md"}
    spec = write_spec(tmp_path, two_repos, files=[good, {"src": str(note), "dest": "../../etc/x"}])
    work = tmp_path / "work"
    assert cli.main(["run", str(spec), "--prompt", "hi", "--workdir", str(work)]) == 1
    err = capsys.readouterr().err
    diagnostic_ok = bool("files[1].dest: '../../etc/x' resolves outside the work dir" in err)
    assert diagnostic_ok, 'diagnostic check failed: tests/test_run.py:344'
    diagnostic_ok = bool(calls == [])
    assert diagnostic_ok, 'diagnostic check failed: tests/test_run.py:336'  # the echo adapter was never invoked
    assert not (work / "ok").exists()  # no file written, not even the valid files[0]
    assert not any(".tmp-" in p for p in all_files(work))
    assert not (tmp_path / "etc").exists()


def test_symlink_escape_is_refused_before_harness(tmp_path, two_repos, cache_env, calls, capsys):
    note = tmp_path / "n.md"
    note.write_text("n\n")
    outside = tmp_path / "elsewhere"
    outside.mkdir()
    work = tmp_path / "work"
    work.mkdir()
    (work / "link").symlink_to(outside, target_is_directory=True)
    spec = write_spec(tmp_path, two_repos, files=[{"src": str(note), "dest": "link/sub/n.md"}])
    before = all_files(work)
    assert cli.main(["run", str(spec), "--prompt", "hi", "--workdir", str(work)]) == 1
    err = capsys.readouterr().err
    diagnostic_ok = bool("files[0].dest: 'link/sub/n.md' resolves outside the work dir" in err)
    assert diagnostic_ok, 'diagnostic check failed: tests/test_run.py:364'
    diagnostic_ok = bool(calls == [])
    assert diagnostic_ok, 'diagnostic check failed: tests/test_run.py:355'
    assert list(outside.iterdir()) == []  # nothing written through the link
    assert not any(".tmp-" in p for p in all_files(work))
    assert [p for p in all_files(work) if not p.startswith(("alpha-dir/", "beta/"))] == before


def test_symlinked_file_dest_escape_is_refused(tmp_path, two_repos, cache_env, calls, capsys):
    note = tmp_path / "n.md"
    note.write_text("n\n")
    victim = tmp_path / "victim.txt"
    victim.write_text("keep\n")
    work = tmp_path / "work"
    work.mkdir()
    (work / "n.md").symlink_to(victim)
    spec = write_spec(tmp_path, two_repos, files=[{"src": str(note), "dest": "n.md"}])
    assert cli.main(["run", str(spec), "--prompt", "hi", "--workdir", str(work)]) == 1
    diagnostic_ok = bool("files[0].dest: 'n.md' resolves outside the work dir" in capsys.readouterr().err)
    assert diagnostic_ok, 'diagnostic check failed: tests/test_run.py:371'
    diagnostic_ok = bool(calls == [])
    assert diagnostic_ok, 'diagnostic check failed: tests/test_run.py:372'
    assert victim.read_text() == "keep\n"


def test_nested_dest_control(tmp_path, two_repos, cache_env, calls):
    """Control for the known-negatives: a normal nested dest, and a directory source."""
    note = tmp_path / "n.md"
    note.write_text("nested\n")
    mem = tmp_path / "mem"
    (mem / "sub").mkdir(parents=True)
    (mem / "a.md").write_text("a\n")
    (mem / "sub" / "b.md").write_text("b\n")
    spec = write_spec(tmp_path, two_repos, files=[
        {"src": str(note), "dest": "a/b/c/renamed.md"},
        {"src": str(mem), "dest": "kb/"},
        {"src": str(mem), "dest": "flat"},
    ])
    work = tmp_path / "work"
    assert cli.main(["run", str(spec), "--prompt", "hi", "--workdir", str(work)]) == 0
    assert (work / "a" / "b" / "c" / "renamed.md").read_text() == "nested\n"
    assert (work / "kb" / "mem" / "a.md").read_text() == "a\n"
    assert (work / "kb" / "mem" / "sub" / "b.md").read_text() == "b\n"
    assert (work / "flat" / "sub" / "b.md").read_text() == "b\n"
    assert len(calls) == 1


def test_fetch_places_files_in_the_cache_work_dir(tmp_path, two_repos, cache_env, capsys):
    note = tmp_path / "n.md"
    note.write_text("n\n")
    spec = write_spec(tmp_path, two_repos[:1], files=[{"src": str(note), "dest": "/m/"}])
    assert cli.main(["fetch", str(spec)]) == 0
    assert (cache_env / "work" / "t-agent" / "m" / "n.md").read_text() == "n\n"
    diagnostic_ok = bool("files[0].dest: absolute '/m/'" in capsys.readouterr().err)
    assert diagnostic_ok, 'diagnostic check failed: tests/test_run.py:404'
    bad = write_spec(tmp_path, two_repos[:1], files=[{"src": str(note), "dest": "../x"}])
    assert cli.main(["fetch", str(bad)]) == 1
    diagnostic_ok = bool("files[0].dest: '../x' resolves outside the work dir" in capsys.readouterr().err)
    assert diagnostic_ok, 'diagnostic check failed: tests/test_run.py:407'
    assert not (cache_env / "work" / "x").exists()


@pytest.mark.parametrize("loop, path", [("alpha-dir", "alpha-dir"), ("lp", "lp/alpha-dir")])
def test_repo_dir_through_a_symlink_loop_is_a_named_refusal(tmp_path, two_repos, cache_env, calls, capsys, loop, path):
    work = tmp_path / "work"
    work.mkdir()
    (work / loop).symlink_to(loop)  # a link to itself: resolving it loops
    two_repos[0]["path"] = path
    spec = write_spec(tmp_path, two_repos)
    assert cli.main(["run", str(spec), "--prompt", "hi", "--workdir", str(work)]) == 1
    err = capsys.readouterr().err
    diagnostic_ok = bool("repos[0].path: the repo directory passes through a symlink loop; refused" in err)
    assert diagnostic_ok, 'diagnostic check failed: a looping repo dir must be refused by name'
    diagnostic_ok = bool(calls == [])
    assert diagnostic_ok, 'diagnostic check failed: the harness must not run'
    assert sorted(p.name for p in work.iterdir()) == [loop]  # no repo checked out, not even beta
