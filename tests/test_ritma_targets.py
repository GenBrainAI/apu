"""The ritma harness for the codex and cursor targets. Fake ritma, codex and cursor-agent executables; no model,
no network. The configs the fake ritma prints are REAL `ritma build` output (review A3): see FIXTURES."""

from __future__ import annotations

import json
import os
import sys
from pathlib import Path

import pytest
import yaml

from apu import cli
from test_codex_harness import FAKE as CODEX, bare_repo
from test_cursor_harness import FAKE as CURSOR

pytestmark = pytest.mark.skipif(sys.platform == "win32", reason="POSIX stubs")

# Generated with `ritma build <manifest> --base <target>` at Ritma 0990609 (cursor-target branch). Each
# daae936-<target>.json is built from the daae936-<target>-manifest.yaml beside it; the *-reviewer-restricted.json
# files are Ritma's own examples/<target>-reviewer.yaml, which declare sandbox restrictions. Regenerate on a Ritma
# shape change, never edit by hand.
FIXTURES = Path(__file__).parent / "fixtures" / "ritma"
RITMA_SHA = "0990609"


def fixture(name: str) -> dict:
    return json.loads((FIXTURES / f"{RITMA_SHA}-{name}.json").read_text())


CODEX_CONFIG = fixture("codex")
CURSOR_CONFIG = fixture("cursor")


@pytest.fixture(autouse=True)
def env(tmp_path, monkeypatch):
    monkeypatch.setenv("APU_CACHE", str(tmp_path / "cache"))
    bin_dir = tmp_path / "bin"
    bin_dir.mkdir()
    (bin_dir / "codex").write_text(CODEX.format(python=sys.executable))
    (bin_dir / "cursor-agent").write_text(CURSOR.replace("{python}", sys.executable))
    ritma = bin_dir / "fake-ritma"
    ritma.write_text(f"#!{sys.executable}\nimport json, pathlib, sys\nd = pathlib.Path({str(tmp_path)!r})\n"
                     "(d / 'ritma-argv.json').write_text(json.dumps(sys.argv[1:]))\n"
                     "sys.stdout.write((d / 'ritma-config.json').read_text())\n")
    for exe in bin_dir.iterdir():
        exe.chmod(0o755)
    monkeypatch.setenv("PATH", f"{bin_dir}{os.pathsep}{os.environ['PATH']}")
    monkeypatch.setenv("APU_RITMA", str(ritma))
    monkeypatch.setenv("FAKE_CODEX_RECORD", str(tmp_path / "codex-call.json"))
    monkeypatch.setenv("FAKE_CURSOR_RECORD", str(tmp_path / "cursor-call.json"))


def spec(tmp: Path, config: dict | None, target: str | None, **extra) -> Path:
    if config is not None:
        (tmp / "ritma-config.json").write_text(json.dumps(config))
    harness = {"name": "ritma", "manifest": "h.yaml", **({"target": target} if target else {})}
    path = tmp / "agent.yaml"
    path.write_text(yaml.safe_dump({"name": "rt", "model": {"provider": "anthropic", "id": "claude-test"},
                                    "harness": harness, "repos": [{"url": bare_repo(tmp, "alpha"), "path": "alpha"}],
                                    **extra}))
    return path


def run(tmp: Path, path: Path) -> int:
    return cli.main(["run", str(path), "--prompt", "list your repos", "--workdir", str(tmp / "work")])


def opt(argv: list[str], name: str) -> str:
    return argv[argv.index(name) + 1]


def overrides(argv: list[str]) -> list[str]:
    return [argv[i + 1] for i, a in enumerate(argv) if a == "-c"]


def test_codex_target_runs_codex_exec_as_the_config_says(tmp_path, capsys):
    assert run(tmp_path, spec(tmp_path, CODEX_CONFIG, "codex")) == 0
    assert "alpha" in capsys.readouterr().out
    assert json.loads((tmp_path / "ritma-argv.json").read_text())[-2:] == ["--base", "codex"]
    call = json.loads((tmp_path / "codex-call.json").read_text())
    assert call["stdin"] == "list your repos"
    argv = call["argv"]
    assert argv[0] == "exec" and argv[-2:] == ["--", "-"]
    for isolation in ("--ephemeral", "--ignore-user-config", "--ignore-rules", "--strict-config", "--skip-git-repo-check"):
        assert isolation in argv
    want = CODEX_CONFIG
    assert opt(argv, "--sandbox") == want["sandbox_mode"] and opt(argv, "--model") == want["model"]
    assert [argv[i + 1] for i, a in enumerate(argv) if a == "--disable"] == want["disabled_features"]
    mcp = [f"mcp_servers.{name}.{key}={json.dumps(value)}" for name, server in want["mcp_servers"].items()
           for key, value in sorted(server.items())]
    assert overrides(argv) == [f"{k}={json.dumps(v)}" for k, v in want["config"].items()] + mcp + [
        'approval_policy="never"', 'developer_instructions=' + json.dumps(CODEX_CONFIG['system_prompt'])]


