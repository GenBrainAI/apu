"""The cursor harness. No network, no model: a fake `cursor-agent` on PATH records its call and answers."""

from __future__ import annotations

import json
import os
import shutil
import sys
import time
from pathlib import Path

import pytest
import yaml

from apu import cli, harness
from client_deadline_fixture import deadline_after_entry
from apu.cursor import READ_ONLY_DENY, CursorHarness, answer_from_stream
from test_codex_harness import bare_repo

pytestmark = pytest.mark.skipif(sys.platform == "win32", reason="POSIX process groups")

# Modes: ok (lists the work dir's repos), fail (exit 4), silent (exit 0, no result event), error (is_error result),
# empty (result ""), hang (+ a grandchild). It snapshots the config files while they exist (the dir is removed after).
FAKE = r'''#!{python}
import json, os, pathlib, subprocess, sys, time
home = pathlib.Path(os.environ["CURSOR_CONFIG_DIR"])
cwd = pathlib.Path.cwd()
def read(path):
    return path.read_text() if path.exists() else None
pathlib.Path(os.environ["FAKE_CURSOR_RECORD"]).write_text(json.dumps({
    "argv": sys.argv[1:], "stdin": sys.stdin.read(), "cwd": str(cwd), "home": str(home), "env": sorted(os.environ),
    "cli_config": json.loads(read(home / "cli-config.json") or "null"),
    "rule": read(cwd / ".cursor" / "rules" / "apu-context.mdc"),
    "rules": {f.name: f.read_text() for f in sorted((cwd / ".cursor" / "rules").glob("*.mdc"))},
    "mcp": json.loads(read(cwd / ".cursor" / "mcp.json") or "null")}))
mode = os.environ.get("FAKE_CURSOR_MODE", "ok")
print(json.dumps({"type": "system", "subtype": "init"}), flush=True)
if mode == "fail":
    print("cursor-agent: not logged in", file=sys.stderr); sys.exit(4)
if mode == "silent":
    sys.exit(0)
if mode == "hang":
    record = os.environ["FAKE_CURSOR_RECORD"]
    child_code = ("import os, pathlib, sys, time; "
                  "record = sys.argv[1]; "
                  "pathlib.Path(record + '.ready').write_text(str(os.getpid()))\n"
                  "while not pathlib.Path(record + '.stop').exists(): time.sleep(.01)\n")
    child = subprocess.Popen([sys.executable, "-c", child_code, record])
    pathlib.Path(record + ".child").write_text(str(child.pid))
    while not pathlib.Path(record + ".stop").exists(): time.sleep(.01)
    sys.exit(0)
answer = "\n".join(sorted(p.name for p in cwd.iterdir() if p.is_dir() and not p.name.startswith(".")))
if mode == "empty":
    answer = ""
print(json.dumps({"type": "result", "subtype": "error" if mode == "error" else "success",
                  "is_error": mode == "error", "result": "rate limited" if mode == "error" else answer}))
'''


@pytest.fixture(autouse=True)
def cache_dir(tmp_path, monkeypatch):
    monkeypatch.setenv("APU_CACHE", str(tmp_path / "cache"))


@pytest.fixture
def fake_cursor(tmp_path, monkeypatch) -> Path:
    bin_dir = tmp_path / "bin"
    bin_dir.mkdir()
    exe = bin_dir / "cursor-agent"
    exe.write_text(FAKE.replace("{python}", sys.executable))
    exe.chmod(0o755)
    record = tmp_path / "cursor-call.json"
    monkeypatch.setenv("PATH", f"{bin_dir}{os.pathsep}{os.environ['PATH']}")
    monkeypatch.setenv("FAKE_CURSOR_RECORD", str(record))
    return record


