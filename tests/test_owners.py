"""G017: an APU agent belongs to an owner; another user cannot list, run or enqueue to it
without a grant. The grant model and refusal wording mirror APUQ (design §6)."""

from __future__ import annotations

import pytest

from apu import cli
from apu.registry import MissingGrant, Registry, RoleRefused

from test_run import bare_repo, write_spec

A, B = "alice", "bob"


@pytest.fixture
def spec(tmp_path):
    repo = bare_repo(tmp_path, "alpha", {"a.txt": "a"})
    return write_spec(tmp_path, [{"url": repo, "path": "alpha-dir"}])


@pytest.fixture
def registered(spec, capsys):
    assert cli.main(["register", str(spec), "--as", A]) == 0
    diagnostic_ok = bool(capsys.readouterr().out.strip() == f"registered t-agent owner {A}")
    assert diagnostic_ok, 'diagnostic check failed: tests/test_owners.py:25'
    return spec


def out_err(capsys):
    r = capsys.readouterr()
    return r.out, r.err


def test_registry_lives_under_apu_home(registered, apu_home):
    assert (apu_home / "registry.db").is_file()
    assert Registry().agent("t-agent").owner == A


def test_b_without_grant_cannot_list_run_or_enqueue(registered, tmp_path, capsys):
    assert cli.main(["list", "--as", A]) == 0
    assert out_err(capsys)[0] == f"t-agent\towner={A}\trights=view,run,write\n"  # control: the owner sees it
    assert cli.main(["list", "--as", B]) == 0
    assert out_err(capsys)[0] == ""

    for target in (str(registered), "t-agent"):  # by file and by registered name
        code = cli.main(["run", target, "--as", B, "--prompt", "hi", "--workdir", str(tmp_path / "w-b")])
        out, err = out_err(capsys)
        assert code == 1
        diagnostic_ok = bool(err.strip() == f"missing grant: run on t-agent for {B}")
        assert diagnostic_ok, 'diagnostic check failed: tests/test_owners.py:50'
        assert "TIMING" not in out
    assert not (tmp_path / "w-b").exists()  # refused before anything was prepared

    assert cli.main(["enqueue", "t-agent", "--as", B, "--prompt", "do it"]) == 1
    assert out_err(capsys)[1].strip() == f"missing grant: write on t-agent for {B}"
    assert Registry().queued("t-agent") == []


def test_b_list_named_agent_refused_until_view_granted(registered, capsys):
    """Acceptance 2 for list: naming the agent is refused with the missing grant; a nonexistent
    name gets the same text, so existence is not revealed; plain list hides it with a count."""
    assert cli.main(["list", "t-agent", "--as", A]) == 0  # control: the owner sees it by name
    assert out_err(capsys) == (f"t-agent\towner={A}\trights=view,run,write\n", "")

    assert cli.main(["list", "t-agent", "--as", B]) == 1
    out, err = out_err(capsys)
    diagnostic_ok = bool((out, err) == ("", f"missing grant: view on t-agent for {B}\n"))
    assert diagnostic_ok, 'diagnostic check failed: tests/test_owners.py:67'

    assert cli.main(["list", "no-such-agent", "--as", B]) == 1
    out, err = out_err(capsys)
    diagnostic_ok = bool((out, err) == ("", f"missing grant: view on no-such-agent for {B}\n"))
    assert diagnostic_ok, 'diagnostic check failed: tests/test_owners.py:71'

    assert cli.main(["list", "--as", B]) == 0
    out, err = out_err(capsys)
    assert out == ""
    diagnostic_ok = bool(err == "(1 agents hidden: no view grant)\n")
    assert diagnostic_ok, 'diagnostic check failed: tests/test_owners.py:76'
    diagnostic_ok = bool("t-agent" not in err)
    assert diagnostic_ok, 'diagnostic check failed: tests/test_owners.py:77'

    assert cli.main(["list", "--as", A]) == 0  # nothing hidden from the owner: no note
    assert out_err(capsys) == (f"t-agent\towner={A}\trights=view,run,write\n", "")

    assert cli.main(["grant", "t-agent", B, "view", "--as", A]) == 0
    capsys.readouterr()
    assert cli.main(["list", "t-agent", "--as", B]) == 0
    assert out_err(capsys) == (f"t-agent\towner={A}\trights=view\n", "")
    assert cli.main(["list", "--as", B]) == 0
    assert out_err(capsys) == (f"t-agent\towner={A}\trights=view\n", "")


def test_registered_agent_needs_as(registered, capsys):
    assert cli.main(["run", str(registered), "--prompt", "hi"]) == 1
    assert "refused: run on t-agent needs --as" in out_err(capsys)[1]


