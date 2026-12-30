"""Agent descriptor topic, ready for the shared help renderer."""
TEXT = """agent.yaml declares an agent type.

Fields:
  name: one directory name for the agent (required).
  description: a human-readable description.
  model: provider and id (required).
  harness: name, with manifest and target for ritma.
  repos: at least one repository URL, with optional ref and path (required).
  mcp: named MCP transports, using url or command.
  context: context strings for the agent.
  files: source and destination paths.
  secrets: names and secret:// references; never credential values.

Run `apu validate` to check ./agent.yaml.
"""
