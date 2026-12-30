"""`apu validate` refuses a `repos[i].path` that no machine can use, as `apu run` and `apu fetch` do.

Before: `apu validate` printed OK for `path: ../x` or an absolute path, and the refusal came only when the
file was run. A `..` component, an absolute path and `.` are wrong whatever the work dir is, so the file
alone decides them: validate names them as `repos[N].path: ...`, exit 1. What depends on the real work dir
(a reserved name such as .claude, a symlink pointing out) stays a run-time refusal.
Controls: the shipped examples and an ordinary nested path still validate.
"""

from __future__ import annotations

from pathlib import Path

import pytest
import yaml

from apu import cache, cli
from apu.schema import validate

ROOT = Path(__file__).resolve().parent.parent
ABSOLUTE = str(Path(ROOT.anchor) / "srv" / "checkout")  # absolute on the machine the test runs on


def spec(path) -> dict:
    return {"name": "t-agent", "model": {"provider": "anthropic", "id": "m"},
            "repos": [{"url": "https://example.com/org/first.git"},
                      {"url": "https://example.com/org/second.git", "path": path}]}


def validate_cli(tmp_path, capsys, path) -> tuple[int, list[str], str]:
    target = tmp_path / "agent.yaml"
    target.write_text(yaml.safe_dump(spec(path)), encoding="utf-8")
    code = cli.main(["validate", str(target)])
    streams = capsys.readouterr()
    return code, streams.err.splitlines(), streams.out


@pytest.mark.parametrize("path", ["../escaped", "vendor/../../escaped", "..", ABSOLUTE, "."])
def test_validate_refuses_a_path_no_work_dir_can_hold(tmp_path, capsys, path):
    code, lines, said = validate_cli(tmp_path, capsys, path)
    refused = code == 1 and len(lines) == 1 and lines[0].startswith("repos[1].path: must be a relative path")
    assert refused, "apu validate did not refuse the path as one repos[1].path line with exit 1"
    assert said == "", "apu validate printed OK for a refused path"


def test_validate_names_the_reason(tmp_path, capsys):
    parent = validate_cli(tmp_path, capsys, "../escaped")[1]
    absolute = validate_cli(tmp_path, capsys, ABSOLUTE)[1]
    named = "has a .. component" in parent[0] and "is absolute" in absolute[0]
    assert named, "the refusal did not say whether the path has .. or is absolute"


def test_validate_refuses_an_empty_path(tmp_path, capsys):
    code, lines, _ = validate_cli(tmp_path, capsys, "")
    refused = code == 1 and lines == ["repos[1].path: must not be empty"]
    assert refused, "apu validate did not refuse an empty path as one repos[1].path line"


@pytest.mark.parametrize("path", ["vendor/demo", "demo", "a..b/c", "..hidden", ".claude"])
def test_control_a_path_the_file_alone_cannot_refuse_still_validates(tmp_path, capsys, path):
    # .claude is refused by `apu run` (reserved in the work dir it prepares), not by the file's shape.
    code, lines, said = validate_cli(tmp_path, capsys, path)
    accepted = code == 0 and lines == [] and said == "OK t-agent\n"
    assert accepted, "apu validate refused a relative path inside the work dir"


def test_control_the_shipped_examples_still_validate(capsys):
    shipped = sorted((ROOT / "examples").glob("*.yaml"))
    assert shipped, "no example agent.yaml found under examples/"
    codes = [cli.main(["validate", str(example)]) for example in shipped]
    capsys.readouterr()
    assert codes == [0] * len(shipped), "a shipped example no longer validates"


@pytest.mark.parametrize("path", ["../escaped", "..", ABSOLUTE, ".", "", "vendor/demo", "a..b", ".claude"])
def test_run_and_fetch_refuse_exactly_what_validate_refuses(path):
    """One function decides for validate, fetch and run: the cache's guard raises when, and only when, it names a problem."""
    from apu.schema import relative_path_problem

    try:
        cache._safe_relative(path, "repos[0].path")
        guard_refused = False
    except cache.FetchError:
        guard_refused = True
    assert guard_refused == (relative_path_problem(path) is not None), "validate and the run/fetch guard disagree"


def test_a_path_that_is_not_a_string_is_one_error_not_a_crash():
    paths = [found.path for found in validate(spec(7))]
    assert paths == ["repos[1].path"], "a non-string path was not reported once as repos[1].path"
