"""`apu --version` prints the version and exits 0.

Before: argparse refused it (exit 2, "the following arguments are required: command").
The version is the installed package's; from a checkout that is not installed it is the one in the
checkout's pyproject.toml; with neither it says so. No second copy of the number lives in the code.
Control: an option that does not exist is still refused with exit 2.
"""

from __future__ import annotations

import importlib.metadata
import tomllib
from pathlib import Path

import pytest

from apu import cli

ROOT = Path(__file__).resolve().parent.parent


def version_line(capsys, argv=("--version",)) -> tuple[int, str]:
    with pytest.raises(SystemExit) as stop:
        cli.main(list(argv))
    return stop.value.code, capsys.readouterr().out.strip()


def not_installed(_name):
    raise importlib.metadata.PackageNotFoundError("apu")


def test_version_prints_the_installed_package_version(monkeypatch, capsys):
    monkeypatch.setattr(importlib.metadata, "version", lambda name: "9.8.7" if name == "apu" else "0")
    code, line = version_line(capsys)
    shown = (code, line) == (0, "9.8.7")
    assert shown, "apu --version did not print the installed version with exit 0"


def test_version_from_a_checkout_is_the_pyproject_version(monkeypatch, capsys):
    monkeypatch.setattr(importlib.metadata, "version", not_installed)
    declared = tomllib.loads((ROOT / "pyproject.toml").read_text(encoding="utf-8"))["project"]["version"]
    code, line = version_line(capsys)
    shown = (code, line) == (0, declared)
    assert shown, "apu --version did not print the pyproject version with exit 0"


def test_version_is_unknown_without_package_or_pyproject(monkeypatch, capsys, tmp_path):
    monkeypatch.setattr(importlib.metadata, "version", not_installed)
    monkeypatch.setattr(cli, "PYPROJECT", tmp_path / "pyproject.toml")  # absent
    code, line = version_line(capsys)
    shown = (code, line) == (0, "unknown (not installed)")
    assert shown, "apu --version did not say the version is unknown"


def test_another_projects_pyproject_is_not_read_as_ours(monkeypatch, capsys, tmp_path):
    other = tmp_path / "pyproject.toml"
    other.write_text('[project]\nname = "elsewhere"\nversion = "5.5.5"\n', encoding="utf-8")
    monkeypatch.setattr(importlib.metadata, "version", not_installed)
    monkeypatch.setattr(cli, "PYPROJECT", other)
    code, line = version_line(capsys)
    shown = (code, line) == (0, "unknown (not installed)")
    assert shown, "apu --version took the version of a pyproject that is not apu's"


def test_control_an_unknown_option_is_still_refused(capsys):
    code, line = version_line(capsys, ("--no-such-option",))
    refused = (code, line) == (2, "")
    assert refused, "an unknown option was not refused with exit 2"
