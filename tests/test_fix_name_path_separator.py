"""A `name` that cannot be one directory name is refused by `apu validate`, and never crashes `apu run`.

`name` was any non-empty string, but it names the temp work dir (`apu-<name>-*`) and the cache directory:
`team/demo` passed validate and ended `apu run` in a FileNotFoundError traceback from mkdtemp, while
`apu fetch` refused it. Control: ordinary names, also with spaces and dots, stay valid and run.
"""

from __future__ import annotations

from pathlib import Path

import pytest
import yaml

from apu import cli
from apu.run import run
from apu.schema import validate
from tests.test_run import bare_repo


def spec_for(name, url: str = "https://example.com/o/r.git") -> dict:
    return {"name": name, "model": {"provider": "anthropic", "id": "m"}, "harness": {"name": "echo"},
            "repos": [{"url": url}]}


@pytest.mark.parametrize("name", ["team/demo", "team\\demo", "/abs", ".hidden", "..", ".", "a\x00b", "a\nb"])
def test_validate_refuses_a_name_that_is_not_one_directory_name(name):
    errors = validate(spec_for(name))
    diagnostic_ok = bool([e.path for e in errors] == ["name"])
    assert diagnostic_ok, "expected exactly one error, at `name`"
    diagnostic_ok = bool("\x00" not in str(errors[0]) and "\n" not in str(errors[0]))
    assert diagnostic_ok, "the bad name must be repr'd in the message, never raw"


@pytest.mark.parametrize("name", ["demo", "maintainer", "t_agent.v2", "my agent", "x"])
def test_validate_accepts_ordinary_names(name):
    assert validate(spec_for(name)) == []


def test_run_cli_refuses_the_name_without_a_traceback(tmp_path, monkeypatch, capsys):
    monkeypatch.setenv("APU_CACHE", str(tmp_path / "cache"))
    path = tmp_path / "agent.yaml"
    path.write_text(yaml.safe_dump(spec_for("team/demo", bare_repo(tmp_path, "demo", {"f.txt": "f"}))))
    assert cli.main(["run", str(path), "--prompt", "hi"]) == 1
    diagnostic_ok = bool(capsys.readouterr().err.startswith("name: "))
    assert diagnostic_ok, "expected the refusal to start with `name: `"


@pytest.mark.parametrize("name", ["team/demo", "my agent"])
def test_run_makes_its_temp_work_dir_for_any_name(name, tmp_path, monkeypatch):
    """run() called with a spec nobody validated still gets a work dir (the prefix is made a safe file name)."""
    monkeypatch.setenv("APU_CACHE", str(tmp_path / "cache"))
    assert run(spec_for(name, bare_repo(tmp_path, "demo", {"f.txt": "f"})), "hi").answer == "demo"
