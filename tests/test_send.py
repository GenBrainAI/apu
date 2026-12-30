"""G016 U3: apu send — the send flow (validate -> resolve -> bundle-scan -> provision -> run) and the
local-files bundle with a secret-contents scan. Offline (FakeCloud + the echo harness + a file:// repo),
no model/slot."""
import os
import subprocess
import tempfile
import unittest
from pathlib import Path

from apu.cache import FetchError, place_bundle
from apu.cloud.fakecloud import FakeCloud
from apu.cloud.place import Approval, AuthMissing
from apu.schema import validate
from apu.send import MAX_BUNDLE_BYTES, MAX_BUNDLE_FILES, SendError, build_bundle, send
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


class Bundle(unittest.TestCase):
    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory(prefix="snd-")
        self.base = Path(self._tmp.name)
        self.addCleanup(self._tmp.cleanup)

    def test_local_files_are_bundled(self):
        (self.base / "note.md").write_text("just a note\n")
        data = {"name": "x", "files": [{"src": "note.md", "dest": "memory/note.md"}]}
        bundle = build_bundle(data, self.base)
        diagnostic_ok = bool((bundle["memory/note.md"]) == (b"just a note\n"))
        self.assertTrue(diagnostic_ok, 'diagnostic check failed: tests/test_send.py:42')

    def test_a_bundled_file_with_a_secret_value_is_refused_naming_it(self):
        (self.base / "seed.md").write_text("token: sk-ant-" + "A" * 32 + "\n")   # a secret VALUE in a file
        data = {"name": "x", "files": [{"src": "seed.md", "dest": "memory/seed.md"}]}
        with self.assertRaises(SendError) as exc:
            build_bundle(data, self.base)
        self.assertIn("seed.md", str(exc.exception))        # names the file
        self.assertIn("refused before upload", str(exc.exception))

    def test_missing_local_src_is_refused(self):
        data = {"name": "x", "files": [{"src": "gone.md", "dest": "d/gone.md"}]}
        with self.assertRaises(SendError):
            build_bundle(data, self.base)

    def test_file_scheme_src_is_bundled_like_a_relative_path(self):
        # team-apuq U3 B1: file:// is LOCAL, not remote. Both a relative src and a file:// src must be bundled.
        (self.base / "rel.md").write_text("rel\n")
        (self.base / "abs.md").write_text("abs\n")
        data = {"name": "x", "files": [
            {"src": "rel.md", "dest": "a/rel.md"},
            {"src": (self.base / "abs.md").as_uri(), "dest": "a/abs.md"},
        ]}
        bundle = build_bundle(data, self.base)
        diagnostic_ok = bool((bundle["a/rel.md"]) == (b"rel\n"))
        self.assertTrue(diagnostic_ok, 'diagnostic check failed: tests/test_send.py:66')
        diagnostic_ok = bool((bundle["a/abs.md"]) == (b"abs\n"))
        self.assertTrue(diagnostic_ok, 'diagnostic check failed: tests/test_send.py:67')   # file:// is bundled, not silently dropped

    def test_remote_src_is_left_for_the_seat(self):
        data = {"name": "x", "files": [{"src": "gs://bucket/obj", "dest": "a/obj"}]}
        self.assertEqual(build_bundle(data, self.base), {})   # not bundled; the seat refuses it by name (U7 resolves)

    def test_secret_in_a_non_utf8_file_is_still_refused(self):
        # team-apuq U3 B2: a strict utf-8 decode let a token ship if the file had one invalid byte. The scan
        # reads utf-8(replace) + latin-1 + utf-16, so the token is caught whatever the encoding.
        token = ("token: sk-ant-" + "A" * 32 + "\n").encode("ascii")
        cases = {
            "clean.txt": token,                    # control: a clean ascii token is refused
            "onebadbyte.txt": token + b"\xff",     # one invalid utf-8 byte (was bundled before the fix)
            "latin1.txt": ("café ".encode("latin-1") + token),   # latin-1 bytes (was bundled before the fix)
        }
        for name, body in cases.items():
            (self.base / name).write_bytes(body)
            data = {"name": "x", "files": [{"src": name, "dest": f"m/{name}"}]}
            with self.assertRaises(SendError, msg=name) as exc:
                build_bundle(data, self.base)
            self.assertIn("refused before upload", str(exc.exception))

    def test_utf16_encoded_secret_is_scanned_and_refused(self):
        (self.base / "u16.md").write_bytes(("token: sk-ant-" + "A" * 32 + "\n").encode("utf-16"))
        data = {"name": "x", "files": [{"src": "u16.md", "dest": "m/u16.md"}]}
        with self.assertRaises(SendError) as exc:
            build_bundle(data, self.base)
        self.assertIn("refused before upload", str(exc.exception))   # a utf-16 secret does not slip past the scan

    def test_symlink_out_of_a_dir_src_is_refused_nothing_uploaded(self):
        # security-check U3 B3: a dir src whose member links outside must not bundle the target (exfiltration).
        d = self.base / "sd"; d.mkdir()
        (d / "inside.md").write_text("ok\n")
        outside = self.base / "secret-outside.md"; outside.write_text("stolen\n")
        try:
            (d / "linkout.md").symlink_to(outside)
        except (OSError, NotImplementedError):
            self.skipTest("symlinks not supported here")
        data = {"name": "x", "files": [{"src": "sd", "dest": "m"}]}
        with self.assertRaises(SendError) as exc:
            build_bundle(data, self.base)
        self.assertIn("outside the source", str(exc.exception))

    def test_fifo_in_a_dir_src_is_refused_not_read(self):
        # team-apuq U3 B4: a FIFO (or socket/device) in a dir src must be refused by name, never read_bytes()
        # (which blocks forever). This test must RETURN (not hang).
        import os as _os
        d = self.base / "sd3"; d.mkdir()
        (d / "ok.txt").write_text("ok\n")
        try:
            _os.mkfifo(d / "pipe")
        except (AttributeError, OSError, NotImplementedError):
            self.skipTest("mkfifo not supported here")
        data = {"name": "x", "files": [{"src": "sd3", "dest": "m"}]}
        with self.assertRaises(SendError) as exc:
            build_bundle(data, self.base)
        self.assertIn("not a regular file", str(exc.exception))

    def test_dangling_symlink_in_a_dir_src_is_a_named_refusal_not_a_traceback(self):
        # team-apuq U3 B5: a dangling symlink makes os.stat raise FileNotFoundError; it must become a named
        # SendError, not an uncaught traceback through `apu send`.
        d = self.base / "sd5"; d.mkdir()
        (d / "ok.txt").write_text("ok\n")
        try:
            (d / "dead.md").symlink_to(d / "missing-target")   # points inside the src, but the target is absent
        except (OSError, NotImplementedError):
            self.skipTest("symlinks not supported here")
        data = {"name": "x", "files": [{"src": "sd5", "dest": "m"}]}
        with self.assertRaises(SendError) as exc:
            build_bundle(data, self.base)
        self.assertIn("cannot be read", str(exc.exception))

    def test_dir_symlink_in_a_src_is_refused_not_silently_dropped(self):
        # team-apuq U3 N1: a directory symlink is not descended by os.walk; refuse it rather than drop silently.
        d = self.base / "sd4"; d.mkdir()
        (d / "real").mkdir(); (d / "real" / "f.txt").write_text("hi\n")
        try:
            (d / "alias").symlink_to(d / "real")
        except (OSError, NotImplementedError):
            self.skipTest("symlinks not supported here")
        data = {"name": "x", "files": [{"src": "sd4", "dest": "m"}]}
        with self.assertRaises(SendError) as exc:
            build_bundle(data, self.base)
        self.assertIn("directory symlink", str(exc.exception))

    def test_symlink_inside_a_dir_src_is_fine(self):
        d = self.base / "sd2"; d.mkdir()
        (d / "real.md").write_text("hi\n")
        try:
            (d / "linkin.md").symlink_to(d / "real.md")   # a link that stays inside the src
        except (OSError, NotImplementedError):
            self.skipTest("symlinks not supported here")
        data = {"name": "x", "files": [{"src": "sd2", "dest": "m"}]}
        bundle = build_bundle(data, self.base)
        diagnostic_ok = bool((bundle["m/real.md"]) == (b"hi\n"))
        self.assertTrue(diagnostic_ok, 'diagnostic check failed: tests/test_send.py:161')
        diagnostic_ok = bool((bundle["m/linkin.md"]) == (b"hi\n"))
        self.assertTrue(diagnostic_ok, 'diagnostic check failed: tests/test_send.py:162')     # inside link read as its (in-src) target

    def test_bundle_over_the_byte_cap_is_refused(self):
        # U6: a single oversized file pushes the bundle past the byte cap -> refused before upload.
        (self.base / "big.bin").write_bytes(b"a" * (MAX_BUNDLE_BYTES + 1))
        data = {"name": "x", "files": [{"src": "big.bin", "dest": "m/big.bin"}]}
        with self.assertRaises(SendError) as exc:
            build_bundle(data, self.base)
        self.assertIn("byte cap", str(exc.exception))

    def test_huge_sparse_file_is_refused_on_stat_not_read(self):
        # Refuse from real metadata before reading this member. A read sentinel
        # observes the property directly; machine speed is not evidence for it.
        from unittest import mock
        big = self.base / "sparse.bin"
        with open(big, "wb") as fh:
            fh.truncate(1 << 30)
        data = {"name": "x", "files": [{"src": "sparse.bin", "dest": "m/sparse.bin"}]}
        reads = []
        real_open = open

        class NoRead:
            def __enter__(self):
                return self

            def __exit__(self, *args):
                return False

            def read(self, *args, **kwargs):
                reads.append(True)
                raise AssertionError('oversized member was read before refusal')

        def observed_open(path, *args, **kwargs):
            return NoRead() if Path(path) == big else real_open(path, *args, **kwargs)

        with mock.patch('apu.send.open', side_effect=observed_open, create=True):
            with self.assertRaises(SendError) as exc:
                build_bundle(data, self.base)
        self.assertIn("byte cap", str(exc.exception))
        diagnostic_ok = bool(not reads)
        self.assertTrue(diagnostic_ok, 'oversized member reached the read boundary')

    def test_bundle_over_the_file_count_cap_is_refused(self):
        # U6: a dir src with more than the file-count cap -> refused.
        d = self.base / "many"; d.mkdir()
        for n in range(MAX_BUNDLE_FILES + 1):
            (d / f"f{n:03d}.txt").write_text("x")
        data = {"name": "x", "files": [{"src": "many", "dest": "m"}]}
        with self.assertRaises(SendError) as exc:
            build_bundle(data, self.base)
        self.assertIn("files", str(exc.exception))

    def test_unreadable_subdir_is_refused_not_silently_skipped(self):
        # team-apuq U3 NIT (ceo): os.walk must fail CLOSED on a dir it cannot list, not drop it silently.
        import os as _os
        d = self.base / "sd6"; d.mkdir()
        (d / "ok.txt").write_text("ok\n")
        sub = d / "locked"; sub.mkdir(); (sub / "secret.txt").write_text("x\n")
        if _os.geteuid() == 0:
            self.skipTest("running as root: chmod 000 does not block the owner")
        _os.chmod(sub, 0o000)
        self.addCleanup(lambda: _os.chmod(sub, 0o755))      # so tmp cleanup can remove it
        data = {"name": "x", "files": [{"src": "sd6", "dest": "m"}]}
        with self.assertRaises(SendError) as exc:
            build_bundle(data, self.base)
        self.assertIn("cannot list", str(exc.exception))

    def test_dest_climbing_out_is_refused_before_provision(self):
        (self.base / "note.md").write_text("x\n")
        data = {"name": "x", "files": [{"src": "note.md", "dest": "../escape.md"}]}
        with self.assertRaises(SendError) as exc:
            build_bundle(data, self.base)
        self.assertIn("climbs out", str(exc.exception))


