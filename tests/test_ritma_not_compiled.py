"""B-0690: APU refuses a Ritma run config that declares a sandbox RESTRICTION claude-code cannot enforce.

Ritma's `ritma build` (F7) ALWAYS lists sandbox.network and sandbox.tier under `not_compiled` (they are
required and never compiled for claude-code), and sandbox.fs whenever it is declared. So APU must decide on
the VALUE, not the key: network "open", tier "full" and fs granting root ('/') restrict nothing, and must
run; network none/allowlist, tier read_only/workspace_write, and a path-restricted fs are restrictions the
harness cannot apply, and must be refused by name.

The `not_compiled` fixtures below are the REAL `build()` output measured from Ritma F7 a4a67ff (ritma isn't an
APU dependency, so the gate is tested on those measured values; a true cross-package build test belongs in an
integration suite where both are installed). F7 is unmerged, hence fixtures.
"""
import json
import os
import sys
import tempfile
import unittest
from pathlib import Path

from apu.harness import HarnessError, RITMA_SANDBOX_UNRESTRICTED, RitmaHarness, ritma_not_compiled_gate, ritma_run_flags

# Measured from Ritma F7 a4a67ff build() output:
NC_CLAUDE_CODE = {"sandbox.fs": {"read": ["."], "write": ["."]}, "sandbox.hosts": ["github.com", "pypi.org"],
                  "sandbox.network": "allowlist", "sandbox.tier": "workspace_write", "memory.long_term": "facts_file"}
NC_MINIMAL = {"sandbox.fs": {"read": [], "write": []}, "sandbox.network": "none", "sandbox.tier": "read_only"}
NC_OPEN = {"sandbox.network": "open", "sandbox.tier": "full"}                       # a fully-open manifest
NC_OPEN_FS_ROOT = {"sandbox.network": "open", "sandbox.tier": "full",
                   "sandbox.fs": {"read": ["/"], "write": ["/"]}}


def cfg(not_compiled):
    return {"ritma": 1, "target": "claude-code", "not_compiled": not_compiled}


