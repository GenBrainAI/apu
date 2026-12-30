"""APU includes APUQ through a pinned git dependency."""
import importlib.metadata
import json
import os
import re
import sysconfig
from pathlib import Path


def test_apu_requires_pinned_apuq_git_link():
    reqs = importlib.metadata.requires("apu") or []
    links = [r for r in reqs if r.startswith("apuq")]
    assert len(links) == 1, reqs
    assert re.search(r"@ git\+https://github\.com/GenBrainAI/apuq\.git@[0-9a-f]{40}$", links[0]), links[0]


def _installed_distribution(name):
    # Read the metadata from site-packages only: in a checkout, the gitignored <name>.egg-info that
    # `pip install .` leaves behind comes first on sys.path and can carry a different pin.
    site = sorted({sysconfig.get_paths()[k] for k in ("purelib", "platlib")})
    found = list(importlib.metadata.distributions(name=name, path=site))
    assert len(found) == 1, f"{name} is not installed once in site-packages {site}: {[str(d.locate_file('')) for d in found]}"
    assert Path(found[0].locate_file("")).resolve() in {Path(p).resolve() for p in site}
    return found[0]


def test_installed_apuq_is_the_pinned_commit():
    # A well-formed but wrong sha passes the format check above; the pin must name the APUQ actually installed.
    apu, apuq = _installed_distribution("apu"), _installed_distribution("apuq")
    links = [r for r in apu.requires or [] if r.startswith("apuq")]
    pinned = re.search(r"@([0-9a-f]{40})$", links[0] if links else "")
    assert pinned, links
    raw = apuq.read_text("direct_url.json")
    assert raw, "apuq was not installed from a git link, so its commit cannot be checked against the pin"
    installed = json.loads(raw).get("vcs_info", {}).get("commit_id")
    assert installed == pinned.group(1), f"apu pins apuq@{pinned.group(1)} but apuq@{installed} is installed"


def test_apuq_is_installed_with_apu():
    import apuq  # noqa: F401  the queue package itself, not a stub
    assert importlib.metadata.version("apuq")
    scripts = sysconfig.get_path("scripts")
    names = os.listdir(scripts)
    assert "apu" in names or "apu.exe" in names, names
    assert "apuq" in names or "apuq.exe" in names, "the apuq CLI should be installed next to apu"
