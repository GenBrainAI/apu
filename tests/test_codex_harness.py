"""The codex harness. No network, no model: a fake `codex` on PATH records its call and answers."""

from __future__ import annotations

import json
import os
import shutil
import subprocess
import sys
import time
from pathlib import Path

import pytest
import yaml

from apu import cli, harness
from client_deadline_fixture import deadline_after_entry
from apu.codex import CodexHarness, mcp_overrides
from quiet_env import QuietEnv, quiet_start

pytestmark = pytest.mark.skipif(sys.platform == "win32", reason="POSIX process groups and a shell-free stub")
GIT_ENV = QuietEnv({**os.environ, "GIT_AUTHOR_NAME": "t", "GIT_AUTHOR_EMAIL": "t@t", "GIT_COMMITTER_NAME": "t", "GIT_COMMITTER_EMAIL": "t@t"})

# Modes: ok (lists the work dir's repos, like echo), fail (exit 3), silent (exit 0, no answer), hang (+ a grandchild).
FAKE = r'''#!{python}
import json, os, pathlib, subprocess, sys, time
argv = sys.argv[1:]
pathlib.Path(os.environ["FAKE_CODEX_RECORD"]).write_text(json.dumps(
    {{"argv": argv, "stdin": sys.stdin.read(), "cwd": os.getcwd(), "env": sorted(os.environ)}}))
mode = os.environ.get("FAKE_CODEX_MODE", "ok")
answer = pathlib.Path(argv[argv.index("--output-last-message") + 1])
if mode == "fail":
    print("codex: not logged in", file=sys.stderr); sys.exit(3)
if mode == "silent":
    sys.exit(0)
if mode == "hang":
    record = os.environ["FAKE_CODEX_RECORD"]
    child_code = ("import os, pathlib, sys, time; "
                  "record = sys.argv[1]; "
                  "pathlib.Path(record + '.ready').write_text(str(os.getpid()))\n"
                  "while not pathlib.Path(record + '.stop').exists(): time.sleep(.01)\n")
    child = subprocess.Popen([sys.executable, "-c", child_code, record])
    pathlib.Path(record + ".child").write_text(str(child.pid))
    while not pathlib.Path(record + ".stop").exists(): time.sleep(.01)
    sys.exit(0)
print("thinking...", flush=True)
answer.write_text("\n".join(sorted(p.name for p in pathlib.Path.cwd().iterdir() if p.is_dir() and not p.name.startswith("."))))
'''


@pytest.fixture(autouse=True)
def cache_dir(tmp_path, monkeypatch):
    monkeypatch.setenv("APU_CACHE", str(tmp_path / "cache"))


@pytest.fixture
def fake_codex(tmp_path, monkeypatch) -> Path:
    bin_dir = tmp_path / "bin"
    bin_dir.mkdir()
    exe = bin_dir / "codex"
    exe.write_text(FAKE.format(python=sys.executable))
    exe.chmod(0o755)
    record = tmp_path / "codex-call.json"
    monkeypatch.setenv("PATH", f"{bin_dir}{os.pathsep}{os.environ['PATH']}")
    monkeypatch.setenv("FAKE_CODEX_RECORD", str(record))
    return record


def bare_repo(tmp: Path, name: str) -> str:
    src = tmp / f"{name}-src"
    src.mkdir()
    (src / "README.md").write_text(f"{name}\n")
    with quiet_start():
        for cmd in (["init", "-q", "-b", "main"], ["add", "."], ["commit", "-q", "-m", "init"]):
            subprocess.run(["git", *cmd], cwd=src, check=True, env=GIT_ENV)
    bare = tmp / f"{name}.git"
    with quiet_start():
        subprocess.run(["git", "clone", "-q", "--bare", str(src), str(bare)], check=True)
    return bare.as_uri()


def write_spec(tmp: Path, **extra) -> Path:
    spec = {"name": "codex-agent", "description": "two repos", "harness": {"name": "codex"},
            "model": {"provider": "openai", "id": "gpt-5-codex"},
            "repos": [{"url": bare_repo(tmp, "alpha"), "path": "alpha"}, {"url": bare_repo(tmp, "beta"), "path": "beta"}],
            "mcp": [{"name": "hub", "url": "https://example.invalid/mcp"}, {"name": "local", "command": "srv --flag x"}],
            "context": ["alpha/README.md"], **extra}
    path = tmp / "agent.yaml"
    path.write_text(yaml.safe_dump(spec))
    return path


