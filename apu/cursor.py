"""The `cursor` harness: Cursor's CLI answers one prompt (`cursor-agent -p`), non-interactively.

cursor-agent has no flags for permissions, a system prompt or MCP servers; it reads them from files. Each run
gets a fresh CURSOR_CONFIG_DIR (outside the work dir, removed afterwards) holding `cli-config.json`, so the
host's own `~/.cursor/cli-config.json` allowlist stays out. The yaml context goes to an always-applied rule,
`.cursor/rules/apu-context.mdc`, and the MCP servers to `.cursor/mcp.json`. The file shapes follow Ritma's
cursor target (checked against cursor-agent 2026.09.26).

The default posture is read-only. Headless cursor-agent rejects a shell call that is not allowlisted, but its
edit tool runs without an allow entry, so Write is denied explicitly, with Shell and WebFetch. Like the codex
harness, it resolves no vendor key: cursor-agent uses its own login.
"""
from __future__ import annotations

import json
import shutil
import sys
import tempfile
from pathlib import Path
from typing import Any, Callable

from apu.clishared import checked_mcp_servers, context_lines
from apu.harness import HARNESSES, ClaudeCodeHarness, HarnessError, foreign_cli_env

READ_ONLY_DENY = ["Write(**)", "Shell(*)", "WebFetch(*)"]
RULE = "---\ndescription: The APU agent's context.\nalwaysApply: true\n---\n"


def cursor_model(spec: dict[str, Any]) -> str | None:
    model = spec.get("model") or {}
    if str(model.get("provider", "")).lower() == "cursor" and model.get("id"):
        return str(model["id"])
    return None


def cli_config(servers: dict[str, Any]) -> dict[str, Any]:
    """The read-only allowlist: read tools and the yaml's MCP servers; edits, shell and web fetch denied."""
    return {"version": 1, "approvalMode": "allowlist",
            "permissions": {"allow": ["Read(**)", *(f"Mcp({name}:*)" for name in servers)],
                            "deny": list(READ_ONLY_DENY)}}


def answer_from_stream(stdout: str) -> tuple[str, dict[str, Any] | None]:
    """The last `result` event of a stream-json (or json) output, and its text."""
    results = []
    for line in stdout.splitlines():
        try:
            event = json.loads(line)
        except ValueError:
            continue
        if isinstance(event, dict) and event.get("type") == "result":
            results.append(event)
    if not results:
        return "", None
    return str(results[-1].get("result") or "").strip(), results[-1]


class CursorHarness(ClaudeCodeHarness):
    name = "cursor"

    def secrets_needed(self, spec: dict[str, Any]) -> list[tuple[int, str]]:
        return []  # cursor-agent authenticates itself (`cursor-agent login`); APU resolves no vendor key in v1

    def command(self, prompt: str, spec: dict[str, Any], mcp_config: Path, servers: dict | None = None) -> list[str]:
        servers = checked_mcp_servers(mcp_config, self.name) if servers is None else servers
        cmd = ["cursor-agent", "-p", "--output-format", "stream-json", "--trust", "--sandbox", "enabled"]
        model = cursor_model(spec)
        if model:
            cmd += ["--model", model]
        else:
            m = spec.get("model") or {}
            print(f"model: {m.get('provider')}/{m.get('id')} is not a Cursor model; cursor uses its default", file=sys.stderr)
        if servers:
            cmd += ["--approve-mcps"]
        # Cursor 2026.11.22-e9042b2 reads stdin only without a positional prompt.
        # No "-" sentinel: see docs/cli-prompt-transport.md.
        return [*cmd, "--"]

    def cli_config(self, servers: dict[str, Any]) -> dict[str, Any]:
        return cli_config(servers)

    def prepare_workdir(self, spec: dict[str, Any], workdir: Path, servers: dict[str, Any]) -> None:
        cursor = workdir / ".cursor"
        if servers:
            if (cursor / "mcp.json").exists():
                raise HarnessError("harness cursor: the work dir already has .cursor/mcp.json; refusing to merge it")
            cursor.mkdir(exist_ok=True)
            (cursor / "mcp.json").write_text(json.dumps({"mcpServers": servers}, indent=2) + "\n", encoding="utf-8")
        rule = cursor / "rules" / "apu-context.mdc"
        if spec.get("context") and not rule.exists():
            rule.parent.mkdir(parents=True, exist_ok=True)
            rule.write_text(RULE + "\n".join(context_lines(spec)) + "\n", encoding="utf-8")

    def run(self, prompt: str, workdir: Path, spec: dict[str, Any], mcp_config: Path,
            on_first_output: Callable[[], None] | None = None) -> str:
        if shutil.which("cursor-agent") is None:
            raise HarnessError("harness cursor: `cursor-agent` is not on PATH")
        servers = checked_mcp_servers(mcp_config, self.name)  # refusals happen before cursor-agent starts
        cmd = self.command(prompt, spec, mcp_config, servers)
        self.prepare_workdir(spec, workdir, servers)
        with tempfile.TemporaryDirectory(prefix="apu-cursor-config-") as home:
            (Path(home) / "cli-config.json").write_text(json.dumps(self.cli_config(servers), indent=2) + "\n",
                                                        encoding="utf-8")
            child_env = foreign_cli_env()  # no Claude credential reaches cursor-agent
            child_env["CURSOR_CONFIG_DIR"] = home
            stdout, stderr, returncode = self.supervise(cmd, workdir, child_env, on_first_output,
                                                      stdin_text=prompt)
        text, result = answer_from_stream(stdout)
        if returncode != 0:
            raise HarnessError(f"harness cursor: exit {returncode}: {(stderr or text or stdout).strip()[:500]}")
        if result is None:
            raise HarnessError(f"harness cursor: exit 0 but no result event: {(stderr or stdout).strip()[:500]}")
        if result.get("is_error") is True:
            raise HarnessError(f"harness cursor: {result.get('subtype', 'error')}: {text[:500]}")
        if not text:
            raise HarnessError("harness cursor: exit 0 but no answer")
        return text


HARNESSES[CursorHarness.name] = CursorHarness
