"""The class CI check (apu #142 r3, D-2026-10-29-conclude): a capture_locals canary scan over
every Ritma run-config refusal path.

Each field of a real `ritma build` config, for each target and down to three levels, gets a
synthetic canary in three wrong shapes. Whenever prepare refuses, the refusal must be a
HarnessError whose message, frame locals, chain and attributes are free of the canary
(tests/locals_canary.py), and the harness must keep no part of the rejected build. The
counts guard against a vacuous scan: enough refusals, and some accepted values too.
"""
from __future__ import annotations

import json
import subprocess
import sys
from pathlib import Path

import pytest

from locals_canary import leaks, refusal_of

pytestmark = pytest.mark.skipif(sys.platform == "win32", reason="POSIX stubs")

CANARY = "synthetic-locals-scan-142r3"
FIXTURES = Path(__file__).parent / "fixtures" / "ritma"
SHAPES = (CANARY, [CANARY], {"synthetic": CANARY})
HEADER = ("ritma", "target")   # the header refusal is covered by test_refusal_locals_canary B3
MIN_REFUSALS = {"claude-code": 12, "codex": 35, "cursor": 35}   # 13/38/39 at 0990609


def base_config(target: str) -> dict:
    if target == "claude-code":
        from ritma_fixture import CONFIG
        return json.loads(json.dumps(CONFIG))
    return json.loads((FIXTURES / f"0990609-{target}.json").read_text())


def field_paths(node: dict, prefix: tuple = (), depth: int = 3):
    for key, value in node.items():
        if not prefix and key in HEADER:
            continue
        yield prefix + (key,)
        if isinstance(value, dict) and depth > 1:
            yield from field_paths(value, prefix + (key,), depth - 1)


def mutated(target: str, path: tuple, shape) -> str:
    config = base_config(target)
    node = config
    for key in path[:-1]:
        node = node[key]
    node[path[-1]] = shape
    return json.dumps(config)


@pytest.mark.parametrize("target", ["claude-code", "codex", "cursor"])
def test_every_config_refusal_is_free_of_the_rejected_value(tmp_path, monkeypatch, target):
    from apu.harness import HarnessError, RitmaHarness
    monkeypatch.setattr("shutil.which", lambda name: "/fake/ritma")
    refused, accepted, unclean, kept, other = 0, 0, [], [], []
    for path in field_paths(base_config(target)):
        for shape in SHAPES:
            built = mutated(target, path, shape)
            monkeypatch.setattr(subprocess, "run", lambda args, **kw: subprocess.CompletedProcess(args, 0, built, ""))
            harness = RitmaHarness()
            # Caught in refusal_of: this frame's own locals (built, shape) are not in the traceback.
            refusal = refusal_of(lambda: harness.prepare({"harness": {"manifest": "fake.yaml", "target": target}},
                                                         tmp_path))
            if refusal is None:
                accepted += 1
            elif not isinstance(refusal, HarnessError):
                other.append(".".join(path) + ":" + type(refusal).__name__)
            else:
                refused += 1
                if leaks(refusal, CANARY):
                    unclean.append(".".join(path))
                if harness.config or harness.delegate is not None:
                    kept.append(".".join(path))
    assert other == [], "a config refusal was not a HarnessError"
    assert unclean == [], "a config refusal rendered the rejected value (paths listed)"
    assert kept == [], "a refused prepare kept the rejected build (paths listed)"
    enough = bool(refused >= MIN_REFUSALS[target] and accepted >= 1)
    assert enough, "the scan is vacuous: too few refusals or no accepted value"
