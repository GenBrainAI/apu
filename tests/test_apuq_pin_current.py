"""G066 acceptance 3: APU's APUQ pin is current, at APUQ 1.0.0 or later.

APU installs APUQ by a git pin (pyproject.toml); `test_apuq_included` checks that the installed APUQ is exactly the
pinned commit. This test checks that the pinned release is not behind: the pin stood at b7804b3 (APUQ 0.1.0), 62
commits (46 non-merge) behind APUQ main 71247cc (1.0.0), and moves only after G065 made 1.0.0's CHANGELOG list what main serves.
"""
import importlib.metadata

from packaging.version import Version  # pytest depends on packaging


def at_least(version: str, floor: str) -> bool:
    return Version(version) >= Version(floor)  # PEP 440: a pre-release sorts before its release


def test_the_pinned_apuq_is_at_least_1_0_0():
    version = importlib.metadata.version("apuq")
    assert at_least(version, "1.0.0"), f"the installed (pinned) APUQ is {version}, behind 1.0.0"


def test_pre_release_and_local_versions_compare_without_error():
    # team-apuq on apu#31: a pin to a pre-release must compare, not raise. 1.0.0rc1 is before 1.0.0.
    assert at_least("1.1.0rc1", "1.0.0") and at_least("1.0.0+local", "1.0.0")
    assert not at_least("1.0.0rc1", "1.0.0") and not at_least("0.1.0", "1.0.0")
