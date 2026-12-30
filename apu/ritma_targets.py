"""Run a Ritma run config built for the `codex` or `cursor` target.

Checked against Ritma 0990609 (cursor-target branch; the final codex and cursor config shapes, every sandbox
field it does not compile into a flag reported with its value): `tests/test_ritma_targets.py` builds real
configs with it, and its fixtures are real builds at that SHA. Unrestricted sandboxes pass; a reported
restriction (network none, a path-limited fs) is refused by the shared predicates.

`harness: {name: ritma, manifest: ..., target: codex|cursor}` makes `apu run` call `ritma build <manifest>
--base <target>` and hand the JSON config to the matching runner below, which reuses the codex or cursor
harness's command, files, process supervision and answer extraction. A config key of the wrong type or an
unknown value is refused by name, before the repos or any model call.

The sandbox gate stays as strict as claude-code's. Its per-field predicates (RITMA_SANDBOX_UNRESTRICTED) apply
unchanged to whatever sandbox.* field the config reports under `not_compiled`. Its fail-closed precondition
(claude-code: not_compiled must report sandbox.network and sandbox.tier) becomes: each of the two is either
reported there, and then checked, or compiled into a flag APU itself passes, with a recognised value.
Otherwise the config is refused, because APU cannot confirm the target enforces it.

Limits. APU checks the built config, not the manifest: it relies on Ritma to translate the tier correctly and to
report every other sandbox field it does not compile; only a missing tier or network is noticed. The sandbox
flags cover what the CLI runs itself. MCP servers and the vendor's web search run outside them (Ritma refuses MCP
servers in a read_only session or one without open network; APU does not check that again). Cursor's `enabled`
stands for both workspace_write and read_only: for read_only the denied Write and Shell permissions do the work,
/tmp stays writable and the network open. APU passes the flags; Codex or Cursor enforces them. Ritma checked this
with Codex 0.160.0 and cursor-agent 2026.09.26; APU does not check the installed version. Whether .codex/ or
.cursor/ settings already in a --workdir can widen permissions is not checked, except what is refused by name.
"""
from __future__ import annotations

import sys
from pathlib import Path
from typing import Any, Callable

from apu.clishared import checked_mcp_server, context_lines
from apu.codex import CodexHarness, _toml, codex_model, mcp_overrides
from apu.cursor import RULE as _CONTEXT_RULE, CursorHarness, cursor_model
from apu.harness import HarnessError, _contained, _reraise_interrupt, ritma_model_problem, ritma_sandbox_fields

CODEX_SANDBOX_MODES = ("read-only", "workspace-write", "danger-full-access")
# Feature names codex may be told to --disable: Ritma codex_target.DISABLED_FEATURES (Codex 0.160). A closed set,
# so no value can become another flag (e.g. a leading --).
CODEX_FEATURES = ("apps", "browser_use", "browser_use_external", "computer_use", "goals", "image_generation",
                  "multi_agent", "plugins", "remote_plugin", "skill_mcp_dependency_install", "skill_search",
                  "sleep_tool", "tool_suggest", "view_image")
# The ONLY `config` keys passed to codex as `-c`, each with its allowed values (what compile_codex emits).
CODEX_CONFIG_KEYS = {
    "web_search": lambda v: v in ("live", "disabled"),
    "model_reasoning_effort": lambda v: v in ("low", "medium", "high", "xhigh", "max"),
    "sandbox_workspace_write.network_access": lambda v: isinstance(v, bool),
}
CODEX_APPROVAL = ("never",)  # headless: nobody answers a request; any other policy is refused, like claude-code's gate
CURSOR_SANDBOX = ("enabled", "disabled")
CURSOR_GATES = ("Read(**)", "Write(**)", "Shell(*)", "WebFetch(*)")  # Ritma cursor_target.GATES
CURSOR_MODES = (None, "plan")
RITMA_RULE = "---\ndescription: The Ritma manifest's system prompt and guardrails.\nalwaysApply: true\n---\n"


def _require(config: dict[str, Any], key: str, kind: type, target: str) -> Any:
    value = config.get(key)
    if not isinstance(value, kind) or (kind is str and not value):
        del value, config
        raise HarnessError(f"ritma {target} config {key}: expected {kind.__name__}; wrong or missing value; refused")
    return value


