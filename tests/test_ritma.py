"""Tests for `harness: {name: ritma, manifest: ...}` (G019). No network, no model.

`claude` is a fake on PATH that records each call (argv, cwd) and answers in claude's JSON
shape. `ritma` is the real builder (`python -m ritma`, skipped when it is not installed) or a
fake on `APU_RITMA` for the plumbing."""

from __future__ import annotations

import json
import os
import shutil
import subprocess
import sys
from pathlib import Path

import pytest
import yaml

from apu import cli, harness

from test_run import bare_repo, write_spec

ROOT = Path(__file__).resolve().parent.parent
MANIFESTS = ROOT / "apu" / "examples" / "harness"  # shipped in the wheel (J13)

FAKE_CLAUDE = """#!{python}
import json, os, sys
from pathlib import Path
system_prompt = None
if "--system-prompt-file" in sys.argv:
    system_prompt = Path(sys.argv[sys.argv.index("--system-prompt-file") + 1]).read_text(encoding="utf-8")
with open({log!r}, "a") as fh:
    fh.write(json.dumps({{"argv": sys.argv[1:], "cwd": os.getcwd(), "stdin": sys.stdin.read(), "system_prompt": system_prompt}}) + "\\n")
if os.environ.get("FAKE_CLAUDE_WAIT"):
    import pathlib, time
    record = pathlib.Path({log!r})
    pathlib.Path(str(record) + ".child").write_text(str(os.getpid()))
    pathlib.Path(str(record) + ".ready").write_text(str(os.getpid()))
    while not pathlib.Path(str(record) + ".stop").exists():
        time.sleep(.01)
    sys.exit(0)
print(json.dumps({{"type": "result", "is_error": False, "result": "fake answer"}}))
"""


@pytest.fixture(autouse=True)
def cache_dir(tmp_path, monkeypatch) -> Path:
    root = tmp_path / "cache"
    monkeypatch.setenv("APU_CACHE", str(root))
    return root


@pytest.fixture
def claude_calls(tmp_path, monkeypatch) -> Path:
    """A fake `claude` first on PATH; returns its call log (absent until the first call)."""
    bindir = tmp_path / "bin"
    bindir.mkdir()
    log = tmp_path / "claude-calls.jsonl"
    script = bindir / "claude"
    script.write_text(FAKE_CLAUDE.format(python=sys.executable, log=str(log)))
    script.chmod(0o755)
    monkeypatch.setenv("PATH", f"{bindir}{os.pathsep}{os.environ['PATH']}")
    return log


def test_fake_claude_records_no_prompt_when_the_flag_is_absent(tmp_path, claude_calls):
    """The fake records system_prompt=None for a run without --system-prompt-file, rather than raising (#120 CSO NIT)."""
    done = subprocess.run([str(tmp_path / "bin" / "claude"), "-p"], input="hi", text=True, capture_output=True, timeout=60)  # launch: the fake claude the claude_calls fixture wrote, run once without --system-prompt-file
    diagnostic_ok = bool(done.returncode == 0)
    assert diagnostic_ok, 'diagnostic check failed: the fake claude exited non-zero without --system-prompt-file'
    recorded = calls(claude_calls)
    diagnostic_ok = bool(len(recorded) == 1 and recorded[0]["system_prompt"] is None and recorded[0]["stdin"] == "hi")
    assert diagnostic_ok, 'diagnostic check failed: the fake did not record system_prompt=None'


def calls(log: Path) -> list[dict]:
    return [json.loads(line) for line in log.read_text().splitlines()] if log.exists() else []


def flag(argv: list[str], name: str) -> str | None:
    return argv[argv.index(name) + 1] if name in argv else None


@pytest.fixture
def real_ritma(monkeypatch):
    pytest.importorskip("ritma.build", reason="ritma is not installed (optional integration: the separate ritma package/CLI)")
    monkeypatch.setenv("APU_RITMA", f"{sys.executable} -m ritma")


