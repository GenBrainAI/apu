"""T9/G01 and G04 (APU half): walk the registered `apu` parser against the PRD §3 grammar and the P0 set, and
suggest the closest registered path for an unknown command.

The P0-set equality needs `worker start|list|stop` (A-T4) on main; until then it is red by ruling (ceo 2026-12-07)."""

from __future__ import annotations

import argparse
import contextlib
import io

import pytest

from apu import cli

# PRD §3: apu's top level is exactly these, plus --version and the deprecated aliases of §4 until announced.
TOP_LEVEL = {"add", "watch", "result", "export", "init", "run", "validate", "doctor", "version", "help",
             "completion", "api"}
# `conversation` (start | say) comes with APUQ's queue half since apuq #140: P0 by the G101 maintainer decision 2026-12-08
# 17:5xZ (GAP-2, GAP-3 are T10 blockers for J15); PRD sections 3, 4 and 7 name it.
NOUNS = {"agent", "queue", "goal", "worker", "access", "server", "deploy", "context", "auth", "config", "conversation"}
# PRD §4 "Every command today": the old names stay one minor release beside the new form.
DEPRECATED = {"fetch", "examples", "register", "list", "grant", "revoke", "enqueue", "work", "send"}
COMMON_VERBS = {"create", "list", "show", "update", "delete", "start", "stop", "status", "add", "remove", "watch", "logs"}
# `queue refusals` and `conversation show` (show is common) come with APUQ's queue half since apuq #141: P0, J15 GAP-5
# and GAP-4 of the J15 CLI design; PRD sections 3, 4 and 7 name them.
NOUN_VERBS = {"agent": {"register", "grant", "revoke", "fetch", "examples"},
              "queue": {"refusals"},
              "goal": {"result", "export", "cancel", "retry", "verify"},
              "conversation": {"say"},
              "access": {"grant", "revoke", "hash-token"},
              "deploy": {"plan", "apply", "destroy"}, "context": {"use"},
              "auth": {"login", "logout"}, "config": {"get", "set"}}
SHORTCUTS = {"add", "watch", "result", "export"}
# PRD §7 row P0, the whole `apu` tree: APUQ's queue half (mounted), APU's own commands and the four shortcuts.
P0_SET = {("server", "start"), ("server", "stop"), ("server", "status"), ("queue", "create"), ("queue", "list"),
          ("goal", "add"), ("goal", "list"), ("goal", "result"), ("goal", "export"), ("goal", "watch"),
          ("goal", "logs"), ("help", ""), ("init", ""), ("run", ""), ("validate", ""),
          ("worker", "start"), ("worker", "list"), ("worker", "stop"),
          ("conversation", "start"), ("conversation", "say"), ("conversation", "show"), ("queue", "refusals"),
          ("add", ""), ("watch", ""), ("result", ""), ("export", "")}


def _choices(parser: argparse.ArgumentParser) -> dict[str, argparse.ArgumentParser]:
    found = {}
    for action in parser._actions:  # noqa: SLF001 - the walk reads argparse's registered subparsers
        if isinstance(action, argparse._SubParsersAction):  # noqa: SLF001
            found.update(action.choices)
    return found


def _walk():
    """(top-level parsers, every registered (noun, verb) leaf outside the deprecated aliases)."""
    top = _choices(cli.build_parser())
    leaves = set()
    for name, parser in top.items():
        if name in DEPRECATED:
            continue
        verbs = _choices(parser)
        leaves.update((name, verb) for verb in verbs) if verbs else leaves.add((name, ""))
    return top, leaves


def test_top_level_names_are_the_prd_allowlist():
    top, _ = _walk()
    extra = sorted(set(top) - TOP_LEVEL - NOUNS - DEPRECATED)
    assert not extra, f"top-level names outside the PRD §3 allowlist: {extra}"


def test_every_verb_is_common_or_listed_for_its_noun():
    _, leaves = _walk()
    bad = sorted((n, v) for n, v in leaves if v and v not in COMMON_VERBS | NOUN_VERBS.get(n, set()))
    assert not bad, f"verbs outside the PRD §3 lists: {bad}"


def test_every_apu_command_carries_a_phase():
    top, _ = _walk()
    from apuq.cli import tree
    queue_half = set(tree.NOUNS) | set(tree.ALIASES)
    own = set(top) - queue_half
    missing = sorted(own - set(cli.PHASES))
    assert not missing, f"apu commands without a phase: {missing}"
    bad = sorted(name for name, phase in cli.PHASES.items() if phase not in {"P0", "P1", "P2", "P3", "deprecated"})
    assert not bad, f"phases outside P0..P3/deprecated: {bad}"
    assert all(c.phase in {"P0", "P1", "P2", "P3"} for c in tree.COMMANDS)


def test_registered_p0_equals_the_p0_set():
    _, leaves = _walk()
    missing, extra = sorted(P0_SET - leaves), sorted(leaves - P0_SET)
    assert not missing and not extra, f"P0 tree differs from PRD §7: missing {missing}, extra {extra}"


def test_each_shortcut_is_the_goal_verb():
    top, _ = _walk()
    goal = _choices(top["goal"])
    for verb in SHORTCUTS:
        same = top[verb].get_default("_command") is goal[verb].get_default("_command")
        assert same, f"`apu {verb}` is not the same command as `apu goal {verb}`"


def _run(argv):
    err, out = io.StringIO(), io.StringIO()
    with contextlib.redirect_stderr(err), contextlib.redirect_stdout(out):
        try:
            code = cli.main(argv)
        except SystemExit as e:
            code = e.code
    return code, out.getvalue(), err.getvalue()


def test_did_you_mean_goal_add():
    code, out, err = _run(["goal", "ad"])
    suggested = "did you mean 'goal add'?" in err
    has_try = "try: apu goal --help" in err.splitlines()
    diagnostic_ok = bool(code == 2 and out == "" and suggested and has_try)
    assert diagnostic_ok, "`apu goal ad` must exit 2 suggesting goal add"


@pytest.mark.parametrize("argv, suggestion", [
    (["qeue", "list"], "did you mean 'queue'?"),
    (["valdate"], "did you mean 'validate'?"),
    (["server", "stauts"], "did you mean 'server status'?"),
])
def test_did_you_mean_other_paths(argv, suggestion):
    code, out, err = _run(argv)
    diagnostic_ok = bool(code == 2 and out == "" and suggestion in err)
    assert diagnostic_ok, f"{argv}: no suggestion {suggestion!r}"


def test_p1_noun_is_refused_as_unknown_not_stubbed():
    """Ruling (ceo 2026-12-07): a P1 noun such as `context` is the unknown-command refusal (exit 2, invalid choice,
    try:), never a stub that pretends the command exists."""
    code, out, err = _run(["context", "list"])
    refused = "invalid choice: 'context'" in err and "try: apu --help" in err.splitlines()
    diagnostic_ok = bool(code == 2 and out == "" and refused)
    assert diagnostic_ok, "`apu context list` must be the unknown-command refusal"


def test_no_suggestion_for_a_far_name():
    code, _, err = _run(["zzzzzz"])
    diagnostic_ok = bool(code == 2 and "did you mean" not in err)
    assert diagnostic_ok, "a name close to nothing gets no suggestion"