def normalized_mcp(config: dict[str, Any], target: str) -> dict[str, Any]:
    """The config's mcp_servers in .mcp.json shape (http with url, else stdio), each checked by name now."""
    servers = config.get("mcp_servers")
    if not isinstance(servers, dict):
        raise HarnessError(f"ritma {target} config mcp_servers: must be a mapping; refused")
    out = {}
    for name, server in servers.items():
        if not isinstance(server, dict):
            raise HarnessError(f"ritma {target} config mcp_servers.{name}: must be a mapping; refused")
        entry = {"type": "http" if "url" in server else "stdio", **server}
        checked_mcp_server(name, entry, f"ritma/{target}")
        out[name] = entry
    return out


def _sandbox_gate(config: dict[str, Any], target: str, compiled: dict[str, bool]) -> str:
    not_compiled = config.get("not_compiled")
    if not isinstance(not_compiled, dict):
        raise HarnessError(f"ritma {target} config does not report its sandbox (not_compiled must be a mapping); "
                           f"refused — cannot confirm {target} enforces it")
    for field in ("sandbox.tier", "sandbox.network"):
        if field not in not_compiled and not compiled[field]:
            raise HarnessError(f"ritma {target} config: {field} is neither reported under not_compiled nor compiled "
                               f"into a flag apu passes; refused — cannot confirm {target} enforces it")
    return ritma_sandbox_fields(not_compiled, target)


def _check_codex(config: dict[str, Any]) -> str:
    t = "codex"
    _require(config, "model", str, t)
    _require(config, "system_prompt", str, t)
    mode = _require(config, "sandbox_mode", str, t)
    if mode not in CODEX_SANDBOX_MODES:
        raise HarnessError(f"ritma codex config sandbox_mode: must be one of {', '.join(CODEX_SANDBOX_MODES)}; refused")
    approval = config.get("approval_policy")
    if approval not in CODEX_APPROVAL:
        raise HarnessError(f"ritma codex config approval_policy: must be {' or '.join(CODEX_APPROVAL)} "
                           f"(headless, nobody answers); refused")
    extra = _require(config, "config", dict, t)
    for key, value in extra.items():
        allowed = CODEX_CONFIG_KEYS.get(key)
        if allowed is None:
            # Any other codex key could re-open what APU closes (approval_policy, notify, writable_roots,
            # mcp_servers.*, shell_environment_policy, sandbox_mode): refused by name, never passed through.
            raise HarnessError(f"ritma codex config config.{key}: not a key apu passes to codex "
                               f"(only {', '.join(sorted(CODEX_CONFIG_KEYS))}); refused")
        if not allowed(value):
            raise HarnessError(f"ritma codex config config.{key}: not an allowed value; refused")
    features = config.get("disabled_features", [])
    if not isinstance(features, list) or not all(isinstance(f, str) for f in features):
        raise HarnessError("ritma codex config disabled_features: a list of feature names; refused")
    unknown = sorted(set(features) - set(CODEX_FEATURES))
    if unknown:
        raise HarnessError("ritma codex config disabled_features: a feature is not a known codex feature; refused")
    network = extra.get("sandbox_workspace_write.network_access")
    # Only workspace-write carries a network flag APU passes; every other mode has to report its network.
    compiled = {"sandbox.tier": True, "sandbox.network": mode == "workspace-write" and isinstance(network, bool)}
    return _sandbox_gate(config, t, compiled)


def _check_cursor(config: dict[str, Any]) -> str:
    t = "cursor"
    _require(config, "model", str, t)
    _require(config, "system_prompt", str, t)
    sandbox = config.get("sandbox")
    if sandbox not in CURSOR_SANDBOX:
        raise HarnessError(f"ritma cursor config sandbox: must be one of {', '.join(CURSOR_SANDBOX)}; refused")
    if config.get("approval_mode") != "allowlist":
        raise HarnessError("ritma cursor config approval_mode: must be allowlist; refused")
    if config.get("mode") not in CURSOR_MODES:
        raise HarnessError("ritma cursor config mode: must be plan or null; refused")
    perms = config.get("permissions")
    if not isinstance(perms, dict) or set(perms) != {"allow", "deny"} or not all(
            isinstance(perms[k], list) and all(isinstance(v, str) and v for v in perms[k]) for k in ("allow", "deny")):
        raise HarnessError("ritma cursor config permissions: must be {allow: [..], deny: [..]} of strings; refused")
    if set(perms["allow"]) & set(perms["deny"]):
        raise HarnessError("ritma cursor config permissions: a pattern is both allowed and denied; refused")
    # Headless cursor-agent runs edits merely absent from the allowlist: every gate must be decided explicitly.
    undecided = [g for g in CURSOR_GATES if g not in perms["allow"] and g not in perms["deny"]]
    if undecided:
        raise HarnessError(f"ritma cursor config permissions: {', '.join(undecided)} neither allowed nor denied; refused")
    # cursor compiles the tier into --sandbox; it does not compile the network, which Ritma reports.
    return _sandbox_gate(config, t, {"sandbox.tier": True, "sandbox.network": False})