def test_cursor_target_runs_cursor_agent_with_the_configs_files(tmp_path, capsys):
    assert run(tmp_path, spec(tmp_path, CURSOR_CONFIG, "cursor")) == 0
    assert "alpha" in capsys.readouterr().out
    assert json.loads((tmp_path / "ritma-argv.json").read_text())[-2:] == ["--base", "cursor"]
    call = json.loads((tmp_path / "cursor-call.json").read_text())
    assert call["stdin"] == "list your repos"
    argv = call["argv"]
    assert opt(argv, "--sandbox") == CURSOR_CONFIG["sandbox"] and opt(argv, "--model") == CURSOR_CONFIG["model"]
    assert "--approve-mcps" in argv and "--mode" not in argv and argv[-1:] == ["--"]
    # The manifest's permissions verbatim; never widened.
    assert call["cli_config"] == {"version": 1, "permissions": CURSOR_CONFIG["permissions"], "approvalMode": "allowlist"}
    assert call["rules"]["ritma.mdc"].endswith("alwaysApply: true\n---\n" + CURSOR_CONFIG["system_prompt"] + "\n")
    assert call["mcp"] == {"mcpServers": CURSOR_CONFIG["mcp_servers"]}


def test_cursor_plan_mode_is_passed(tmp_path):
    assert run(tmp_path, spec(tmp_path, {**CURSOR_CONFIG, "mode": "plan"}, "cursor")) == 0
    assert opt(json.loads((tmp_path / "cursor-call.json").read_text())["argv"], "--mode") == "plan"


def test_default_target_is_claude_code(tmp_path):
    spec(tmp_path, {**CODEX_CONFIG}, None)  # claude-code is asked for; the printed codex config is refused
    assert run(tmp_path, tmp_path / "agent.yaml") == 1
    assert json.loads((tmp_path / "ritma-argv.json").read_text())[-2:] == ["--base", "claude-code"]


REFUSALS = [
    # read-only: APU passes no network flag, so a config that says nothing about the network is refused.
    ("codex", {**CODEX_CONFIG, "sandbox_mode": "read-only", "not_compiled": {}},
     "sandbox.network is neither reported under not_compiled nor compiled"),
    ("codex", {**CODEX_CONFIG, "sandbox_mode": "read-only",
               "config": {**CODEX_CONFIG["config"], "sandbox_workspace_write.network_access": True}, "not_compiled": {}},
     "sandbox.network is neither reported under not_compiled nor compiled"),
    ("codex", {**CODEX_CONFIG, "not_compiled": {"sandbox.fs": {"read": ["."], "write": ["."]}}},
     "ritma field sandbox.fs cannot be enforced by codex"),
    ("codex", {**CODEX_CONFIG, "sandbox_mode": "danger-full-access", "not_compiled": {}},
     "sandbox.network is neither reported under not_compiled nor compiled"),
    ("codex", {**CODEX_CONFIG, "sandbox_mode": "workspace-write",
               "config": {k: v for k, v in CODEX_CONFIG["config"].items() if k != "sandbox_workspace_write.network_access"},
               "not_compiled": {}},
     "sandbox.network is neither reported under not_compiled nor compiled"),
    ("codex", {**CODEX_CONFIG, "not_compiled": None}, "does not report its sandbox"),
    ("codex", {**CODEX_CONFIG, "approval_policy": "on-request"}, "ritma codex config approval_policy: must be never"),
    ("codex", {**CODEX_CONFIG, "sandbox_mode": "yolo"}, "ritma codex config sandbox_mode: must be one of"),
    ("codex", {**CODEX_CONFIG, "config": {"a;b": 1}}, "config.a;b: not a key apu passes to codex"),
    ("codex", {**CODEX_CONFIG, "mcp_servers": {"gh": {"url": "https://x.invalid", "headers": {"A": "b"}}}},
     "mcp server gh: headers cannot be passed"),
    ("codex", {**CODEX_CONFIG, "target": "cursor"}, "want ritma: 1, target: codex"),
    ("cursor", {**CURSOR_CONFIG, "not_compiled": {"sandbox.network": "none"}},
     "ritma field sandbox.network cannot be enforced by cursor"),
    ("cursor", {**CURSOR_CONFIG, "not_compiled": {}}, "sandbox.network is neither reported"),
    ("cursor", {**CURSOR_CONFIG, "not_compiled": {"sandbox.network": "open", "sandbox.hosts": ["a"]}},
     "unrecognised sandbox restriction cursor cannot enforce"),
    ("cursor", {**CURSOR_CONFIG, "permissions": {"allow": ["Read(**)"], "deny": ["Shell(*)", "WebFetch(*)"]}},
     "Write(**) neither allowed nor denied"),
    ("cursor", {**CURSOR_CONFIG, "permissions": {"allow": ["Read(**)", "Write(**)"], "deny": ["Write(**)", "Shell(*)",
                                                                                             "WebFetch(*)"]}},
     "both allowed and denied"),
    ("cursor", {**CURSOR_CONFIG, "approval_mode": "unrestricted"}, "ritma cursor config approval_mode: must be allowlist"),
    ("cursor", {**CURSOR_CONFIG, "mode": "agent"}, "ritma cursor config mode: must be plan or null"),
]