def write_spec(tmp: Path, **extra) -> Path:
    spec = {"name": "cursor-agent", "description": "two repos", "harness": {"name": "cursor"},
            "model": {"provider": "cursor", "id": "gemini-3.7-flash-low"},
            "repos": [{"url": bare_repo(tmp, "alpha"), "path": "alpha"}, {"url": bare_repo(tmp, "beta"), "path": "beta"}],
            "mcp": [{"name": "hub", "url": "https://example.invalid/mcp"}, {"name": "local", "command": "srv --flag x"}],
            "context": ["alpha/README.md"], **extra}
    path = tmp / "agent.yaml"
    path.write_text(yaml.safe_dump(spec))
    return path


def test_run_answers_through_cursor_agent_read_only_with_mcp_and_context(tmp_path, fake_cursor, capsys):
    work = tmp_path / "work"
    code = cli.main(["run", str(write_spec(tmp_path)), "--prompt", "list your repos", "--workdir", str(work)])
    out = capsys.readouterr().out
    assert code == 0 and "alpha" in out and "beta" in out
    call = json.loads(fake_cursor.read_text())
    assert call["stdin"] == "list your repos"
    argv = call["argv"]
    assert argv[:3] == ["-p", "--output-format", "stream-json"] and argv[-1:] == ["--"]
    assert argv[argv.index("--sandbox") + 1] == "enabled" and "--trust" in argv and "--approve-mcps" in argv
    assert argv[argv.index("--model") + 1] == "gemini-3.7-flash-low"
    assert Path(call["cwd"]).resolve() == work.resolve()
    # A fresh config dir per run, outside the work dir and not the host's ~/.cursor; removed afterwards.
    home = Path(call["home"])
    assert work.resolve() not in home.resolve().parents and home != Path.home() / ".cursor" and not home.exists()
    assert call["cli_config"] == {"version": 1, "approvalMode": "allowlist", "permissions": {
        "allow": ["Read(**)", "Mcp(hub:*)", "Mcp(local:*)"], "deny": ["Write(**)", "Shell(*)", "WebFetch(*)"]}}
    assert call["mcp"] == {"mcpServers": {"hub": {"url": "https://example.invalid/mcp"},
                                          "local": {"args": ["--flag", "x"], "command": "srv"}}}
    assert call["rule"].startswith("---\n") and "alwaysApply: true" in call["rule"]
    assert "`alpha/README.md`" in call["rule"] and "@" not in call["rule"]
    assert harness.GROUP_FILE_ENV not in call["env"]


def test_read_only_posture_denies_edits_and_shell_explicitly():
    # Headless cursor-agent runs edits that are merely absent from the allowlist (Ritma's probe), so the
    # read-only posture must name them in deny. Known-negative: dropping either deny entry fails here.
    assert {"Write(**)", "Shell(*)"} <= set(READ_ONLY_DENY)


def test_no_mcp_servers_means_no_mcp_file_and_no_approve(tmp_path, fake_cursor):
    assert cli.main(["run", str(write_spec(tmp_path, mcp=[])), "--prompt", "hi", "--workdir", str(tmp_path / "w")]) == 0
    call = json.loads(fake_cursor.read_text())
    assert call["mcp"] is None and "--approve-mcps" not in call["argv"]
    assert call["cli_config"]["permissions"]["allow"] == ["Read(**)"]


def test_non_cursor_model_is_not_passed(tmp_path, fake_cursor, capsys):
    spec = write_spec(tmp_path, model={"provider": "anthropic", "id": "claude-opus-5-5"})
    assert cli.main(["run", str(spec), "--prompt", "hi", "--workdir", str(tmp_path / "w")]) == 0
    assert "--model" not in json.loads(fake_cursor.read_text())["argv"]
    named = "is not a Cursor model; cursor uses its default" in capsys.readouterr().err
    assert named, "the non-Cursor model note is missing"