class RitmaCodex(CodexHarness):
    """`codex exec` as the Ritma codex config says, isolated from the host's codex config and rules."""

    name = "ritma"

    def __init__(self, config: dict[str, Any]):
        self.config = config
        self.servers = normalized_mcp(config, "codex")

    def mcp_servers(self) -> dict[str, Any]:
        return dict(self.servers)

    def prepare_instructions(self, spec: dict[str, Any], workdir: Path) -> None:
        pass  # YAML context is included in developer_instructions.

    def instruction_text(self, spec: dict[str, Any]) -> str:
        context = "\n".join(context_lines(spec)) if spec.get("context") else ""
        return self.config["system_prompt"] + ("\n\n" + context if context else "")

    def run(self, prompt: str, workdir: Path, spec: dict[str, Any], mcp_config: Path,
            on_first_output: Callable[[], None] | None = None) -> str:
        # Refuse ambiguous project guidance, including leftovers from older APU runs.
        for name in ("AGENTS.md", "AGENTS.override.md"):
            agents = workdir / name
            if agents.exists() or agents.is_symlink():
                raise HarnessError(f"harness ritma system_prompt: {name} already exists; refused to shadow it")
        self.developer_argument(spec)  # validate before any child launch
        return super().run(prompt, workdir, spec, mcp_config, on_first_output)

    def developer_argument(self, spec: dict[str, Any]) -> str:
        text = self.instruction_text(spec)
        if "\x00" in text:
            raise HarnessError("harness ritma system_prompt: NUL byte; refused")
        argument = "developer_instructions=" + _toml(text)
        # Bound the serialized argument, including escapes and the setting name.
        # Conservative 16 KiB cap, below Linux's 128 KiB per-argument limit.
        if len(argument.encode("utf-8")) + 1 > 16384:
            raise HarnessError("harness ritma system_prompt: oversize (encoded argument exceeds 16384 bytes); refused")
        return argument

    def command(self, prompt: str, spec: dict[str, Any], mcp_config: Path, answer: Path | None = None) -> list[str]:
        cfg = self.config
        cmd = ["codex", "exec", "--ephemeral", "--skip-git-repo-check", "--ignore-user-config", "--ignore-rules",
               "--strict-config", "--color", "never", "--output-last-message", str(answer or "answer.txt"),
               "--model", codex_model(spec) or cfg["model"], "--sandbox", cfg["sandbox_mode"]]
        for key, value in cfg["config"].items():
            cmd += ["-c", f"{key}={_toml(value)}"]
        cmd += mcp_overrides(mcp_config)
        for feature in cfg.get("disabled_features", []):
            cmd += ["--disable", feature]
        # APU's own overrides last: a later -c wins in codex, so nothing before them can undo them.
        cmd += ["-c", f"approval_policy={_toml(cfg['approval_policy'])}",
                "-c", self.developer_argument(spec)]
        return [*cmd, "--", "-"]


