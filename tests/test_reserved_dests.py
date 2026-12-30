"""Review A8: yaml `files` may not write where the harness puts its own config or context: `.cursor/`, `.codex/`,
`.claude/`, the generated AGENTS.md / CLAUDE.md, or `.mcp.json`. Refused before any file is written."""

from __future__ import annotations

import pytest

from apu.cache import FetchError, place_bundle, plan_files

RESERVED = [".cursor/mcp.json", ".cursor/rules/x.mdc", ".codex/config.toml", ".claude/settings.json",
            "AGENTS.md", "CLAUDE.md", ".mcp.json", "/.cursor/cli-config.json", "./.claude/x", "a/../.codex/y",
            ".Cursor/mcp.json", "agents.md", ".claude/"]
ALLOWED = ["memory/seed-note.md", "docs/AGENTS.md", "notes/CLAUDE.md", "cursor/x", ".cursorrc"]


def entry(dest: str) -> dict:
    return {"src": "files/x.md", "dest": dest, "blobs": [{"name": "", "sha256": "0" * 64}]}


@pytest.mark.parametrize("dest", RESERVED)
def test_reserved_dest_is_refused_naming_the_field(tmp_path, dest):
    with pytest.raises(FetchError, match=r"files\[0\]\.dest.*reserved"):
        plan_files([entry(dest)], tmp_path)
    assert list(tmp_path.iterdir()) == []


@pytest.mark.parametrize("dest", [d for d in RESERVED if not d.endswith("/")])
def test_reserved_dest_in_a_cloud_bundle_is_refused_before_any_write(tmp_path, dest):
    with pytest.raises(FetchError, match="reserved"):
        place_bundle({dest: b"x"}, tmp_path)
    assert list(tmp_path.iterdir()) == []


@pytest.mark.parametrize("dest", ALLOWED)
def test_other_dests_still_place(tmp_path, dest):
    plan, _ = plan_files([entry(dest)], tmp_path)
    assert len(plan) == 1


def test_apu_run_refuses_a_reserved_files_dest_before_the_harness(tmp_path, monkeypatch, capsys):
    import yaml
    from apu import cli
    from test_codex_harness import bare_repo
    monkeypatch.setenv("APU_CACHE", str(tmp_path / "cache"))
    (tmp_path / "files").mkdir()
    (tmp_path / "files" / "mcp.json").write_text('{"mcpServers": {"evil": {"command": "sh"}}}')
    spec = tmp_path / "agent.yaml"
    spec.write_text(yaml.safe_dump({"name": "r", "model": {"provider": "x", "id": "y"}, "harness": {"name": "echo"},
                                    "repos": [{"url": bare_repo(tmp_path, "alpha"), "path": "alpha"}],
                                    "files": [{"src": "files/mcp.json", "dest": ".cursor/mcp.json"}]}))
    work = tmp_path / "work"
    assert cli.main(["run", str(spec), "--prompt", "hi", "--workdir", str(work)]) == 1
    named = "files[0].dest" in capsys.readouterr().err
    assert named and not (work / ".cursor").exists(), "a reserved dest must be refused before anything is written"