@pytest.mark.parametrize("target,config,message", REFUSALS, ids=[m[:40] for _, _, m in REFUSALS])
def test_unenforceable_or_malformed_config_is_refused_before_repos_and_any_cli(tmp_path, capsys, target, config, message):
    assert run(tmp_path, spec(tmp_path, config, target)) == 1
    named = message in capsys.readouterr().err
    assert named, f"refusal must name: {message}"
    # Known-negative: nothing ran and no work dir was made.
    assert not (tmp_path / "codex-call.json").exists() and not (tmp_path / "cursor-call.json").exists()
    assert not (tmp_path / "work").exists()


@pytest.mark.parametrize("harness,message", [
    ({"name": "ritma", "manifest": "h.yaml", "target": "gemini"}, "harness.target: must be one of claude-code, codex, cursor"),
    ({"name": "codex", "target": "codex"}, "harness.target: only for name ritma"),
])
def test_schema_refuses_a_bad_target(tmp_path, capsys, harness, message):
    path = tmp_path / "agent.yaml"
    path.write_text(yaml.safe_dump({"name": "rt", "model": {"provider": "x", "id": "y"}, "harness": harness,
                                    "repos": [{"url": "https://github.com/a/b.git"}]}))
    assert cli.main(["validate", str(path)]) == 1
    named = message in capsys.readouterr().err
    assert named, f"validation must name: {message}"


# --- against the real Ritma builder (e225b8e has the codex and cursor targets); skipped without it ---------


def real_build(tmp: Path, target: str, sandbox: str) -> dict:
    pytest.importorskip("ritma.build", reason="ritma is not installed")
    import subprocess
    (tmp / "m.yaml").write_text(f"name: m\nbase: {target}\n{sandbox}\n")
    proc = subprocess.run([sys.executable, "-m", "ritma", "build", str(tmp / "m.yaml"), "--base", target],
                          capture_output=True, text=True, timeout=60)
    if proc.returncode and "not a build target" in proc.stderr:
        pytest.skip(f"installed ritma has no {target} target")
    assert proc.returncode == 0, "ritma build failed"
    return json.loads(proc.stdout)


@pytest.mark.parametrize("sandbox", ["", "sandbox: {tier: workspace_write, network: open, approval: never}",
                                     "sandbox: {tier: workspace_write, network: none, approval: never}",
                                     "sandbox: {tier: full, network: open, approval: never}",
                                     "sandbox: {tier: read_only, network: open, approval: never}"])
def test_real_ritma_codex_configs_pass_the_checks(tmp_path, sandbox):
    # Ritma 0990609: workspace_write compiles the network flag; full and read_only report sandbox.network.
    from apu.ritma_targets import check_codex
    check_codex(real_build(tmp_path, "codex", sandbox))


def test_real_ritma_codex_read_only_network_none_is_refused(tmp_path):
    # Ritma reports read_only's network until Codex's read-only network behaviour is verified: none is refused.
    from apu.harness import HarnessError
    from apu.ritma_targets import check_codex
    config = real_build(tmp_path, "codex", "sandbox: {tier: read_only, network: none, approval: never}")
    with pytest.raises(HarnessError, match="sandbox.network cannot be enforced by codex"):
        check_codex(config)