@pytest.fixture
def fake_ritma(tmp_path, monkeypatch):
    """`APU_RITMA` -> a fake that prints the config in ritma-config.json, or fails with ritma-stderr.txt."""
    script = tmp_path / "fake-ritma"
    script.write_text(
        f"#!{sys.executable}\n"
        "import pathlib, sys\n"
        f"d = pathlib.Path({str(tmp_path)!r})\n"
        "err = d / 'ritma-stderr.txt'\n"
        "if err.exists():\n"
        "    sys.stderr.write(err.read_text()); sys.exit(1)\n"
        "sys.stdout.write((d / 'ritma-config.json').read_text())\n"
    )
    script.chmod(0o755)
    monkeypatch.setenv("APU_RITMA", str(script))

    def set_config(config: dict | None = None, stderr: str | None = None) -> None:
        if stderr is not None:
            (tmp_path / "ritma-stderr.txt").write_text(stderr)
        else:
            (tmp_path / "ritma-config.json").write_text(json.dumps(config))

    return set_config


from ritma_fixture import CONFIG


@pytest.fixture
def repo(tmp_path) -> list[dict]:
    return [{"url": bare_repo(tmp_path, "alpha", {"a.txt": "a"}), "path": "alpha"}]


def ritma_spec(tmp_path: Path, repos: list[dict], manifest: str | Path, **extra) -> Path:
    return write_spec(tmp_path, repos, harness={"name": "ritma", "manifest": str(manifest)}, **extra)


# --- validate ------------------------------------------------------------------


def test_ritma_harness_needs_a_manifest(tmp_path, repo, capsys):
    spec = write_spec(tmp_path, repo, harness={"name": "ritma"})
    assert cli.main(["validate", str(spec)]) == 1
    diagnostic_ok = bool(capsys.readouterr().err.startswith("harness.manifest: required when name is ritma"))
    assert diagnostic_ok, 'diagnostic check failed: tests/test_ritma.py:121'


def test_harness_with_manifest_validates(tmp_path, repo, capsys):
    spec = ritma_spec(tmp_path, repo, "h.yaml")
    assert cli.main(["validate", str(spec)]) == 0


def test_override_to_ritma_without_manifest_refused(tmp_path, repo, claude_calls, capsys):
    spec = write_spec(tmp_path, repo)  # harness: echo
    assert cli.main(["run", str(spec), "--harness", "ritma", "--prompt", "hi"]) == 1
    diagnostic_ok = bool("harness.manifest: required for harness ritma" in capsys.readouterr().err)
    assert diagnostic_ok, 'diagnostic check failed: tests/test_ritma.py:132'
    diagnostic_ok = bool(calls(claude_calls) == [])
    assert diagnostic_ok, 'diagnostic check failed: tests/test_ritma.py:133'


# --- the run config becomes claude flags (fake ritma) ----------------------------


def test_run_config_becomes_claude_flags_and_mcp(tmp_path, repo, claude_calls, fake_ritma, capsys):
    fake_ritma(CONFIG)
    spec = ritma_spec(tmp_path, repo, "h.yaml", mcp=[{"name": "hub", "url": "https://example.invalid/mcp"}])
    work = tmp_path / "work"
    assert cli.main(["run", str(spec), "--prompt", "hi", "--workdir", str(work)]) == 0
    out = capsys.readouterr().out.splitlines()
    assert out[0] == "fake answer"
    assert out[-1].startswith("TIMING create->answer ")
    [call] = calls(claude_calls)
    argv = call["argv"]
    assert Path(call["cwd"]) == work
    assert argv[0] == "-p"
    assert "hi" not in argv
    assert call["stdin"] == "hi"
    assert flag(argv, "--tools") == "Read,Edit"
    assert flag(argv, "--allowedTools") == "Read,Edit,mcp__github"
    assert flag(argv, "--disallowedTools") == "Bash"
    assert "--system-prompt" not in argv
    assert not Path(flag(argv, "--system-prompt-file")).exists()
    diagnostic_ok = bool(call["system_prompt"] == CONFIG["system_prompt"] == "Be brief.")  # the content, not only the flag
    assert diagnostic_ok, 'diagnostic check failed: the recorded system prompt is not the config prompt'
    assert flag(argv, "--max-turns") == "3"
    assert flag(argv, "--max-budget-usd") == "0.25"
    assert flag(argv, "--model") == "claude-opus-5-5"  # agent.yaml model wins over the manifest's route
    assert flag(argv, "--setting-sources") == "project"  # host user settings do not widen the tools
    assert "--strict-mcp-config" in argv
    servers = json.loads((work / ".mcp.json").read_text())["mcpServers"]
    diagnostic_ok = bool(servers == {"github": CONFIG["mcp_servers"]["github"], "hub": {"type": "http", "url": "https://example.invalid/mcp"}})
    assert diagnostic_ok, 'diagnostic check failed: tests/test_ritma.py:161'