class Gate(unittest.TestCase):
    def test_claude_code_base_is_refused(self):           # real base declares real restrictions
        with self.assertRaises(HarnessError) as exc:
            ritma_not_compiled_gate(cfg(NC_CLAUDE_CODE))
        self.assertIn("cannot be enforced by claude-code", str(exc.exception))

    def test_minimal_base_is_refused(self):
        with self.assertRaises(HarnessError):
            ritma_not_compiled_gate(cfg(NC_MINIMAL))

    def test_fully_open_config_runs(self):                # network open + tier full restrict nothing
        diagnostic_ok = bool((ritma_not_compiled_gate(cfg(NC_OPEN))) == (""))
        self.assertTrue(diagnostic_ok, 'diagnostic check failed: tests/test_ritma_not_compiled.py:46')     # no refusal, no warning

    def test_fs_granting_root_is_not_a_restriction(self):
        diagnostic_ok = bool((ritma_not_compiled_gate(cfg(NC_OPEN_FS_ROOT))) == (""))
        self.assertTrue(diagnostic_ok, 'diagnostic check failed: tests/test_ritma_not_compiled.py:49')

    def test_a_path_restricted_fs_alone_is_refused(self):  # network/tier open, only fs restricts
        with self.assertRaises(HarnessError) as exc:
            ritma_not_compiled_gate(cfg({"sandbox.network": "open", "sandbox.tier": "full",
                                         "sandbox.fs": {"read": ["."], "write": ["."]}}))
        self.assertIn("sandbox.fs", str(exc.exception))

    def test_network_open_but_tier_restricted_is_refused(self):
        with self.assertRaises(HarnessError) as exc:
            ritma_not_compiled_gate(cfg({"sandbox.network": "open", "sandbox.tier": "read_only"}))
        self.assertIn("sandbox.tier", str(exc.exception))

    def test_capability_fields_warn_and_do_not_refuse(self):
        # must still report the sandbox (network+tier) to pass the fail-closed gate; then capability fields warn
        warning = ritma_not_compiled_gate(cfg({"sandbox.network": "open", "sandbox.tier": "full",
                                               "memory.long_term": "facts_file", "planner.mode": "react"}))
        self.assertTrue(warning)
        self.assertIn("memory.long_term", warning)
        self.assertIn("planner.mode", warning)

    def test_open_sandbox_with_a_capability_field_warns_only_about_the_capability(self):
        warning = ritma_not_compiled_gate(cfg({"sandbox.network": "open", "sandbox.tier": "full",
                                               "memory.long_term": "facts_file"}))
        self.assertIn("memory.long_term", warning)        # warns about memory
        self.assertNotIn("sandbox", warning)              # ... not the no-op sandbox fields

    def test_fail_closed_when_the_sandbox_is_not_reported(self):
        # RS-0015 B1: a config that does not REPORT its sandbox is refused (not silently run). Covers today's
        # Ritma main (no not_compiled at all), None, a list, a string, {}, and a dict missing network or tier.
        for nc in (None, [], "x", {}, {"sandbox.network": "open"}, {"sandbox.tier": "full"},
                   {"memory.long_term": "facts_file"}):
            config = {"ritma": 1, "target": "claude-code"} if nc is None else {"not_compiled": nc}
            with self.assertRaises(HarnessError) as exc:
                ritma_not_compiled_gate(config)
            self.assertIn("does not report its sandbox", str(exc.exception))

    def test_fs_string_value_is_refused_not_a_substring_match(self):
        # RS-0015 B2: a STRING fs value must not pass via `"/" in "/tmp"`. A non-root/non-canonical member too.
        for fs in ({"read": "/tmp", "write": "/home/x"}, {"read": ["/tmp"], "write": ["/tmp"]},
                   {"read": ["//"], "write": ["//"]}, {"read": ["/."], "write": ["/."]},
                   {"read": ["/tmp/.."], "write": ["/tmp/.."]}):
            with self.assertRaises(HarnessError) as exc:
                ritma_not_compiled_gate(cfg({"sandbox.network": "open", "sandbox.tier": "full", "sandbox.fs": fs}))
            self.assertIn("sandbox.fs", str(exc.exception))

    def test_approval_refused_unless_never(self):
        with self.assertRaises(HarnessError) as exc:
            ritma_not_compiled_gate(cfg({"sandbox.network": "open", "sandbox.tier": "full",
                                         "sandbox.approval": "on_request"}))
        self.assertIn("sandbox.approval", str(exc.exception))
        diagnostic_ok = bool((ritma_not_compiled_gate(cfg({"sandbox.network": "open", "sandbox.tier": "full",
                                                      "sandbox.approval": "never"}))) == (""))
        self.assertTrue(diagnostic_ok, 'diagnostic check failed: tests/test_ritma_not_compiled.py:100')   # never is fine

    def test_case_and_whitespace_variants_refuse(self):
        for net in ("Open", " open", "open "):
            with self.assertRaises(HarnessError):
                ritma_not_compiled_gate(cfg({"sandbox.network": net, "sandbox.tier": "full"}))

    def test_unrecognised_sandbox_field_is_refused_not_warned(self):
        # team-apuq NIT: a sandbox.* field not in the table (sandbox.hosts, or a future one) fails SAFE.
        for field, value in (("sandbox.hosts", ["github.com"]), ("sandbox.quantum", "on")):
            with self.assertRaises(HarnessError) as exc:
                ritma_not_compiled_gate(cfg({"sandbox.network": "open", "sandbox.tier": "full", field: value}))
            self.assertIn(field, str(exc.exception))
            self.assertIn("unrecognised sandbox", str(exc.exception))

    def test_new_run_flag_keys_pass_the_gate(self):
        # Ritma bench: effort/permission_mode/agents are top-level config keys, not not_compiled fields, so the
        # gate neither refuses nor warns on them; their listed leftovers (a non-plan planner.mode, an uncompiled
        # subagent) are capability gaps -> advisory only.
        config = {**cfg({"sandbox.network": "open", "sandbox.tier": "full", "planner.mode": "todo",
                         "subagents[1]": {"name": "f", "provider": "fork"}}),
                  "effort": "high", "permission_mode": None, "tools": ["Read"],   # an agent's tools are the session's
                  "agents": {"explorer": {"description": "d", "prompt": "p", "tools": ["Read"]}}}
        warning = ritma_not_compiled_gate(config)
        self.assertIn("planner.mode", warning)
        self.assertIn("subagents[1]", warning)
        listed = warning.split(": ", 1)[1].split(", ")
        self.assertFalse({"effort", "permission_mode", "agents"} & set(listed))
        self.assertEqual(ritma_run_flags(config)[:2], ["--effort", "high"])

    def test_policy_is_one_table(self):
        self.assertEqual(set(RITMA_SANDBOX_UNRESTRICTED),
                         {"sandbox.network", "sandbox.tier", "sandbox.approval", "sandbox.fs"})


class PrepareThroughFakeRitma(unittest.TestCase):
    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory(prefix="rnc-")
        self.tmp = Path(self._tmp.name)
        self.addCleanup(self._tmp.cleanup)
        self._prev = os.environ.get("APU_RITMA")
        self.addCleanup(self._restore)

    def _restore(self):
        if self._prev is None:
            os.environ.pop("APU_RITMA", None)
        else:
            os.environ["APU_RITMA"] = self._prev

    def _fake_ritma(self, not_compiled):
        config = {**cfg(not_compiled), "model": "sonnet"}  # valid model so preparation reaches the sandbox gate
        script = self.tmp / "fake_ritma.py"
        script.write_text("import json, sys\n"
                          f"print(json.dumps({json.dumps(config)}))\n")
        os.environ["APU_RITMA"] = f"{sys.executable} {script}"
        return RitmaHarness(), {"harness": {"manifest": "m.yaml"}}

    def test_prepare_refuses_the_real_claude_code_base(self):
        h, spec = self._fake_ritma(NC_CLAUDE_CODE)
        with self.assertRaises(HarnessError) as exc:
            h.prepare(spec, self.tmp)
        self.assertIn("cannot be enforced by claude-code", str(exc.exception))

    def test_prepare_runs_a_fully_open_config_with_a_capability_warning(self):
        h, spec = self._fake_ritma({"sandbox.network": "open", "sandbox.tier": "full",
                                    "memory.long_term": "facts_file"})
        h.prepare(spec, self.tmp)                          # no raise
        self.assertEqual(h.config.get("target"), "claude-code")
