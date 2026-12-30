"""T9/G03 (APU half, e1, e3, e4): a parser error of `apu`, the old commands included, echoes argument values but
never a token-shaped run, and ends with `try: <cmd> --help`."""

from __future__ import annotations

import os
import secrets
import string
import subprocess
import sys
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[1]


def _apu(tmp_path, *argv):
    env = {k: v for k, v in os.environ.items() if not k.startswith("APU")}
    env.update(HOME=str(tmp_path), APUQ_HOME=str(tmp_path / "apuq"),
               PYTHONPATH=os.pathsep.join(filter(None, (str(ROOT), env.get("PYTHONPATH")))))
    proc = subprocess.run([sys.executable, "-m", "apu", *argv], capture_output=True, text=True, env=env,
                          cwd=tmp_path, timeout=60, stdin=subprocess.DEVNULL)
    return proc.returncode, proc.stdout, proc.stderr


@pytest.mark.parametrize("case, argv, try_line", [
    ("e1", ("goal", "list", "{K}", "extra"), "try: apu goal list --help"),
    ("e3", ("server", "start", "{K}"), "try: apu server start --help"),
    ("e4", ("validate", "x.yaml", "{K}"), "try: apu validate --help"),
])
def test_stray_token_positional_is_not_echoed(tmp_path, case, argv, try_line):
    token = secrets.token_urlsafe(48)
    assert len(token) == 64
    code, stdout, stderr = _apu(tmp_path, *(a.format(K=token) for a in argv))
    leaked = token in stdout or token in stderr
    names = "unrecognized arguments" in stderr
    has_try = try_line in stderr.splitlines()
    diagnostic_ok = bool(code == 2 and not leaked)
    assert diagnostic_ok, f"{case}: a 64-character token given as a positional was echoed or rc {code}"
    diagnostic_ok = bool(names and has_try)
    assert diagnostic_ok, f"{case}: the refusal must name the problem, then {try_line!r}"


def test_e4_names_the_redacted_run(tmp_path):
    token = secrets.token_urlsafe(48)
    _, _, stderr = _apu(tmp_path, "validate", "x.yaml", token)
    diagnostic_ok = bool("[redacted]" in stderr)
    assert diagnostic_ok, "the token-shaped run must be shown as [redacted]"


def test_kn_a_short_value_is_echoed(tmp_path):
    value = "abcdefghijkl"
    code, _, stderr = _apu(tmp_path, "validate", "x.yaml", value)
    diagnostic_ok = bool(code == 2 and value in stderr)
    assert diagnostic_ok, "values are echoed; only token-shaped runs are not"


def test_invalid_choice_names_the_value_and_the_try_line(tmp_path):
    code, _, stderr = _apu(tmp_path, "goal", "lst")
    names = "invalid choice: 'lst'" in stderr
    has_try = "try: apu goal --help" in stderr.splitlines()
    diagnostic_ok = bool(code == 2 and names and has_try)
    assert diagnostic_ok, "an invalid choice is named, then try: <cmd> --help"


def test_token_inside_an_old_command_option_is_redacted(tmp_path):
    token = secrets.token_urlsafe(48)
    code, stdout, stderr = _apu(tmp_path, "run", "x.yaml", "--prompt", "p", "--repeat", token)
    leaked = token in stdout or token in stderr
    has_try = "try: apu run --help" in stderr.splitlines()
    diagnostic_ok = bool(code == 2 and not leaked and has_try)
    assert diagnostic_ok, "an old command's bad option value must be redacted"


# secrev B1 (A-T9): short credentials after a secret option name or in a credential shape. Red at the apuq
# 9a8452f7 pin for the ghp_, --token and --password rows; the sk-ant row is the token-shaped control.
def _short_pat():
    alnum = string.ascii_letters + string.digits
    return "ghp_" + "".join(secrets.choice(alnum) for _ in range(36))


def _sk_ant():
    return "sk-ant-api03-" + secrets.token_urlsafe(66)[:87]


@pytest.mark.parametrize("case, make, argv", [
    ("ghp-positional", _short_pat, ("{K}",)),
    ("token-option", _short_pat, ("--token", "{K}", "nosuch")),
    ("password-option", lambda: "hunter2" + secrets.token_hex(3), ("--password", "{K}", "nosuch")),
    ("sk-ant-control", _sk_ant, ("{K}",)),
])
def test_short_credential_in_a_parser_error_is_not_echoed(tmp_path, case, make, argv):
    value = make()
    code, stdout, stderr = _apu(tmp_path, *(a.format(K=value) for a in argv))
    leaked = value in stdout or value in stderr
    assert code == 2 and not leaked, f"{case}: a {len(value)}-character credential was echoed or rc {code}"