def test_no_tools_disables_every_tool(tmp_path, repo, claude_calls, fake_ritma):
    fake_ritma({**CONFIG, "tools": [], "allowed_tools": [], "disallowed_tools": []})
    assert cli.main(["run", str(ritma_spec(tmp_path, repo, "h.yaml")), "--prompt", "hi"]) == 0
    argv = calls(claude_calls)[0]["argv"]
    assert flag(argv, "--tools") == ""
    assert "--allowedTools" not in argv and "--disallowedTools" not in argv


def test_ritma_refusal_stops_run_before_repos_and_claude(tmp_path, repo, claude_calls, fake_ritma, cache_dir, capsys):
    fake_ritma(stderr="tools[0].id: not in the vetted registry; known tools: bash\n")
    work = tmp_path / "work"
    assert cli.main(["run", str(ritma_spec(tmp_path, repo, "h.yaml")), "--prompt", "hi", "--workdir", str(work)]) == 1
    diagnostic_ok = bool(capsys.readouterr().err == "harness.manifest: tools[0].id: not in the vetted registry; known tools: bash\n")
    assert diagnostic_ok, 'diagnostic check failed: tests/test_ritma.py:176'
    diagnostic_ok = bool(calls(claude_calls) == [])
    assert diagnostic_ok, 'diagnostic check failed: tests/test_ritma.py:177'
    assert not work.exists() and not cache_dir.exists()


def test_config_for_another_target_refused(tmp_path, repo, claude_calls, fake_ritma, capsys):
    fake_ritma({**CONFIG, "target": "codex"})
    assert cli.main(["run", str(ritma_spec(tmp_path, repo, "h.yaml")), "--prompt", "hi"]) == 1
    diagnostic_ok = bool("harness.manifest: ritma build printed a config this apu does not read" in capsys.readouterr().err)
    assert diagnostic_ok, 'diagnostic check failed: tests/test_ritma.py:184'
    diagnostic_ok = bool(calls(claude_calls) == [])
    assert diagnostic_ok, 'diagnostic check failed: tests/test_ritma.py:185'


@pytest.mark.skipif(sys.platform == "win32", reason="POSIX client harness")
def test_max_seconds_stops_claude(tmp_path, repo, claude_calls, fake_ritma, monkeypatch, capsys):
    from client_deadline_fixture import deadline_after_entry
    fake_ritma({**CONFIG, "limits": {"max_seconds": 1}})
    monkeypatch.setenv("FAKE_CLAUDE_WAIT", "1")
    path = ritma_spec(tmp_path, repo, "h.yaml")
    with deadline_after_entry(claude_calls, monkeypatch) as scene:
        assert cli.main(["run", str(path), "--prompt", "hi"]) == 1
        diagnostic_ok = bool("stopped after max_seconds 1" in capsys.readouterr().err)
        assert diagnostic_ok, 'diagnostic check failed: tests/test_ritma.py:192'
        assert len(calls(claude_calls)) == 1
        scene.assert_clean()


def test_ritma_not_installed_named(tmp_path, repo, claude_calls, monkeypatch, capsys):
    monkeypatch.setenv("APU_RITMA", str(tmp_path / "no-such-ritma"))
    assert cli.main(["run", str(ritma_spec(tmp_path, repo, "h.yaml")), "--prompt", "hi"]) == 1
    diagnostic_ok = bool("is not on PATH (install ritma, or set APU_RITMA)" in capsys.readouterr().err)
    assert diagnostic_ok, 'diagnostic check failed: tests/test_ritma.py:199'
    diagnostic_ok = bool(calls(claude_calls) == [])
    assert diagnostic_ok, 'diagnostic check failed: tests/test_ritma.py:200'