def test_run_answers_through_codex_exec_read_only_with_mcp_and_context(tmp_path, fake_codex, capsys):
    work = tmp_path / "work"
    code = cli.main(["run", str(write_spec(tmp_path)), "--prompt", "list your repos", "--workdir", str(work)])
    out = capsys.readouterr().out
    assert code == 0
    assert "alpha" in out and "beta" in out  # both repos named, from the work dir codex ran in
    call = json.loads(fake_codex.read_text())
    assert call["stdin"] == "list your repos"
    argv = call["argv"]
    assert argv[0] == "exec" and argv[-2:] == ["--", "-"]
    assert argv[argv.index("--sandbox") + 1] == "read-only" and "--skip-git-repo-check" in argv
    assert argv[argv.index("--model") + 1] == "gpt-5-codex"
    overrides = [argv[i + 1] for i, a in enumerate(argv) if a == "-c"]
    assert overrides == ['mcp_servers.hub.url="https://example.invalid/mcp"',
                         'mcp_servers.local.args=["--flag", "x"]', 'mcp_servers.local.command="srv"']
    assert Path(call["cwd"]).resolve() == work.resolve()
    answer = Path(argv[argv.index("--output-last-message") + 1])
    assert work.resolve() not in answer.resolve().parents  # the answer file never lands in the work dir
    agents = (work / "AGENTS.md").read_text()
    assert "`alpha/README.md`" in agents and "@" not in agents  # codex does not expand CLAUDE.md @ imports
    assert harness.GROUP_FILE_ENV not in call["env"]


def test_non_openai_model_is_not_passed_to_codex(tmp_path, fake_codex, capsys):
    spec = write_spec(tmp_path, model={"provider": "anthropic", "id": "claude-opus-5-5"})
    assert cli.main(["run", str(spec), "--prompt", "hi", "--workdir", str(tmp_path / "w")]) == 0
    assert "--model" not in json.loads(fake_codex.read_text())["argv"]
    named = "is not an OpenAI model; codex uses its default" in capsys.readouterr().err
    assert named, "the non-OpenAI model note is missing"


def test_existing_agents_md_is_not_overwritten(tmp_path, fake_codex):
    (tmp_path / "w" / "repo").mkdir(parents=True)
    (tmp_path / "w" / "AGENTS.md").write_text("the agent's own\n")
    spec = yaml.safe_load(write_spec(tmp_path).read_text())
    mcp = tmp_path / "w" / ".mcp.json"
    mcp.write_text('{"mcpServers": {}}')
    CodexHarness().run("hi", tmp_path / "w", spec, mcp)
    assert (tmp_path / "w" / "AGENTS.md").read_text() == "the agent's own\n"


@pytest.mark.parametrize("server,named", [
    ({"type": "http", "url": "https://x.invalid", "headers": {"Authorization": "secret://gcp/k"}}, "headers"),
    ({"type": "sse", "url": "https://x.invalid"}, "its type is not supported"),  # field-only since 7cc59c3
])
def test_mcp_server_codex_cannot_take_is_refused_before_codex_runs(tmp_path, fake_codex, server, named):
    mcp = tmp_path / ".mcp.json"
    mcp.write_text(json.dumps({"mcpServers": {"hub": server}}))
    with pytest.raises(harness.HarnessError, match=f"mcp server hub: .*{named}"):
        CodexHarness().run("hi", tmp_path, {"name": "x", "model": {}}, mcp)
    assert not fake_codex.exists()  # known-negative: codex never started


def test_mcp_name_cannot_escape_its_table(tmp_path):
    mcp = tmp_path / ".mcp.json"
    mcp.write_text(json.dumps({"mcpServers": {"a.b": {"type": "http", "url": "https://x.invalid"}}}))
    with pytest.raises(harness.HarnessError, match="name must be"):
        mcp_overrides(mcp)


def test_codex_missing_from_path_is_named(tmp_path, monkeypatch, capsys):
    spec = write_spec(tmp_path)
    only_git = tmp_path / "only-git"  # git for the work dir, and no codex anywhere on PATH
    only_git.mkdir()
    (only_git / "git").symlink_to(shutil.which("git"))
    monkeypatch.setenv("PATH", str(only_git))
    code = cli.main(["run", str(spec), "--prompt", "hi", "--workdir", str(tmp_path / "w")])
    named = "harness codex: `codex` is not on PATH" in capsys.readouterr().err
    assert code == 1 and named, "the missing codex is not named"


@pytest.mark.parametrize("mode,message", [("fail", "exit 3: codex: not logged in"), ("silent", "exit 0 but no answer")])
def test_failed_or_empty_codex_answer_is_an_error_not_an_empty_answer(tmp_path, fake_codex, monkeypatch, capsys, mode, message):
    monkeypatch.setenv("FAKE_CODEX_MODE", mode)
    code = cli.main(["run", str(write_spec(tmp_path)), "--prompt", "hi", "--workdir", str(tmp_path / "w")])
    named = message in capsys.readouterr().err
    assert code == 1 and named, f"expected the {mode} error"


def test_max_seconds_stops_codex_and_everything_it_started(tmp_path, fake_codex, monkeypatch):
    monkeypatch.setenv("FAKE_CODEX_MODE", "hang")
    monkeypatch.setattr(CodexHarness, "max_seconds", 2)
    mcp = tmp_path / ".mcp.json"
    mcp.write_text('{"mcpServers": {}}')
    with deadline_after_entry(fake_codex, monkeypatch) as scene:
        # quiet_start outside pytest.raises: a failed start of the codex child (an OSError, not the
        # HarnessError expected here) must not render apu's child_env local under -l.
        with quiet_start(), pytest.raises(harness.HarnessError, match="harness codex: stopped after max_seconds 2"):
            CodexHarness().run("hi", tmp_path, {"name": "x", "model": {}}, mcp)
        scene.assert_clean()