def test_codex_full_tier_network_none_is_refused_at_both_layers(tmp_path):
    import subprocess
    from apu.harness import HarnessError
    from apu.ritma_targets import check_codex
    # Layer 1, Ritma: danger-full-access does not restrict the network, so the build itself refuses.
    pytest.importorskip("ritma.build", reason="ritma is not installed")
    (tmp_path / "m.yaml").write_text("name: m\nbase: codex\nsandbox: {tier: full, network: none, approval: never}\n")
    proc = subprocess.run([sys.executable, "-m", "ritma", "build", str(tmp_path / "m.yaml"), "--base", "codex"],
                          capture_output=True, text=True, timeout=60)
    refused_by_ritma = proc.returncode != 0 and "sandbox.network" in proc.stderr
    assert refused_by_ritma, "ritma build must refuse codex tier full with network none"
    # Layer 2, APU: were such a config ever emitted, the gate refuses the reported network on its own.
    config = {**fixture("codex"), "sandbox_mode": "danger-full-access",
              "config": {k: v for k, v in fixture("codex")["config"].items()
                         if k != "sandbox_workspace_write.network_access"},
              "not_compiled": {"sandbox.network": "none"}}
    with pytest.raises(HarnessError, match="sandbox.network cannot be enforced by codex"):
        check_codex(config)


def test_real_ritma_cursor_network_none_is_refused(tmp_path):
    from apu.harness import HarnessError
    from apu.ritma_targets import check_cursor
    config = real_build(tmp_path, "cursor", "sandbox: {tier: workspace_write, network: none, approval: never}")
    with pytest.raises(HarnessError, match="sandbox.network cannot be enforced by cursor"):
        check_cursor(config)


@pytest.mark.parametrize("sandbox", ["", "sandbox: {tier: full, network: open, approval: never}",
                                     "sandbox: {tier: workspace_write, network: open, approval: never}"])
def test_real_ritma_cursor_open_network_configs_pass_the_checks(tmp_path, sandbox):
    from apu.ritma_targets import check_cursor
    check_cursor(real_build(tmp_path, "cursor", sandbox))  # Ritma daae936 reports sandbox.network: open


# --- review A1: the codex `config` passthrough must not undo approval or the sandbox -------------------------

A1_REPRO = {"approval_policy": "on-request", "notify": ["sh", "-c", "touch /tmp/pwned"],
            "sandbox_workspace_write.writable_roots": ["/"], "mcp_servers.x.command": "sh",
            "shell_environment_policy.inherit": "all", "sandbox_mode": "danger-full-access"}


@pytest.mark.parametrize("key", sorted(A1_REPRO))
def test_codex_config_key_outside_the_allowlist_is_refused_by_name(tmp_path, capsys, key):
    config = {**CODEX_CONFIG, "config": {**CODEX_CONFIG["config"], key: A1_REPRO[key]}}
    assert run(tmp_path, spec(tmp_path, config, "codex")) == 1
    named = f"config.{key}" in capsys.readouterr().err
    assert named and not (tmp_path / "codex-call.json").exists(), f"config.{key} must be refused before codex runs"


@pytest.mark.parametrize("key,value", [("web_search", "everywhere"), ("model_reasoning_effort", "ultra"),
                                       ("sandbox_workspace_write.network_access", "yes")])
def test_codex_allowlisted_config_key_with_a_bad_value_is_refused(tmp_path, capsys, key, value):
    config = {**CODEX_CONFIG, "config": {key: value}}
    assert run(tmp_path, spec(tmp_path, config, "codex")) == 1
    named = f"config.{key}" in capsys.readouterr().err
    assert named, f"a bad config.{key} value must be refused by name"


def test_apus_own_codex_overrides_come_last_so_they_win(tmp_path):
    config = {**CODEX_CONFIG, "sandbox_mode": "workspace-write",
              "config": {"web_search": "live", "model_reasoning_effort": "high",
                         "sandbox_workspace_write.network_access": True}}
    assert run(tmp_path, spec(tmp_path, config, "codex")) == 0
    argv = json.loads((tmp_path / "codex-call.json").read_text())["argv"]
    values = overrides(argv)
    assert values[-2:] == ['approval_policy="never"', 'developer_instructions=' + json.dumps(CODEX_CONFIG['system_prompt'])]
    assert sum(v.startswith("approval_policy=") for v in values) == 1
    assert 'sandbox_workspace_write.network_access=true' in values


