"""apu run --repeat N (spec Done 4): p50/p95 start->answer over fresh runs. No network, no model."""

from __future__ import annotations

import json
import os
import re
import sys
from pathlib import Path

import pytest
import yaml

from apu import cli, run as run_mod
from apu.cli import nearest_rank
from test_codex_harness import FAKE, bare_repo
from test_cursor_harness import FAKE as CURSOR

pytestmark = pytest.mark.skipif(sys.platform == "win32", reason="POSIX stubs")
# claude stub: answers JSON; FAIL_ON names the 1-based call that fails instead (a counter file keeps the count).
CLAUDE = r'''#!{python}
import json, os, pathlib, sys
count = pathlib.Path(os.environ["FAKE_COUNT"])
n = int(count.read_text()) + 1 if count.exists() else 1
count.write_text(str(n))
if str(n) == os.environ.get("FAIL_ON"):
    print(json.dumps({{"type": "result", "is_error": True, "subtype": "error_during_execution", "result": "boom"}}))
    sys.exit(1)
dirs = sorted(p.name for p in pathlib.Path.cwd().iterdir() if p.is_dir() and not p.name.startswith("."))
print(json.dumps({{"type": "result", "is_error": False, "result": " ".join(dirs)}}))
'''
P50 = re.compile(r"^TIMING create->answer p50 \d+\.\d\ds p95 \d+\.\d\ds \(n=(\d+), nearest-rank\)$")


@pytest.fixture(autouse=True)
def isolated(tmp_path, monkeypatch):
    monkeypatch.setenv("APU_CACHE", str(tmp_path / "cache"))
    bin_dir = tmp_path / "bin"
    bin_dir.mkdir()
    for name, body in (("claude", CLAUDE.format(python=sys.executable)), ("codex", FAKE.format(python=sys.executable)),
                       ("cursor-agent", CURSOR.replace("{python}", sys.executable))):
        (bin_dir / name).write_text(body)
        (bin_dir / name).chmod(0o755)
    monkeypatch.setenv("PATH", f"{bin_dir}{os.pathsep}{os.environ['PATH']}")
    monkeypatch.setenv("FAKE_COUNT", str(tmp_path / "count"))
    monkeypatch.setenv("FAKE_CODEX_RECORD", str(tmp_path / "codex-call.json"))
    monkeypatch.setenv("FAKE_CURSOR_RECORD", str(tmp_path / "cursor-call.json"))


def spec(tmp: Path, harness: str) -> Path:
    model = {"codex": {"provider": "openai", "id": "gpt-5-codex"},
             "cursor": {"provider": "cursor", "id": "gemini-3.7-flash-low"}}.get(
                 harness, {"provider": "anthropic", "id": "claude-opus-5-5"})
    path = tmp / "agent.yaml"
    path.write_text(yaml.safe_dump({"name": "rep", "model": model, "harness": {"name": harness},
        "repos": [{"url": bare_repo(tmp, "alpha"), "path": "alpha"}, {"url": bare_repo(tmp, "beta"), "path": "beta"}]}))
    return path


@pytest.mark.parametrize("harness", ["echo", "claude-code", "codex", "cursor"])
def test_repeat_prints_each_run_and_p50_p95(tmp_path, capsys, harness):
    assert cli.main(["run", str(spec(tmp_path, harness)), "--prompt", "list your repos", "--repeat", "3"]) == 0
    lines = capsys.readouterr().out.splitlines()
    assert sum(line.startswith("RUN ") and " ok " in line for line in lines) == 3
    assert sum("alpha" in line and "beta" in line or line == "alpha" for line in lines) >= 3  # each run names the repos
    summary = [line for line in lines if P50.match(line)]
    assert len(summary) == 1 and P50.match(summary[0]).group(1) == "3"
    assert any(line.startswith("TIMING create->first-token p50 ") for line in lines)
    assert sum(line.startswith("CACHE ") for line in lines) == 2  # first run's cache lines only


def test_nearest_rank_percentiles():
    values = [float(v) for v in range(20, 0, -1)]  # unsorted input
    assert nearest_rank(values, .5) == 10 and nearest_rank(values, .95) == 19
    assert nearest_rank([3.0], .5) == nearest_rank([3.0], .95) == 3.0
    assert nearest_rank([1.0, 2.0, 3.0], .5) == 2.0 and nearest_rank([1.0, 2.0, 3.0], .95) == 3.0


@pytest.mark.parametrize("value", ["0", "-2"])
def test_repeat_below_one_is_refused_naming_the_flag_before_any_run(tmp_path, capsys, monkeypatch, value):
    invoked = []
    monkeypatch.setattr(run_mod, "run", lambda *a, **k: invoked.append(a))
    assert cli.main(["run", str(spec(tmp_path, "echo")), "--prompt", "hi", "--repeat", value]) == 1
    named = f"--repeat: must be an integer >= 1, got {value}" in capsys.readouterr().err
    assert named and not invoked, "the refusal must name --repeat and run nothing"


def test_repeat_with_workdir_is_refused(tmp_path, capsys):
    assert cli.main(["run", str(spec(tmp_path, "echo")), "--prompt", "hi", "--repeat", "2",
                     "--workdir", str(tmp_path / "w")]) == 1
    named = "--workdir: cannot be combined with --repeat > 1" in capsys.readouterr().err
    assert named and not (tmp_path / "w").exists(), "--workdir with --repeat must be refused before a run"


def test_one_failed_run_reports_the_failure_not_a_time(tmp_path, capsys, monkeypatch):
    monkeypatch.setenv("FAIL_ON", "2")
    assert cli.main(["run", str(spec(tmp_path, "claude-code")), "--prompt", "hi", "--repeat", "3"]) == 1
    lines = capsys.readouterr().out.splitlines()
    assert any(line.startswith("RUN 2/3 FAILED: ") for line in lines)
    assert sum(line.startswith("RUN ") and " ok " in line for line in lines) == 2  # runs 1 and 3 still attempted
    assert "TIMING FAILED 1/3 runs failed (runs 2); no percentiles" in lines
    assert not any("p50" in line or "p95" in line for line in lines), "a failed run must not yield percentiles"


def test_repeat_one_keeps_the_single_run_output(tmp_path, capsys):
    assert cli.main(["run", str(spec(tmp_path, "echo")), "--prompt", "hi"]) == 0
    lines = capsys.readouterr().out.splitlines()
    assert lines[-1].startswith("TIMING create->answer ") and "p50" not in lines[-1]
    assert not any(line.startswith("RUN ") for line in lines)


def test_refresh_applies_to_the_first_repeat_only(tmp_path, monkeypatch):
    # --refresh fetches the cached mirrors once: later runs reuse what the first one fetched (review A7).
    seen = []

    def fake_run(*args, refresh=False, **kwargs):
        seen.append(refresh)
        return run_mod.RunResult("ok", 0.1, 0.2, [])

    monkeypatch.setattr(run_mod, "run", fake_run)
    assert cli.main(["run", str(spec(tmp_path, "echo")), "--prompt", "hi", "--repeat", "3", "--refresh"]) == 0
    assert seen == [True, False, False]
