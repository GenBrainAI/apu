"""G016 U1: build_workspace is the one build `apu run` and a cloud Place share, so a seat produces the same
workspace. No network, no model, no PAM slot: a local bare repo over file://, run under unittest."""
import json
import os
import subprocess
import tempfile
import unittest
from pathlib import Path

import apu.run as run_mod
from apu.cache import Cache, cache_root
from apu.run import build_workspace, check_repos, prepare_mirrors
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


class BuildWorkspace(unittest.TestCase):
    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory(prefix="bw-")
        self.tmp = Path(self._tmp.name)
        self.addCleanup(self._tmp.cleanup)
        self._prev = os.environ.get("APU_CACHE")          # restore, don't pop (U1 N1)
        os.environ["APU_CACHE"] = str(self.tmp / "cache")
        self.addCleanup(self._restore_cache)
        url = bare_repo(self.tmp, "alpha", {"CLAUDE.md": "alpha ctx\n", "a.txt": "a"})
        self.spec = {"name": "t-agent", "model": {"provider": "anthropic", "id": "x"},
                     "repos": [{"url": url, "ref": "main", "path": "alpha-dir"}],
                     "context": ["alpha-dir/CLAUDE.md"],
                     "mcp": [{"name": "m", "url": "https://x/mcp"}]}

    def _restore_cache(self):
        if self._prev is None:
            os.environ.pop("APU_CACHE", None)
        else:
            os.environ["APU_CACHE"] = self._prev

    def _mirrors(self):
        cache = Cache(cache_root())
        check_repos(self.spec, cache=cache)
        return cache, prepare_mirrors(self.spec, cache, False)

    def test_materializes_repo_context_and_mcp(self):
        cache, mirrors = self._mirrors()
        workdir = self.tmp / "wd"
        workdir.mkdir()
        cfg = build_workspace(self.spec, workdir, mirrors, base=self.tmp, cache_root=cache.root, mcp_servers={})
        self.assertTrue((workdir / "alpha-dir" / "a.txt").is_file())                 # repo worktree at its path
        self.assertIn("@alpha-dir/CLAUDE.md", (workdir / "CLAUDE.md").read_text())    # context imported
        diagnostic_ok = bool(("m") in (json.loads((workdir / ".mcp.json").read_text())["mcpServers"]))
        self.assertTrue(diagnostic_ok, 'diagnostic check failed: tests/test_build_workspace.py:62')  # the yaml's mcp
        diagnostic_ok = bool((cfg) == (workdir / ".mcp.json"))
        self.assertTrue(diagnostic_ok, 'diagnostic check failed: tests/test_build_workspace.py:64')

    def test_harness_extras_are_separable_in_mcp(self):
        # N3: harness-injected servers merge into .mcp.json; only the yaml's own entries are the descriptor's.
        cache, mirrors = self._mirrors()
        wd = self.tmp / "wd2"
        wd.mkdir()
        build_workspace(self.spec, wd, mirrors, base=self.tmp, cache_root=cache.root,
                        mcp_servers={"harness-extra": {"url": "https://h/mcp"}})
        servers = json.loads((wd / ".mcp.json").read_text())["mcpServers"]
        diagnostic_ok = bool(("m") in (servers))
        self.assertTrue(diagnostic_ok, 'diagnostic check failed: tests/test_build_workspace.py:73')                 # the descriptor's own entry
        diagnostic_ok = bool(("harness-extra") in (servers))
        self.assertTrue(diagnostic_ok, 'diagnostic check failed: tests/test_build_workspace.py:74')      # a harness extra, separable by key

    def test_run_delegates_the_build_to_build_workspace(self):
        # U1 N2: run() must build through build_workspace (the one build a cloud Place reuses), not inline it.
        # Spy that records the call and delegates to the real build, so the echo harness still answers.
        real = run_mod.build_workspace
        calls = []

        def spy(*a, **k):
            calls.append((a, k))
            return real(*a, **k)

        run_mod.build_workspace = spy
        try:
            result = run_mod.run(self.spec, "name the repos", harness_name="echo", base=self.tmp)
        finally:
            run_mod.build_workspace = real
        self.assertEqual(len(calls), 1)                      # run() delegated the build exactly once
        diagnostic_ok = bool(("alpha-dir") in (result.answer))
        self.assertTrue(diagnostic_ok, 'diagnostic check failed: tests/test_build_workspace.py:92')            # ... and the built workspace answered
