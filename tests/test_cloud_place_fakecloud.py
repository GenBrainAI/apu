"""G016 U2: FakeCloud Place conformance — offline (the echo harness + a local file:// repo), no model, no
PAM slot. check_place() runs the suite; the two known-negatives assert check_place RAISES AssertionError on a
bad driver, so a KN fails if the suite stops checking (not merely if a fixture's own field looks bad)."""
import os
import subprocess
import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace

from apu.cloud.fakecloud import FakeCloud
from apu.cloud.place import Approval, AuthMissing, NotApproved, NotFound, PlanChanged
from quiet_env import QuietEnv, quiet_start

GIT_ENV = QuietEnv({**os.environ, "GIT_AUTHOR_NAME": "t", "GIT_AUTHOR_EMAIL": "t@t",
           "GIT_COMMITTER_NAME": "t", "GIT_COMMITTER_EMAIL": "t@t"})


def bare_repo(tmp, name, files):
    src = tmp / f"{name}-src"
    src.mkdir()
    for rel, body in files.items():
        (src / rel).write_text(body)
    with quiet_start():
        for cmd in (["init", "-q", "-b", "main"], ["add", "."], ["commit", "-q", "-m", "init"]):
            subprocess.run(["git", *cmd], cwd=src, check=True, env=GIT_ENV)
    bare = tmp / f"{name}.git"
    with quiet_start():
        subprocess.run(["git", "clone", "-q", "--bare", str(src), str(bare)], check=True)
    return bare.as_uri()


def check_place(place, spec):
    """Run the Place conformance suite; raise AssertionError on any violation. Reused by the conformance test
    (on FakeCloud) and by the known-negatives (on deliberately broken drivers), so dropping a check here makes
    a KN fail — the suite is what is tested, not a fixture's self-report."""
    assert place.resolve("bagent").org == "bagent"
    try:
        place.resolve("nope-org")
        raise AssertionError("unheld org was not refused")
    except AuthMissing:
        pass
    plan = place.plan(spec)
    assert plan.plan_hash
    try:
        place.provision(spec)                                   # no receipt
        raise AssertionError("provision without a receipt was not refused")
    except NotApproved:
        pass
    try:
        place.provision(spec, approval=Approval(plan_hash="wrong-plan"))
        raise AssertionError("a receipt for a different plan was not refused")
    except PlanChanged:
        pass
    seat = place.provision(spec, approval=Approval(plan_hash=plan.plan_hash))
    assert seat.state == "stopped", f"compute started in provision: {seat.state}"   # billable detector
    assert seat.compute_seconds == 0.0, seat.compute_seconds
    result = place.run(seat, "name the repos")
    diagnostic_ok = bool("alpha-dir" in result.answer)
    assert diagnostic_ok, 'run did not build the workspace'  # N1: the ANSWER is authority
    place.destroy(seat)
    try:
        place.run(seat, "x")
        raise AssertionError("run after destroy was not refused")
    except NotFound:
        pass


class FakeCloudConformance(unittest.TestCase):
    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory(prefix="fc-")
        self.tmp = Path(self._tmp.name)
        self.addCleanup(self._tmp.cleanup)
        self._prev = os.environ.get("APU_CACHE")                # restore, don't pop (U1 N1)
        os.environ["APU_CACHE"] = str(self.tmp / "cache")
        self.addCleanup(self._restore_cache)
        url = bare_repo(self.tmp, "alpha", {"a.txt": "a"})
        self.spec = {"name": "t-agent", "model": {"provider": "anthropic", "id": "x"},
                     "repos": [{"url": url, "ref": "main", "path": "alpha-dir"}]}

    def _restore_cache(self):
        if self._prev is None:
            os.environ.pop("APU_CACHE", None)
        else:
            os.environ["APU_CACHE"] = self._prev

    def test_place_conformance(self):
        check_place(FakeCloud(held_orgs={"bagent"}), self.spec)

    def test_kn_compute_started_in_provision_fails_the_suite(self):
        class BadProvision(FakeCloud):
            def provision(self, d, approval=None):
                seat = super().provision(d, approval)
                seat.state, seat.compute_seconds = "running", 1.0   # starts a billable resource in provision
                return seat
        # Pinned to THIS check's message: a later assertion (e.g. run-after-destroy) must not make the KN pass.
        with self.assertRaisesRegex(AssertionError, "compute started in provision"):
            check_place(BadProvision(held_orgs={"bagent"}), self.spec)

    def test_plan_hash_covers_the_bundle_bytes(self):
        # U5: the receipt binds the bundled file CONTENTS, so a file edited after the approval is refused.
        fc = FakeCloud(held_orgs={"bagent"})
        h_none = fc.plan(self.spec).plan_hash
        self.assertEqual(h_none, fc.plan(self.spec, {}).plan_hash)              # None == empty (backward compat)
        h1 = fc.plan(self.spec, {"memory/f.md": b"one"}).plan_hash
        h2 = fc.plan(self.spec, {"memory/f.md": b"two"}).plan_hash
        self.assertNotEqual(h1, h2)                                            # the bytes move the hash
        self.assertNotEqual(h1, h_none)
        # a receipt made for bundle v1 is refused when provisioning v2
        with self.assertRaisesRegex(PlanChanged, "different plan"):
            fc.provision(self.spec, approval=Approval(plan_hash=h1), bundle={"memory/f.md": b"two"})
        # the matching bundle provisions
        seat = fc.provision(self.spec, approval=Approval(plan_hash=h1), bundle={"memory/f.md": b"one"})
        self.assertEqual(seat.state, "stopped")

    def test_kn_run_without_build_fails_the_suite(self):
        class NoBuild(FakeCloud):
            def run(self, seat, prompt, timeout=60.0):
                return SimpleNamespace(answer="(no build)", seconds=0.0)   # answers without building
        # Pinned to THIS check's message: without it, check_place raises LATER at the
        # run-after-destroy assertion and a bare assertRaises would pass vacuously.
        with self.assertRaisesRegex(AssertionError, "did not build the workspace"):
            check_place(NoBuild(held_orgs={"bagent"}), self.spec)