class BundleMaterialize(unittest.TestCase):
    """The seat side: place_bundle writes the delivered bundle at its dest, with place_files's escape guard,
    and never reads the sender's disk (HLD §3b: the seat materializes the uploaded files before apu run)."""

    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory(prefix="bun-")
        self.wd = Path(self._tmp.name)
        self.addCleanup(self._tmp.cleanup)

    def test_bundle_lands_at_dest(self):
        notes = place_bundle({"memory/note.md": b"hi\n"}, self.wd)
        diagnostic_ok = bool(((self.wd / "memory" / "note.md").read_bytes()) == (b"hi\n"))
        self.assertTrue(diagnostic_ok, 'diagnostic check failed: tests/test_send.py:231')  # written at dest
        self.assertEqual(notes, [])

    def test_escape_dest_is_refused_before_any_write(self):
        # Security KN: a dest climbing out of the work dir is refused, nothing is written.
        with self.assertRaises(FetchError) as exc:
            place_bundle({"../escape.md": b"x"}, self.wd)
        self.assertIn("outside the work dir", str(exc.exception))
        self.assertFalse((self.wd.parent / "escape.md").exists())        # the escape file was NOT created

    def test_build_uses_the_bundle_not_the_descriptor_src(self):
        # The seat has no sender filesystem: build_workspace with a bundle must NOT read files[].src. The spec
        # names a src that does not exist here; the build still succeeds, from the bundle.
        import apu.run as run_mod
        spec = {"name": "x", "repos": [], "files": [{"src": "not-on-this-disk.md", "dest": "memory/seed.md"}]}
        run_mod.build_workspace(spec, self.wd, [], base=self.wd, cache_root=self.wd,
                                mcp_servers={}, files_bundle={"memory/seed.md": b"from the bundle\n"})
        diagnostic_ok = bool(((self.wd / "memory" / "seed.md").read_bytes()) == (b"from the bundle\n"))
        self.assertTrue(diagnostic_ok, 'diagnostic check failed: tests/test_send.py:248')

    def test_remote_files_entry_is_refused_by_name_at_the_seat(self):
        # team-apuq U3 B1: a remote source not in the bundle must be refused by NAME at the seat, not dropped.
        import apu.run as run_mod
        spec = {"name": "x", "repos": [], "files": [{"src": "gs://bucket/obj", "dest": "a/obj"}]}
        with self.assertRaises(run_mod.RunError) as exc:
            run_mod.build_workspace(spec, self.wd, [], base=self.wd, cache_root=self.wd,
                                    mcp_servers={}, files_bundle={})
        self.assertIn("gs://bucket/obj", str(exc.exception))
        self.assertIn("remote source", str(exc.exception))

    def test_crafted_dest_is_a_named_refusal_not_a_raw_error(self):
        # security-check B1: a NUL in a dest raises ValueError deep in os; it must surface as a named FetchError,
        # never a raw traceback.
        with self.assertRaises(FetchError) as exc:
            place_bundle({"a\x00b": b"x"}, self.wd)
        self.assertIn("cannot place", str(exc.exception))

    def test_escape_refusal_reprs_the_path_no_raw_control_bytes(self):
        # security-check B2: a newline/ESC in the dest must not reach stderr raw — the message repr's both the
        # dest and the resolved path.
        with self.assertRaises(FetchError) as exc:
            place_bundle({"../ev\nil.md": b"x"}, self.wd)
        self.assertNotIn("\n", str(exc.exception))   # the newline is repr-escaped, never raw on stderr