# --- effort, permission_mode, agents (Ritma bench) -------------------------------

AGENTS = {"explorer": {"description": "Finds code.", "prompt": "You explore.", "tools": ["Read", "Glob"]},
          "helper": {"description": "Helps.", "prompt": "You help."}}


def test_effort_plan_and_agents_become_claude_flags(tmp_path, repo, claude_calls, fake_ritma):
    # Real Ritma compiles an agent only when its tools are within the session's: the session holds Glob too.
    fake_ritma({**CONFIG, "tools": ["Read", "Edit", "Glob"], "effort": "high", "permission_mode": "plan", "agents": AGENTS})
    assert cli.main(["run", str(ritma_spec(tmp_path, repo, "h.yaml")), "--prompt", "hi"]) == 0
    argv = calls(claude_calls)[0]["argv"]
    assert flag(argv, "--effort") == "high"
    assert flag(argv, "--permission-mode") == "plan"
    assert json.loads(flag(argv, "--agents")) == AGENTS
    assert argv.count("--effort") == argv.count("--permission-mode") == argv.count("--agents") == 1


@pytest.mark.parametrize("extra", [{}, {"effort": None, "permission_mode": None, "agents": None},
                                   {"effort": None, "permission_mode": None, "agents": {}}],
                         ids=["absent", "null", "no-agents"])
def test_absent_or_null_new_keys_add_no_flag(tmp_path, repo, claude_calls, fake_ritma, extra):
    fake_ritma({**CONFIG, **extra})
    assert cli.main(["run", str(ritma_spec(tmp_path, repo, "h.yaml")), "--prompt", "hi"]) == 0
    argv = calls(claude_calls)[0]["argv"]
    assert not {"--effort", "--permission-mode", "--agents"} & set(argv)


@pytest.mark.parametrize("extra, named", [
    ({"effort": 3}, "effort: must be one of"),
    ({"effort": ""}, "effort: must be one of"),
    ({"effort": ["high"]}, "effort: must be one of"),
    ({"permission_mode": "bypassPermissions"}, "permission_mode: must be one of"),
    ({"permission_mode": True}, "permission_mode: must be one of"),
    ({"agents": [{"description": "d", "prompt": "p"}]}, "agents: must be a mapping"),
    ({"agents": "explorer"}, "agents: must be a mapping"),
    ({"agents": {"x": "You help."}}, "agents.x: must be a mapping"),
    ({"agents": {"x": {"description": "d"}}}, "agents.x.prompt: must be a non-empty string"),
    ({"agents": {"x": {"description": 1, "prompt": "p"}}}, "agents.x.description: must be a non-empty string"),
    ({"agents": {"x": {"description": "d", "prompt": "p", "tools": "Read"}}}, "agents.x.tools: must be a list of strings"),
    ({"agents": {"x": {"description": "d", "prompt": "p", "permissionMode": "bypassPermissions"}}},
     "agents.x: unknown field(s) permissionMode"),
])
def test_wrong_typed_new_key_refused_before_claude(tmp_path, repo, claude_calls, fake_ritma, cache_dir, capsys, extra, named):
    """KN per key: a wrong-typed value is refused by name, never dropped; nothing is fetched and claude never runs."""
    fake_ritma({**CONFIG, **extra})
    work = tmp_path / "work"
    assert cli.main(["run", str(ritma_spec(tmp_path, repo, "h.yaml")), "--prompt", "hi", "--workdir", str(work)]) == 1
    err = capsys.readouterr().err
    diagnostic_ok = bool(f"ritma config {named}" in err and "refused" in err)
    assert diagnostic_ok, 'diagnostic check failed: tests/test_ritma.py:wrong-typed-named'
    diagnostic_ok = bool(calls(claude_calls) == [])
    assert diagnostic_ok, 'diagnostic check failed: tests/test_ritma.py:wrong-typed-no-claude'
    assert not work.exists() and not cache_dir.exists()


