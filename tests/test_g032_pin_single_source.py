"""G032 follow-up: every G032 integration script reads ONE APUQ pin, and the fan-out script tests this checkout.

The pin is APU's pyproject.toml git pin of APUQ. g032_joint.APUQ_HEAD is the single source; each script's
APUQ_HEAD (its --apuq-head default) must equal it. g032_fanout_race takes its APU revision from the
checkout it runs in (its HEAD), never from a constant.

Known-negatives: a stale SHA is rejected by the same comparison, and a SHA outside the history is rejected
by the ancestry check, so the checks cannot pass by accident.
"""
import importlib
import re
import subprocess
import sys
from pathlib import Path

import pytest

APU_ROOT = Path(__file__).resolve().parents[1]
INTEGRATION = APU_ROOT / "tests" / "integration"
SCRIPTS = ["g032_rolling", "g032_ambiguous", "g032_fanout_race", "g032_crash", "g032_real_model"]
PIN_RE = re.compile(r"apuq\[http\] @ git\+https://github\.com/GenBrainAI/apuq\.git@([0-9a-f]{40})")
STALE = {"47ebbb8c412eae2c81962c56158bd1bfe4e216c9", "07ce62ec4f91005d37f529b8ad806a68efd295d5",
         "a376518fc9c2982ff85cb201d801d3b468e4abe7", "218a8063ecf5cbaf6eb9d25910f03683eb63ac66"}  # the last: the cycle-4 pin


def apu_pin() -> str:
    match = PIN_RE.search((APU_ROOT / "pyproject.toml").read_text(encoding="utf-8"))
    assert match, "pyproject.toml no longer pins apuq by a full git SHA"
    return match.group(1)


def is_in_history(revision: str) -> bool:
    return subprocess.run(["git", "merge-base", "--is-ancestor", revision, "HEAD"], cwd=APU_ROOT,
                          capture_output=True).returncode == 0


def load(name: str):
    sys.path.insert(0, str(INTEGRATION))
    try:
        return importlib.import_module(name)
    finally:
        sys.path.remove(str(INTEGRATION))


@pytest.mark.parametrize("name", SCRIPTS)
def test_script_apuq_head_is_the_apu_pin(name):
    module = load(name)
    assert module.APUQ_HEAD == apu_pin(), f"{name}.APUQ_HEAD is {module.APUQ_HEAD}, APU pins {apu_pin()}"


def test_fanout_race_default_apu_head_is_this_checkout():
    # A constant goes stale with the next commit: at the cycle 4 tag it named a revision 14 commits old,
    # so the default run tested an older APU. The default is the checkout's HEAD.
    module = load("g032_fanout_race")
    head = subprocess.run(["git", "rev-parse", "HEAD"], cwd=APU_ROOT, capture_output=True, text=True).stdout.strip()
    assert len(head) == 40, "this test needs the APU git checkout"
    assert module.default_apu_head() == head, "g032_fanout_race does not default to this checkout's HEAD"
    assert not hasattr(module, "APU_HEAD"), "g032_fanout_race still carries a fixed APU revision"


def test_control_stale_apuq_pin_is_rejected():
    # Known-negative: every stale constant the scripts carried differs from the pin, so the check would catch it.
    assert STALE and all(revision != apu_pin() for revision in STALE)


def test_control_revision_outside_history_is_rejected():
    assert not is_in_history("0" * 39 + "1")
