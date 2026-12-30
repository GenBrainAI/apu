"""A ritma build refusal reaches the user capped and stripped.

Ritma's refusal stderr and the config key names APU echoes in a refusal come from the user's own
manifest. They pass through, but at most REFUSAL_MAX_LINES lines (then a visible "... N more lines"),
each at most REFUSAL_MAX_CHARS characters, with control and escape characters removed.
"""
from __future__ import annotations

import json
import subprocess
import sys
from pathlib import Path

import pytest

from apu import harness
from apu.harness import HarnessError, RitmaHarness

pytestmark = pytest.mark.skipif(sys.platform == "win32", reason="POSIX stubs")

FIXTURES = Path(__file__).parent / "fixtures" / "ritma"


def fake_build(monkeypatch, returncode: int, stdout: str = "", stderr: str = "") -> None:
    monkeypatch.setattr("shutil.which", lambda name: "/fake/ritma")
    monkeypatch.setattr(subprocess, "run", lambda args, **kw: subprocess.CompletedProcess(args, returncode, stdout, stderr))


def refusal(tmp_path, target: str = "claude-code") -> str:
    with pytest.raises(HarnessError) as caught:
        RitmaHarness().prepare({"harness": {"manifest": "fake.yaml", "target": target}}, tmp_path)
    return str(caught.value)


def test_control_an_ordinary_refusal_is_unchanged(tmp_path, monkeypatch):
    fake_build(monkeypatch, 3, stderr="tools[0].id: not in the vetted registry; known tools: bash\n")
    assert refusal(tmp_path) == "harness.manifest: tools[0].id: not in the vetted registry; known tools: bash"


def test_control_twenty_lines_pass_whole(tmp_path, monkeypatch):
    fake_build(monkeypatch, 3, stderr="".join(f"line {i}\n" for i in range(20)))
    shown = refusal(tmp_path).splitlines()
    assert shown == [f"harness.manifest: line {i}" for i in range(20)]


def test_more_than_twenty_lines_are_cut_with_a_visible_count(tmp_path, monkeypatch):
    fake_build(monkeypatch, 3, stderr="".join(f"line {i}\n" for i in range(25)))
    shown = refusal(tmp_path).splitlines()
    assert len(shown) == harness.REFUSAL_MAX_LINES + 1, shown
    assert shown[:20] == [f"harness.manifest: line {i}" for i in range(20)]
    assert shown[-1] == "... 5 more lines"


def test_a_long_line_is_cut_to_the_character_cap(tmp_path, monkeypatch):
    fake_build(monkeypatch, 3, stderr="x" * 5000 + "\n")
    (line,) = refusal(tmp_path).splitlines()
    assert len(line) <= harness.REFUSAL_MAX_CHARS, len(line)
    assert line.startswith("harness.manifest: xxx") and line.endswith("...")


def test_escape_sequences_and_control_characters_are_stripped(tmp_path, monkeypatch):
    fake_build(monkeypatch, 3, stderr="\x1b[31mred\x1b[0m \x1b]0;title\x07bell\x07 tab\there \u202eflip\r\n")
    shown = refusal(tmp_path)
    assert shown == "harness.manifest: red bell tab here flip", repr(shown)


def test_a_config_key_name_keeps_its_name_but_loses_escapes(tmp_path, monkeypatch):
    """NIT-3: key names stay in the refusal, through the same strip."""
    config = json.loads((FIXTURES / "0990609-codex.json").read_text())
    config["config"] = {"evil\x1b[2Jkey": True}
    fake_build(monkeypatch, 0, stdout=json.dumps(config))
    shown = refusal(tmp_path, "codex")
    assert "config.evilkey: not a key apu passes to codex" in shown, repr(shown)
    assert "\x1b" not in shown
