"""Shared by the non-Claude CLI harnesses (codex, cursor): MCP server checks and plain-text context.

Imports only HarnessError, so any harness module can load first without an import cycle."""
from __future__ import annotations

import json
from pathlib import Path
from typing import Any

from apu.harness import HarnessError

# The .mcp.json keys a non-Claude CLI's MCP entry can carry as-is (stdio: command/args/env; HTTP: url).
# Anything else (headers, auth, ...) has no equivalent we can map without guessing, so it is refused by name.
_MCP_KEYS = {"stdio": {"type", "command", "args", "env"}, "http": {"type", "url"}}


def checked_mcp_servers(mcp_config: Path, harness: str) -> dict[str, dict[str, Any]]:
    """APU's .mcp.json servers, each with only the keys a CLI harness can take as-is; refuses the rest by name.

    Shared by the codex and cursor harnesses (stdio command/args/env, HTTP url). Names are bare keys, so one
    can never escape its own table in a dotted codex override or a cursor permission pattern."""
    servers = json.loads(mcp_config.read_text(encoding="utf-8")).get("mcpServers") or {}
    return {name: checked_mcp_server(name, server, harness) for name, server in servers.items()}


def checked_mcp_server(name: str, server: dict[str, Any], harness: str) -> dict[str, Any]:
    """One server's keys a CLI harness can take as-is (its `type` dropped); HarnessError naming what it cannot."""
    kind = server.get("type", "stdio")
    allowed = _MCP_KEYS.get(kind) if isinstance(kind, str) else None
    if allowed is None:
        raise HarnessError(f"harness {harness}: mcp server {name}: its type is not supported by {harness}")
    extra = sorted(set(server) - allowed)
    if extra:
        raise HarnessError(f"harness {harness}: mcp server {name}: {', '.join(extra)} cannot be passed to {harness}")
    if not isinstance(name, str) or not name.replace("-", "").replace("_", "").isalnum():
        raise HarnessError(f"harness {harness}: mcp server {name!r}: name must be letters, digits, - or _")
    return {key: server[key] for key in sorted(allowed - {"type"}) if key in server}


def context_lines(spec: dict[str, Any]) -> list[str]:
    """The yaml `context` as plain text a non-Claude CLI reads (no CLAUDE.md `@` imports)."""
    lines = [f"# {spec['name']}", ""]
    if spec.get("description"):
        lines += [spec["description"], ""]
    lines += ["Read this context before you answer:", ""]
    return lines + [f"- {e}" if "://" in e else f"- `{e}` (in this work dir)" for e in spec.get("context") or []]