def test_owner_always_runs_and_enqueues(registered, tmp_path, capsys):
    assert cli.main(["run", "t-agent", "--as", A, "--prompt", "hi", "--workdir", str(tmp_path / "w-a")]) == 0
    assert out_err(capsys)[0].startswith("alpha-dir\n")
    assert cli.main(["enqueue", "t-agent", "--as", A, "--prompt", "later"]) == 0
    assert out_err(capsys)[0].strip() == f"queued t-agent#1 by {A}"


def test_after_grant_run_b_runs_but_still_cannot_list_or_enqueue(registered, tmp_path, capsys):
    assert cli.main(["run", "t-agent", "--as", B, "--prompt", "hi", "--workdir", str(tmp_path / "w0")]) == 1
    assert out_err(capsys)[1].strip() == f"missing grant: run on t-agent for {B}"
    assert cli.main(["grant", "t-agent", B, "run", "--as", A]) == 0
    assert out_err(capsys)[0].strip() == f"granted run on t-agent for {B}"

    assert cli.main(["run", "t-agent", "--as", B, "--prompt", "hi", "--workdir", str(tmp_path / "w1")]) == 0
    out, _ = out_err(capsys)
    lines = out.splitlines()
    assert lines[0] == "alpha-dir" and lines[-1].startswith("TIMING create->answer ")
    assert (tmp_path / "w1" / "alpha-dir" / "a.txt").read_text() == "a"

    # run does not imply view or write: each right is its own grant
    assert cli.main(["list", "--as", B]) == 0
    assert out_err(capsys)[0] == ""
    assert cli.main(["enqueue", "t-agent", "--as", B, "--prompt", "x"]) == 1
    assert out_err(capsys)[1].strip() == f"missing grant: write on t-agent for {B}"


def test_view_and_write_grants(registered, capsys):
    assert cli.main(["grant", "t-agent", B, "view", "--as", A]) == 0
    assert cli.main(["grant", "t-agent", B, "write", "--as", A]) == 0
    capsys.readouterr()
    assert cli.main(["list", "--as", B]) == 0
    assert out_err(capsys)[0] == f"t-agent\towner={A}\trights=view,write\n"
    assert cli.main(["enqueue", "t-agent", "--as", B, "--prompt", "please"]) == 0
    assert out_err(capsys)[0].strip() == f"queued t-agent#1 by {B}"
    [item] = Registry().queued("t-agent")
    assert (item.actor, item.prompt, item.state) == (B, "please", "queued")


def test_known_negative_b_cannot_grant_or_revoke_on_a_agent(registered, capsys):
    assert cli.main(["grant", "t-agent", B, "run", "--as", B]) == 1
    assert out_err(capsys)[1].strip() == f"refused: grant on t-agent needs owner; {B} is not owner"
    assert "run" not in Registry().rights("t-agent", B)
    assert cli.main(["grant", "t-agent", A, "run", "--as", A]) == 0  # control: the owner may
    assert cli.main(["revoke", "t-agent", A, "run", "--as", B]) == 1
    assert out_err(capsys)[1].strip() == f"refused: revoke on t-agent needs owner; {B} is not owner"
    with pytest.raises(RoleRefused):
        Registry().grant(B, "t-agent", "carol", "view")


def test_b_cannot_take_over_by_re_registering(registered, capsys):
    assert cli.main(["register", str(registered), "--as", B]) == 1
    assert out_err(capsys)[1].strip() == f"refused: register on t-agent needs owner; {B} is not owner"
    assert Registry().agent("t-agent").owner == A


def test_revoke_takes_effect_on_next_call_and_both_are_logged(registered, tmp_path, capsys):
    assert cli.main(["grant", "t-agent", B, "run", "--as", A]) == 0
    assert cli.main(["run", "t-agent", "--as", B, "--prompt", "hi", "--workdir", str(tmp_path / "w1")]) == 0
    assert cli.main(["revoke", "t-agent", B, "run", "--as", A]) == 0
    capsys.readouterr()
    assert cli.main(["run", "t-agent", "--as", B, "--prompt", "hi", "--workdir", str(tmp_path / "w2")]) == 1
    assert out_err(capsys)[1].strip() == f"missing grant: run on t-agent for {B}"
    events = [(e.event, e.actor, e.principal, e.right) for e in Registry().log("t-agent")
              if e.event in ("grant", "revoke")]
    assert events == [("grant", A, B, "run"), ("revoke", A, B, "run")]


def test_grant_names_an_identity_not_a_prefix_and_rights_are_checked():
    reg = Registry()
    reg.register(A, "x", "name: x\n", "/")
    reg.grant(A, "x", "bob", "run")
    with pytest.raises(MissingGrant, match="^missing grant: run on x for bob/2$"):
        reg.require("x", "bob/2", "run")
    with pytest.raises(Exception, match="right must be one of"):
        reg.grant(A, "x", B, "admin")


def test_unknown_agent_is_named(capsys):
    assert cli.main(["enqueue", "nope", "--as", A, "--prompt", "x"]) == 1
    assert out_err(capsys)[1].strip() == "agent nope: not registered"
