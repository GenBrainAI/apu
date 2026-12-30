"""The `codex` harness: OpenAI's Codex CLI answers one prompt (`codex exec`), non-interactively.

Same contract as claude-code: the work dir, the yaml's MCP servers and its context, its own process
group (stopped and reaped with the same guarantees), and no secret handling in v1 — codex uses its own
login. A vendor key in the yaml is not supported.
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

def codex_model(spec: dict[str, Any]) -> str | None:
    model = spec.get("model") or {}
    if str(model.get("provider", "")).lower() == "openai" and model.get("id"):
        return str(model["id"])
    return None


def _toml(value: Any) -> str:
    # A JSON string, list of strings or string table (inline) is valid TOML for these values.
    if isinstance(value, dict):
        return "{" + ", ".join(f"{json.dumps(k)} = {json.dumps(v)}" for k, v in value.items()) + "}"
    return json.dumps(value)


def mcp_overrides(mcp_config: Path) -> list[str]:
    """`-c mcp_servers.<name>.<key>=<toml>` overrides from APU's .mcp.json; refuses what codex cannot take."""
    out: list[str] = []
    for name, table in checked_mcp_servers(mcp_config, "codex").items():
        for key, value in table.items():
            out += ["-c", f"mcp_servers.{name}.{key}={_toml(value)}"]
    return out


def write_agents_md(spec: dict[str, Any], workdir: Path) -> Path | None:
    """AGENTS.md (what codex reads) for the yaml `context`; claude-code's CLAUDE.md `@` imports are not codex's."""
    entries = spec.get("context") or []
    path = workdir / "AGENTS.md"
    if not entries or path.exists():
        return None  # never overwrite one the agent's files put there
    path.write_text("\n".join(context_lines(spec)) + "\n", encoding="utf-8")
    return path


class CodexHarness(ClaudeCodeHarness):
    name = "codex"

    def secrets_needed(self, spec: dict[str, Any]) -> list[tuple[int, str]]:
        return []  # codex authenticates itself (`codex login`); APU resolves no vendor key in v1

    def command(self, prompt: str, spec: dict[str, Any], mcp_config: Path, answer: Path | None = None) -> list[str]:
        # read-only explicitly, whatever the user's codex config says: `apu run` answers, it does not edit.
        cmd = ["codex", "exec", "--sandbox", "read-only", "--skip-git-repo-check", "--color", "never",
               "--output-last-message", str(answer or "answer.txt"), *mcp_overrides(mcp_config)]
        model = codex_model(spec)
        if model:
            cmd += ["--model", model]
        else:
            m = spec.get("model") or {}
            print(f"model: {m.get('provider')}/{m.get('id')} is not an OpenAI model; codex uses its default", file=sys.stderr)
        # Codex 0.167.0: explicit stdin sentinel; see docs/cli-prompt-transport.md.
        return [*cmd, "--", "-"]

    def prepare_instructions(self, spec: dict[str, Any], workdir: Path) -> None:
        write_agents_md(spec, workdir)

    def run(self, prompt: str, workdir: Path, spec: dict[str, Any], mcp_config: Path,
            on_first_output: Callable[[], None] | None = None) -> str:
        if shutil.which("codex") is None:
            raise HarnessError("harness codex: `codex` is not on PATH")
        child_env = foreign_cli_env()  # no Claude credential reaches codex
        with tempfile.TemporaryDirectory(prefix="apu-codex-") as tmp:
            answer = Path(tmp) / "answer.txt"  # outside the work dir: the repos stay untouched
            cmd = self.command(prompt, spec, mcp_config, answer)  # MCP refusals happen before codex starts
            self.prepare_instructions(spec, workdir)
            stdout, stderr, returncode = self.supervise(cmd, workdir, child_env, on_first_output,
                                                      stdin_text=prompt)
            if returncode != 0:
                raise HarnessError(f"harness codex: exit {returncode}: {(stderr or stdout).strip()[:500]}")
            text = answer.read_text(encoding="utf-8", errors="replace").strip() if answer.exists() else ""
        if not text:
            raise HarnessError(f"harness codex: exit 0 but no answer: {(stderr or stdout).strip()[:500]}")
        return text


HARNESSES[CodexHarness.name] = CodexHarness