def test_real_build_new_keys_become_flags(real_ritma):
    """The real builder's shapes (Ritma bench) are what ritma_run_flags reads; skipped before bench."""
    from ritma.build import build
    from ritma.loader import load
    data, problems = load("name: s\nbase: claude-code\nplanner: {mode: plan_mode}\nsubagents:\n"
                        "  - {name: helper, provider: fresh, description: Helps., prompt: You help.}\n")
    assert not problems
    config, problems = build(data)
    assert not problems
    if "agents" not in config:
        pytest.skip("installed ritma predates effort/permission_mode/agents")
    argv = harness.ritma_run_flags(config)
    assert flag(argv, "--effort") == config["effort"] == "high"
    assert flag(argv, "--permission-mode") == "plan"
    assert json.loads(flag(argv, "--agents")) == config["agents"] and "helper" in config["agents"]


# --- the real builder -----------------------------------------------------------


def test_example_agent_builds_its_manifest(real_ritma, monkeypatch):
    """The main example, switched to the optional Ritma harness as README.md says."""
    spec = yaml.safe_load((ROOT / "examples" / "maintainer.yaml").read_text())
    assert spec["harness"]["name"] == "claude-code"  # the example itself needs no Ritma
    spec["harness"] = {"name": "ritma", "manifest": "harness/maintainer.yaml"}
    h = harness.get_harness("ritma")
    monkeypatch.chdir("/")  # the manifest path resolves against the yaml's directory, not cwd
    h.prepare(spec, ROOT / "examples")
    assert h.config["name"] == "maintainer" and h.config["target"] == "claude-code"


def test_editor_and_no_edit_change_only_the_tools(tmp_path, repo, claude_calls, real_ritma, capsys):
    argvs = {}
    for name in ("editor", "no-edit"):
        spec = ritma_spec(tmp_path, repo, MANIFESTS / f"{name}.yaml")
        diagnostic_ok = bool(cli.main(["run", str(spec), "--prompt", "add a line to a.txt"]) == 0)
        assert diagnostic_ok, 'diagnostic check failed: tests/test_ritma.py:221'
        argvs[name] = calls(claude_calls)[-1]["argv"]
    editor, no_edit = calls(claude_calls)
    assert editor["system_prompt"] == no_edit["system_prompt"] != ""
    # Ritma's registry names, checked against Claude Code 2.1.318's init tool list (no LS or MultiEdit there).
    assert flag(argvs["editor"], "--tools") == "Read,Glob,Edit,NotebookEdit,Write"
    assert flag(argvs["no-edit"], "--tools") == "Read,Glob"
    assert flag(argvs["no-edit"], "--allowedTools") == "Read,Glob"

    def rest(argv: list[str]) -> list[str]:
        out, skip = [], False
        for i, a in enumerate(argv):
            if skip:
                skip = False
            # Generated config/prompt paths are unique to each run.
            elif a in ("--tools", "--allowedTools", "--mcp-config", "--system-prompt-file"):
                skip = True
            else:
                out.append(a)
        return out

    diagnostic_ok = bool(rest(argvs["editor"]) == rest(argvs["no-edit"]))
    assert diagnostic_ok, 'diagnostic check failed: tests/test_ritma.py:238'


def test_invalid_manifest_stops_apu_run_before_any_model_call(tmp_path, repo, claude_calls, real_ritma, cache_dir, capsys):
    """G019 acceptance 2 (KN): naming the manifest field; claude is never called."""
    manifest = tmp_path / "bad.yaml"
    manifest.write_text((MANIFESTS / "editor.yaml").read_text().replace("{id: edit_file}", "{id: edit_anything}"))
    work = tmp_path / "work"
    assert cli.main(["run", str(ritma_spec(tmp_path, repo, "bad.yaml")), "--prompt", "hi", "--workdir", str(work)]) == 1
    err = capsys.readouterr().err
    diagnostic_ok = bool(err.startswith("harness.manifest: tools[2].id: not in the vetted registry"))
    assert diagnostic_ok, 'diagnostic check failed: tests/test_ritma.py:261'
    diagnostic_ok = bool(calls(claude_calls) == [])
    assert diagnostic_ok, 'diagnostic check failed: tests/test_ritma.py:249'
    assert not work.exists() and not cache_dir.exists()  # nothing fetched or prepared either


