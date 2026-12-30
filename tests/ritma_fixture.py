"""Shared unrestricted Ritma run-config fixture for harness plumbing tests."""

CONFIG = {
    "ritma": 1, "target": "claude-code", "name": "h", "base": "claude-code", "model": "claude-haiku-4-5",
    "system_prompt": "Be brief.", "tools": ["Read", "Edit"], "allowed_tools": ["Read", "Edit", "mcp__github"],
    "disallowed_tools": ["Bash"], "mcp_servers": {"github": {"type": "http", "url": "https://api.githubcopilot.com/mcp/"}},
    "limits": {"max_turns": 3, "max_budget_usd": 0.25},
    # Positive plumbing fixture: explicit unrestricted report required by the fail-closed gate.
    "not_compiled": {"sandbox.network": "open", "sandbox.tier": "full"},
}