class RitmaCursor(CursorHarness):
    """`cursor-agent -p` with the Ritma cursor config's permissions, sandbox, mode and system-prompt rule."""

    name = "ritma"

    def __init__(self, config: dict[str, Any]):
        self.config = config
        self.servers = normalized_mcp(config, "cursor")

    def mcp_servers(self) -> dict[str, Any]:
        return dict(self.servers)

    def cli_config(self, servers: dict[str, Any]) -> dict[str, Any]:
        # The manifest decides the tools: its permissions verbatim, never widened for yaml-added servers.
        return {"version": 1, "permissions": self.config["permissions"], "approvalMode": self.config["approval_mode"]}

    def prepare_workdir(self, spec: dict[str, Any], workdir: Path, servers: dict[str, Any]) -> None:
        rule = workdir / ".cursor" / "rules" / "ritma.mdc"
        if rule.exists():
            raise HarnessError("harness ritma: the work dir already has .cursor/rules/ritma.mdc; refusing to replace it")
        super().prepare_workdir(spec, workdir, servers)
        rule.parent.mkdir(parents=True, exist_ok=True)
        rule.write_text(RITMA_RULE + self.config["system_prompt"] + "\n", encoding="utf-8")

    def command(self, prompt: str, spec: dict[str, Any], mcp_config: Path, servers: dict | None = None) -> list[str]:
        cfg = self.config
        cmd = ["cursor-agent", "-p", "--output-format", "stream-json", "--trust", "--sandbox", cfg["sandbox"],
               "--model", cursor_model(spec) or cfg["model"]]
        if cfg.get("mode"):
            cmd += ["--mode", cfg["mode"]]
        if servers:
            cmd += ["--approve-mcps"]
        return [*cmd, "--"]


TARGETS = {"codex": (_check_codex, RitmaCodex), "cursor": (_check_cursor, RitmaCursor)}


def check_yaml_mcp(spec: dict[str, Any], servers: dict[str, Any], target: str) -> None:
    """On codex/cursor targets the Ritma config owns the MCP tool set (review A4): a yaml `mcp` entry it does not
    declare would widen it, and a same-name entry with other settings would replace its server. Both are refused;
    an entry identical to the config's server is a no-op and allowed."""
    from apu.run import mcp_config  # the .mcp.json shape apu writes for each yaml entry
    yaml_servers = mcp_config(spec)["mcpServers"]
    for i, entry in enumerate(spec.get("mcp") or []):
        name = entry.get("name")
        if name not in servers:
            raise HarnessError(f"mcp[{i}] ({name}): not declared by the Ritma config; on target {target} the "
                               f"manifest owns the MCP tools (declare it there); refused")
        mine = checked_mcp_server(name, yaml_servers[name], f"ritma/{target}")
        theirs = checked_mcp_server(name, servers[name], f"ritma/{target}")
        if mine != theirs:
            raise HarnessError(f"mcp[{i}] ({name}): overrides the Ritma config's server with other settings; refused")


def _validated(check, config: dict[str, Any], target: str) -> tuple[str | None, str]:
    """(check's result, '') or (None, field-only diagnostic), from returning frames only."""
    problem = ritma_model_problem(config, target)
    if problem:
        return None, problem
    result, error = _contained(check, config)
    if error is None:
        return result, ""
    _reraise_interrupt(error)
    if isinstance(error, HarnessError):
        return None, str(error)
    return None, f"ritma {target} config: {type(error).__name__} while checking it; refused"


def check_codex(config: dict[str, Any]) -> str:
    result, problem = _validated(_check_codex, config, "codex")
    del config   # the raw config never reaches the raised exception's frames (CSO apu #142 B2)
    if problem:
        raise HarnessError(problem)
    return result


def check_cursor(config: dict[str, Any]) -> str:
    result, problem = _validated(_check_cursor, config, "cursor")
    del config   # the raw config never reaches the raised exception's frames (CSO apu #142 B2)
    if problem:
        raise HarnessError(problem)
    return result


def _dispatch(target: str, config: dict[str, Any]):
    if target not in TARGETS:
        return None, f"harness.target: {target}: no runner (claude-code, codex, cursor)", ""
    check, runner = TARGETS[target]
    warning, problem = _validated(check, config, target)
    if problem:
        return None, problem, ""
    result, error = _contained(runner, config)
    if error is not None:
        _reraise_interrupt(error)
        return None, (str(error) if isinstance(error, HarnessError)
                      else f"ritma {target} config: {type(error).__name__} while building its runner; refused"), ""
    return result, "", warning


def target_harness(target: str, config: dict[str, Any]):
    """The runner for a codex/cursor Ritma config, after its checks; prints the advisory line, if any."""
    result, problem, warning = _dispatch(target, config)
    del config   # the raw config never reaches the raised exception's frames (CSO apu #142 B2)
    if problem:
        raise HarnessError(problem)
    if warning:
        print(warning, file=sys.stderr)
    return result