def test_control_valid_manifest_does_call_claude(tmp_path, repo, claude_calls, real_ritma, capsys):
    """Control for the KN: the same fake records a call when the manifest is valid."""
    (tmp_path / "good.yaml").write_text((MANIFESTS / "editor.yaml").read_text())
    assert cli.main(["run", str(ritma_spec(tmp_path, repo, "good.yaml")), "--prompt", "hi"]) == 0
    assert len(calls(claude_calls)) == 1


def test_code_in_manifest_is_refused_and_never_runs(tmp_path, repo, claude_calls, real_ritma, capsys):
    sentinel = tmp_path / "sentinel"
    (tmp_path / "evil.yaml").write_text(f"name: x\nbase: minimal\nprompt:\n  system: !!python/object/apply:os.system ['touch {sentinel}']\n")
    assert cli.main(["run", str(ritma_spec(tmp_path, repo, "evil.yaml")), "--prompt", "hi"]) == 1
    diagnostic_ok = bool(capsys.readouterr().err.startswith("harness.manifest: prompt.system: YAML tag !!python/object/apply:os.system is not allowed"))
    assert diagnostic_ok, 'diagnostic check failed: tests/test_ritma.py:264'
    assert not sentinel.exists()
    diagnostic_ok = bool(calls(claude_calls) == [])
    assert diagnostic_ok, 'diagnostic check failed: tests/test_ritma.py:266'


def test_missing_manifest_named(tmp_path, repo, claude_calls, real_ritma, capsys):
    assert cli.main(["run", str(ritma_spec(tmp_path, repo, "absent.yaml")), "--prompt", "hi"]) == 1
    diagnostic_ok = bool("harness.manifest: " in capsys.readouterr().err and calls(claude_calls) == [])
    assert diagnostic_ok, 'diagnostic check failed: tests/test_ritma.py:271'


@pytest.mark.parametrize("sandbox", ["{tier: full, network: none, approval: never}",
                                     "{tier: workspace_write, network: open, approval: never}"],
                         ids=["network-none", "tier-workspace-write"])
def test_real_ritma_patch_restricting_the_sandbox_is_still_refused(tmp_path, repo, claude_calls, real_ritma, capsys, sandbox):
    """Ritma option (a): its claude-code base is unconfined, but a manifest patch may still restrict the sandbox.
    claude-code cannot enforce that, so the gate must refuse it before claude starts, whatever the Ritma version."""
    (tmp_path / "restricted.yaml").write_text(f"name: r\nbase: claude-code\nsandbox: {sandbox}\n")
    assert cli.main(["run", str(ritma_spec(tmp_path, repo, "restricted.yaml")), "--prompt", "hi"]) == 1
    refused = "refused" in capsys.readouterr().err
    never_ran = not calls(claude_calls)
    assert refused and never_ran, "a restricting sandbox patch must be refused before claude runs"


# --- review A6: effort is an enum; an agent's tools are within the session's -----------------------------------


@pytest.mark.parametrize("effort", ["turbo", "HIGH", " high"])
def test_effort_outside_the_enum_is_refused(tmp_path, repo, claude_calls, fake_ritma, capsys, effort):
    fake_ritma({**CONFIG, "effort": effort})
    assert cli.main(["run", str(ritma_spec(tmp_path, repo, "h.yaml")), "--prompt", "hi"]) == 1
    named = "ritma config effort: must be one of" in capsys.readouterr().err
    never_ran = not calls(claude_calls)
    assert named and never_ran, "an effort outside low|medium|high|max must be refused before claude"


def test_agent_tools_outside_the_session_are_refused(tmp_path, repo, claude_calls, fake_ritma, capsys):
    fake_ritma({**CONFIG, "agents": {"x": {"description": "d", "prompt": "p", "tools": ["Read", "Bash"]}}})
    assert cli.main(["run", str(ritma_spec(tmp_path, repo, "h.yaml")), "--prompt", "hi"]) == 1
    named = "agents.x.tools" in capsys.readouterr().err
    never_ran = not calls(claude_calls)
    assert named and never_ran, "an agent may not hold a tool the session lacks"