class SendFlow(unittest.TestCase):
    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory(prefix="snd-")
        self.tmp = Path(self._tmp.name)
        self.addCleanup(self._tmp.cleanup)
        self._prev = os.environ.get("APU_CACHE")             # restore, don't pop (U1 N1)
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

    def test_send_builds_and_answers_offline(self):
        fc = FakeCloud(held_orgs={"bagent"})
        result = send(self.spec, "bagent", fc, "name the repos", base=self.tmp)
        diagnostic_ok = bool(("alpha-dir") in (result.answer))
        self.assertTrue(diagnostic_ok, 'diagnostic check failed: tests/test_send.py:296')           # the seat built the workspace; the echo answer names it
        self.assertEqual(len(fc.seats), 1)                   # one seat provisioned+run (not destroyed here)
        self.assertGreaterEqual(result.seconds, 0.0)

    def test_send_provisions_with_a_plan_bound_receipt(self):
        # N2 cascade: send must build an Approval bound to the plan, not pass a bare marker that any provision
        # takes. Capture the receipt provision receives and check it matches plan(spec).
        fc = FakeCloud(held_orgs={"bagent"})
        got = {}
        real = fc.provision

        def capture(descriptor, approval=None, bundle=None, *, identity=None):
            got["approval"] = approval
            self.assertEqual(identity.org, "bagent")
            return real(descriptor, approval=approval, bundle=bundle, identity=identity)

        fc.provision = capture
        send(self.spec, "bagent", fc, "name the repos", base=self.tmp)
        self.assertIsInstance(got["approval"], Approval)                         # a real receipt, not "send"
        # self.spec has no files, so the bundle is empty and the receipt equals the descriptor-only plan
        self.assertEqual(got["approval"].plan_hash, fc.plan(self.spec).plan_hash)

    def test_send_receipt_covers_the_bundle(self):
        # U5: send's receipt binds the bundle, so it differs from the descriptor-only plan and matches plan(data, bundle).
        (self.tmp / "note.md").write_text("seed\n")
        spec = dict(self.spec, files=[{"src": "note.md", "dest": "memory/note.md"}])
        fc = FakeCloud(held_orgs={"bagent"})
        got = {}
        real = fc.provision

        def cap(d, approval=None, bundle=None, *, identity=None):
            got["approval"], got["bundle"] = approval, bundle
            self.assertEqual(identity.org, "bagent")
            return real(d, approval=approval, bundle=bundle, identity=identity)

        fc.provision = cap
        send(spec, "bagent", fc, "name the repos", base=self.tmp)
        diagnostic_ok = bool((got["bundle"]) == ({"memory/note.md": b"seed\n"}))
        self.assertTrue(diagnostic_ok, 'diagnostic check failed: tests/test_send.py:333')
        self.assertEqual(got["approval"].plan_hash, fc.plan(spec, got["bundle"]).plan_hash)  # bound to the bundle
        self.assertNotEqual(got["approval"].plan_hash, fc.plan(spec).plan_hash)              # ... not descriptor-only

    def test_unheld_org_refused_before_any_provision(self):
        fc = FakeCloud(held_orgs={"bagent"})
        with self.assertRaisesRegex(AuthMissing, r"no held credential for org 'other-org'"):   # names the org
            send(self.spec, "other-org", fc, "p", base=self.tmp)
        self.assertEqual(fc.seats, {})                       # resolve failed before provision

    def test_acceptance2_secret_value_in_descriptor_is_refused(self):
        bad = dict(self.spec, secrets=[{"name": "k", "ref": "sk-ant-" + "B" * 32}])  # a VALUE, not a secret:// ref
        refusals = validate(bad)                                # the validator refuses it (before any send)
        self.assertTrue(any(e.path == "secrets[0].ref" and "secret value" in e.message for e in refusals),
                        "expected a refusal naming secrets[0].ref (raw validator errors not echoed)")