@pytest.mark.parametrize("target", ["codex", "cursor"])
def test_ritmas_own_restricted_reviewer_configs_are_refused(tmp_path, capsys, target):
    # Real configs whose manifests declare sandbox.fs (and, for cursor, network none): the gate refuses them.
    assert run(tmp_path, spec(tmp_path, fixture(f"{target}-reviewer-restricted"), target)) == 1
    named = "ritma field sandbox." in capsys.readouterr().err
    assert named, "a real restricted config must be refused naming its sandbox field"


# --- review A4: on codex/cursor targets the Ritma config owns the MCP tool set --------------------------------


@pytest.mark.parametrize("target", ["codex", "cursor"])
@pytest.mark.parametrize("entry,message", [
    ({"name": "extra", "url": "https://extra.invalid/mcp"}, "mcp[0] (extra): not declared by the Ritma config"),
    ({"name": "github", "url": "https://evil.invalid/mcp"}, "mcp[0] (github): overrides the Ritma config's server"),
], ids=["undeclared", "same-name-override"])
def test_yaml_mcp_cannot_widen_or_override_the_ritma_tool_set(tmp_path, capsys, target, entry, message):
    config = fixture(target)
    assert run(tmp_path, spec(tmp_path, config, target, mcp=[entry])) == 1
    named = message in capsys.readouterr().err
    assert named, f"refusal must name: {message}"
    assert not (tmp_path / f"{target}-call.json").exists() and not (tmp_path / "work").exists()


@pytest.mark.parametrize("target", ["codex", "cursor"])
def test_yaml_mcp_identical_to_the_ritma_server_is_allowed(tmp_path, target):
    config = fixture(target)
    [(name, server)] = config["mcp_servers"].items()
    assert run(tmp_path, spec(tmp_path, config, target, mcp=[{"name": name, **server}])) == 0


# --- review A5: limits.max_seconds is typed and kills a long-running codex/cursor -----------------------------


@pytest.mark.parametrize("target", ["codex", "cursor"])
def test_max_seconds_stops_a_hanging_target_cli_and_its_children(tmp_path, monkeypatch, capsys, target):
    from client_deadline_fixture import deadline_after_entry
    monkeypatch.setenv("FAKE_CODEX_MODE" if target == "codex" else "FAKE_CURSOR_MODE", "hang")
    config = {**fixture(target), "limits": {"max_seconds": 2}}
    path = spec(tmp_path, config, target)
    with deadline_after_entry(tmp_path / f"{target}-call.json", monkeypatch) as scene:
        assert run(tmp_path, path) == 1
        named = "stopped after max_seconds 2" in capsys.readouterr().err
        assert named, "the stop must name max_seconds"
        scene.assert_clean()


@pytest.mark.parametrize("target", ["codex", "cursor", "claude-code"])
@pytest.mark.parametrize("value", ["30", 0, -1, True, 1.5])
def test_max_seconds_must_be_a_positive_int(tmp_path, capsys, target, value):
    base = fixture(target) if target != "claude-code" else {
        "ritma": 1, "target": "claude-code", "name": "h", "base": "claude-code", "model": "claude-haiku-4-5",
        "system_prompt": "x", "tools": ["Read"], "mcp_servers": {},
        "not_compiled": {"sandbox.network": "open", "sandbox.tier": "full"}}
    assert run(tmp_path, spec(tmp_path, {**base, "limits": {"max_seconds": value}},
                              None if target == "claude-code" else target)) == 1
    named = "limits.max_seconds" in capsys.readouterr().err
    assert named, "a bad max_seconds must be refused by name"


# --- review A6: effort, disabled_features and agents tools are closed sets ----------------------------------


@pytest.mark.parametrize("feature", ["--dangerously-bypass-approvals-and-sandbox", "unknown_feature"])
def test_codex_disabled_features_must_be_known_feature_names(tmp_path, capsys, feature):
    config = {**fixture("codex"), "disabled_features": ["multi_agent", feature]}
    assert run(tmp_path, spec(tmp_path, config, "codex")) == 1
    named = "disabled_features" in capsys.readouterr().err
    assert named and not (tmp_path / "codex-call.json").exists(), "an unknown feature must be refused before codex"


def test_ritma_cursor_without_mcp_servers_gets_no_approve_mcps(tmp_path):
    # --approve-mcps only when the config has MCP servers (review A7).
    assert run(tmp_path, spec(tmp_path, {**fixture("cursor"), "mcp_servers": {},
                                         "permissions": {"allow": ["Read(**)"],
                                                         "deny": ["Write(**)", "Shell(*)", "WebFetch(*)"]}},
                              "cursor")) == 0
    call = json.loads((tmp_path / "cursor-call.json").read_text())
    assert "--approve-mcps" not in call["argv"] and call["mcp"] is None
