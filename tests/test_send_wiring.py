"""G016 U4: the offline FakeCloud WIRING check for `apu send`.

The acceptance of the real send (acceptance #1) runs a model in a PamSeat and is gated on a maintainer approval;
this is its offline stand-in. It sends a descriptor shaped like the G007 example -- two repos, a bundled
local file, a secret:// reference that stays canonical, context and the model-free echo harness -- through
FakeCloud, and proves the whole wiring end to end with NO network and NO model call: the workspace is built
from both repos and the answer (the echo harness listing the repo directories) names BOTH repo paths.

Known-negative: the same run must NOT name a directory that no repo declares, so the check measures the built
workspace, not a constant answer; and a single-repo descriptor's answer names only its one path.
"""
import os
import subprocess
import tempfile
import unittest
from pathlib import Path

from apu.cloud.fakecloud import FakeCloud
from apu.schema import validate
from apu.send import send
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


class SendWiring(unittest.TestCase):
    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory(prefix="wire-")
        self.tmp = Path(self._tmp.name)
        self.addCleanup(self._tmp.cleanup)
        self._prev = os.environ.get("APU_CACHE")             # restore, don't pop (U1 N1)
        os.environ["APU_CACHE"] = str(self.tmp / "cache")
        self.addCleanup(self._restore_cache)
        self.hub = bare_repo(self.tmp, "hub", {"CLAUDE.md": "hub ctx\n", "a.txt": "a"})
        self.site = bare_repo(self.tmp, "site", {"b.txt": "b"})
        (self.tmp / "seed-note.md").write_text("just a seed note\n")
        # Shaped like the G007 example (examples/maintainer.yaml): two repos, a bundled local file, a
        # secret:// reference (canonical, not a value), context and a model. The echo harness answers offline.
        self.spec = {
            "name": "wiring-agent",
            "model": {"provider": "anthropic", "id": "claude-opus-5-5"},
            "harness": {"name": "echo"},
            "repos": [
                {"url": self.hub, "ref": "main", "path": "agent-hub"},
                {"url": self.site, "ref": "main", "path": "website"},
            ],
            "context": ["agent-hub/CLAUDE.md"],
            "files": [{"src": "seed-note.md", "dest": "memory/seed-note.md"}],
            "secrets": [{"name": "GITHUB_TOKEN", "ref": "secret://gcp/github-token"}],
        }

    def _restore_cache(self):
        if self._prev is None:
            os.environ.pop("APU_CACHE", None)
        else:
            os.environ["APU_CACHE"] = self._prev

    def test_descriptor_is_valid_with_a_secret_reference(self):
        # The secret:// reference is canonical: the descriptor validates (a secret VALUE would be refused).
        self.assertEqual(validate(self.spec), [])

    def test_send_wires_two_repos_offline_and_the_answer_names_both(self):
        fc = FakeCloud(held_orgs={"bagent"})
        result = send(self.spec, "bagent", fc, "name the repos", base=self.tmp)
        diagnostic_ok = bool(("agent-hub") in (result.answer))
        self.assertTrue(diagnostic_ok, 'diagnostic check failed: tests/test_send_wiring.py:77')                 # repo 1 built into the workspace
        diagnostic_ok = bool(("website") in (result.answer))
        self.assertTrue(diagnostic_ok, 'diagnostic check failed: tests/test_send_wiring.py:78')                   # repo 2 built into the workspace
        diagnostic_ok = bool(("memory") in (result.answer))
        self.assertTrue(diagnostic_ok, 'diagnostic check failed: tests/test_send_wiring.py:79')                    # the bundled file was materialized at its dest
        diagnostic_ok = bool(("not-a-repo") not in (result.answer))
        self.assertTrue(diagnostic_ok, 'diagnostic check failed: tests/test_send_wiring.py:80')             # known-negative: no phantom directory
        seat = next(iter(fc.seats.values()))
        diagnostic_ok = bool((seat.bundle) == ({"memory/seed-note.md": b"just a seed note\n"}))
        self.assertTrue(diagnostic_ok, 'diagnostic check failed: tests/test_send_wiring.py:82')  # the local file bundled
        self.assertEqual(seat.compute_seconds, result.seconds)    # compute billed only by the one run

    def test_known_negative_one_repo_names_only_one(self):
        # Control that the answer reflects the built workspace, not a constant: drop the website repo and the
        # answer must no longer name it.
        spec = dict(self.spec, repos=self.spec["repos"][:1], context=[], files=[])
        fc = FakeCloud(held_orgs={"bagent"})
        result = send(spec, "bagent", fc, "name the repos", base=self.tmp)
        diagnostic_ok = bool(("agent-hub") in (result.answer))
        self.assertTrue(diagnostic_ok, 'diagnostic check failed: tests/test_send_wiring.py:91')
        diagnostic_ok = bool(("website") not in (result.answer))
        self.assertTrue(diagnostic_ok, 'diagnostic check failed: tests/test_send_wiring.py:92')