@pytest.mark.parametrize("server,named", [
    ({"type": "http", "url": "https://x.invalid", "headers": {"Authorization": "secret://gcp/k"}}, "headers"),
    ({"type": "sse", "url": "https://x.invalid"}, "its type is not supported"),  # field-only since 7cc59c3
])
def test_mcp_server_cursor_cannot_take_is_refused_before_it_runs(tmp_path, fake_cursor, server, named):
    mcp = tmp_path / ".mcp.json"
    mcp.write_text(json.dumps({"mcpServers": {"hub": server}}))
    with pytest.raises(harness.HarnessError, match=f"harness cursor: mcp server hub: .*{named}"):
        CursorHarness().run("hi", tmp_path, {"name": "x", "model": {}}, mcp)
    assert not fake_cursor.exists() and not (tmp_path / ".cursor").exists()  # nothing started, nothing written


def test_existing_workdir_mcp_json_is_not_merged(tmp_path, fake_cursor):
    (tmp_path / "w" / ".cursor").mkdir(parents=True)
    (tmp_path / "w" / ".cursor" / "mcp.json").write_text('{"mcpServers": {"theirs": {"command": "x"}}}')
    mcp = tmp_path / "w" / ".mcp.json"
    mcp.write_text(json.dumps({"mcpServers": {"hub": {"type": "http", "url": "https://x.invalid"}}}))
    with pytest.raises(harness.HarnessError, match="already has .cursor/mcp.json"):
        CursorHarness().run("hi", tmp_path / "w", {"name": "x", "model": {}}, mcp)
    assert not fake_cursor.exists()


def test_cursor_missing_from_path_is_named(tmp_path, monkeypatch, capsys):
    spec = write_spec(tmp_path)
    only_git = tmp_path / "only-git"
    only_git.mkdir()
    (only_git / "git").symlink_to(shutil.which("git"))
    monkeypatch.setenv("PATH", str(only_git))
    code = cli.main(["run", str(spec), "--prompt", "hi", "--workdir", str(tmp_path / "w")])
    named = "harness cursor: `cursor-agent` is not on PATH" in capsys.readouterr().err
    assert code == 1 and named, "the missing cursor-agent is not named"


@pytest.mark.parametrize("mode,message", [("fail", "exit 4: cursor-agent: not logged in"),
                                          ("silent", "exit 0 but no result event"),
                                          ("error", "harness cursor: error: rate limited"),
                                          ("empty", "exit 0 but no answer")])
def test_failed_or_empty_answer_is_an_error_not_an_empty_answer(tmp_path, fake_cursor, monkeypatch, capsys, mode, message):
    monkeypatch.setenv("FAKE_CURSOR_MODE", mode)
    code = cli.main(["run", str(write_spec(tmp_path)), "--prompt", "hi", "--workdir", str(tmp_path / "w")])
    named = message in capsys.readouterr().err
    assert code == 1 and named, f"expected the {mode} error"


def test_answer_is_the_last_result_event_and_non_json_lines_are_ignored():
    stream = "banner\n" + json.dumps({"type": "result", "result": "first"}) + "\n{broken\n" + \
        json.dumps({"type": "assistant"}) + "\n" + json.dumps({"type": "result", "result": " last \n"}) + "\n"
    assert answer_from_stream(stream)[0] == "last"
    assert answer_from_stream("no events at all")[1] is None


def test_max_seconds_stops_cursor_and_everything_it_started(tmp_path, fake_cursor, monkeypatch):
    monkeypatch.setenv("FAKE_CURSOR_MODE", "hang")
    monkeypatch.setattr(CursorHarness, "max_seconds", 2)
    mcp = tmp_path / ".mcp.json"
    mcp.write_text('{"mcpServers": {}}')
    with deadline_after_entry(fake_cursor, monkeypatch) as scene:
        with pytest.raises(harness.HarnessError, match="harness cursor: stopped after max_seconds 2"):
            CursorHarness().run("hi", tmp_path, {"name": "x", "model": {}}, mcp)
        scene.assert_clean()
