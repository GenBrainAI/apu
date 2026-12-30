"""T9/G02: the README journey runs from the README text, and the install line pins a tag or a 40-hex sha.

The journey block is the fenced block right after the `<!-- journey -->` marker. Each line runs in order with
`sh -c` in one fresh directory, with a fresh HOME, `APU_TOKEN_FILE` and `apu` on PATH, and must exit as the README
says (0 unless the line ends with `# exit N`). Two things are the pod's, not the README's: `https://github.com/encode/
httpx` is redirected by git `insteadOf` (in the fresh HOME) to a local repo, so the run is offline; and `apu server
start` gets `--port <a free port>`, so a seat's server on 8787 cannot collide. Nothing else in a line is changed.

The journey needs `apu worker` (A-T4); until A-T4..A-T6 are on main it is red by ruling (ceo 2026-12-07)."""

from __future__ import annotations

import csv
import os
import re
import shlex
import socket
import subprocess
import sys
import tomllib
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[1]
README = ROOT / "README.md"
MARKER = "<!-- journey -->"
INSTALL = re.compile(r"pip install (?:'|\")?git\+https://github\.com/GenBrainAI/apu\.git(?P<pin>@\S*?)?(?:'|\"|\s|$)")
PIN = re.compile(r"@(?:v\d+\.\d+\.\d+|[0-9a-f]{40})")
REPO_URL = "https://github.com/encode/httpx"
EXIT = re.compile(r"#\s*exit\s+(\d+)\s*$")


def journey(text: str) -> list[str]:
    """The journey block's command lines, in order (blank and comment-only lines dropped)."""
    lines = text.splitlines()
    starts = [i for i, line in enumerate(lines) if line.strip() == MARKER]
    assert len(starts) == 1, f"the README must hold exactly one {MARKER} marker, found {len(starts)}"
    fence = starts[0] + 1
    assert lines[fence].startswith("```"), f"{MARKER} must be followed by a fenced block"
    end = next(i for i in range(fence + 1, len(lines)) if lines[i].startswith("```"))
    commands = [line for line in lines[fence + 1:end] if line.strip() and not line.lstrip().startswith("#")]
    # Each line runs under `sh -c`: none may signal a process (the signal-ownership guard cannot read them).
    signalling = [line for line in commands if re.search(r"\b(kill|pkill|killall)\b", line)]
    assert not signalling, f"a journey line signals a process: {signalling}"
    return commands


def install_problems(text: str) -> list[str]:
    """Every `pip install git+…/apu.git` line of the README: each must pin `@v<x.y.z>` (the pyproject version's tag)
    or `@<40-hex>`; a bare git URL installs whatever main is (CSO NIT-7). [] when all are pinned."""
    version = tomllib.loads((ROOT / "pyproject.toml").read_text(encoding="utf-8"))["project"]["version"]
    found = [m for m in (INSTALL.search(line) for line in text.splitlines()) if m]
    if not found:
        return ["no `pip install git+https://github.com/GenBrainAI/apu.git` line"]
    problems = []
    for m in found:
        pin = m.group("pin") or ""
        if not PIN.fullmatch(pin):
            problems.append(f"unpinned or malformed install line: {m.group(0).strip()!r}")
        elif pin.startswith("@v") and pin != f"@v{version}":
            problems.append(f"install tag {pin} is not the pyproject version v{version}")
    return problems


def test_install_line_pins_a_tag_or_sha():
    problems = install_problems(README.read_text(encoding="utf-8"))
    assert not problems, problems


def test_kn_install_line_without_its_pin_fails():
    text = README.read_text(encoding="utf-8")
    unpinned = re.sub(r"(github\.com/GenBrainAI/apu\.git)@\S+", r"\1", text)
    assert unpinned != text, "the README has no pinned install line to remove the pin from"
    assert install_problems(unpinned), "the install check passed a README whose pin was removed"


def test_journey_block_holds_the_p0_journey():
    lines = journey(README.read_text(encoding="utf-8"))
    words = [shlex.split(EXIT.sub("", line), comments=True)[:2] for line in lines]
    for command in (["apu", "init"], ["apu", "server"], ["apu", "queue"], ["apu", "add"], ["apu", "worker"],
                    ["apu", "watch"], ["apu", "export"]):
        assert command in words, f"the journey block has no `{' '.join(command)}` line"


def _free_port() -> int:
    with socket.socket() as sock:
        sock.bind(("127.0.0.1", 0))
        return sock.getsockname()[1]


def _git(*args, cwd):
    subprocess.run(["git", *args], cwd=cwd, check=True, capture_output=True, timeout=60)


@pytest.mark.skipif(sys.platform == "win32", reason="the journey's local server and workers need POSIX here")
def test_readme_journey_runs_line_by_line(tmp_path):
    home, work, bin_dir = tmp_path / "home", tmp_path / "work", tmp_path / "bin"
    for d in (home, work, bin_dir):
        d.mkdir()
    upstream = tmp_path / "httpx"
    upstream.mkdir()
    _git("init", "-q", "-b", "main", cwd=upstream)
    (upstream / "CHANGELOG.md").write_text("# 0.28.1\n\n- fixes\n")
    _git("add", "CHANGELOG.md", cwd=upstream)
    _git("-c", "user.name=t", "-c", "user.email=t@example.invalid", "commit", "-q", "-m", "release", cwd=upstream)
    (home / ".gitconfig").write_text(f'[url "{upstream.as_uri()}"]\n\tinsteadOf = {REPO_URL}\n')
    shim = bin_dir / "apu"
    shim.write_text(f"#!/bin/sh\nexec {shlex.quote(sys.executable)} -m apu \"$@\"\n")
    shim.chmod(0o700)
    env = {k: v for k, v in os.environ.items() if k in ("LANG", "LC_ALL", "TMPDIR")}
    env.update(PATH=os.pathsep.join((str(bin_dir), os.environ.get("PATH", "/usr/bin:/bin"))), HOME=str(home),
               APUQ_HOME=str(home / ".apuq"), APU_CACHE=str(home / ".cache" / "apu"),
               APU_TOKEN_FILE=str(home / "owner.token"),
               PYTHONPATH=os.pathsep.join(filter(None, (str(ROOT), os.environ.get("PYTHONPATH")))))
    port = _free_port()
    lines = journey(README.read_text(encoding="utf-8"))

    def sh(line, timeout=180):
        return subprocess.run(["/bin/sh", "-c", line], cwd=work, env=env, capture_output=True, text=True,  # launch: one README journey line, checked by journey() to signal nothing
                              timeout=timeout, stdin=subprocess.DEVNULL)

    try:
        for line in lines:
            m = EXIT.search(line)
            expected = int(m.group(1)) if m else 0
            command = EXIT.sub("", line).rstrip()
            if shlex.split(command, comments=True)[:3] == ["apu", "server", "start"]:
                command = f"{command} --port {port}"
            result = sh(command)
            rc = result.returncode
            assert rc == expected, f"README journey line {line!r} exited {rc}, the README says {expected}"
        with (work / "results.csv").open(encoding="utf-8", newline="") as fh:
            rows = list(csv.DictReader(fh))
        with (work / "libs.csv").open(encoding="utf-8", newline="") as fh:
            goals = list(csv.DictReader(fh))
        assert goals and len(rows) == len(goals), f"export holds {len(rows)} rows for {len(goals)} goals"
        assert sorted(r.get("name") for r in rows) == sorted(g["name"] for g in goals), "one row per library"
    finally:
        sh("apu worker stop", timeout=60)
        sh("apu server stop", timeout=60)
