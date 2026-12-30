"""APU README truth audit at e0b0e10c (task-8b29648a).

F1: `apu validate` must refuse a harness that `apu run` refuses, with the same text and exit code.
F2: `harness.manifest` is only for the ritma harness; validate refuses it anywhere else.
F3/F4: the README quotes the refusal texts the code really prints.
N4: registry.db records every refused registry call (store-errors directive), with a fixed code.
"""

from __future__ import annotations

import sqlite3
from pathlib import Path

import pytest
import yaml

from apu import cli, harness, registry as registry_mod, schema as schema_mod
from apu.registry import Registry, RegistryError, RegistryStorageError
from apu.schema import validate

from test_run import bare_repo, write_spec

ROOT = Path(__file__).resolve().parents[1]
A, B = "alice", "bob"


@pytest.fixture
def repos(tmp_path):
    return [{"url": bare_repo(tmp_path, "alpha", {"a.txt": "a"})}]


def _err(capsys):
    return capsys.readouterr().err


# F1 ---------------------------------------------------------------------------------------------

def test_validate_refuses_a_harness_run_refuses_with_the_same_text_and_rc(tmp_path, repos, capsys):
    spec = write_spec(tmp_path, repos, harness={"name": "gpt"})
    rc_validate = cli.main(["validate", str(spec)])
    err_validate = _err(capsys)
    rc_run = cli.main(["run", str(spec), "--prompt", "hi", "--workdir", str(tmp_path / "w")])
    err_run = _err(capsys)
    diagnostic_ok = bool(rc_validate == 1 and rc_run == 1)
    assert diagnostic_ok, 'validate and run must both exit 1 on an unsupported harness'
    diagnostic_ok = bool(err_validate.startswith("harness.name: harness gpt: not supported in v1 (supported: "))
    assert diagnostic_ok, 'validate must name harness.name and the run refusal text'
    diagnostic_ok = bool(err_validate == err_run)
    assert diagnostic_ok, 'validate and run must print the same refusal'
    diagnostic_ok = bool(not (tmp_path / "w").exists())
    assert diagnostic_ok, 'the refusal must come before the work dir'


@pytest.mark.parametrize("name", ["claude-code", "codex", "cursor", "echo"])
def test_known_negative_supported_harnesses_still_validate(tmp_path, repos, capsys, name):
    spec = write_spec(tmp_path, repos, harness={"name": name})
    diagnostic_ok = bool(cli.main(["validate", str(spec)]) == 0)
    assert diagnostic_ok, 'a supported harness must still validate'
    diagnostic_ok = bool(capsys.readouterr().out == "OK t-agent\n")
    assert diagnostic_ok, 'validate must print OK for a supported harness'


def test_ritma_with_a_manifest_still_validates(tmp_path, repos, capsys):
    spec = write_spec(tmp_path, repos, harness={"name": "ritma", "manifest": "m.yaml"})
    diagnostic_ok = bool(cli.main(["validate", str(spec)]) == 0)
    assert diagnostic_ok, 'ritma with a manifest must still validate'


def test_schema_harness_names_are_the_run_registry():
    harness.get_harness("echo")  # loads the plugin harnesses (codex, cursor)
    diagnostic_ok = bool(tuple(sorted(harness.HARNESSES)) == getattr(schema_mod, "HARNESS_NAMES", None))
    assert diagnostic_ok, 'schema HARNESS_NAMES must equal the harnesses apu run supports'


# F2 ---------------------------------------------------------------------------------------------

@pytest.mark.parametrize("name", ["claude-code", "echo", "codex", "cursor"])
def test_manifest_is_refused_outside_ritma(tmp_path, repos, capsys, name):
    spec = write_spec(tmp_path, repos, harness={"name": name, "manifest": "x.yaml"})
    diagnostic_ok = bool(cli.main(["validate", str(spec)]) == 1)
    assert diagnostic_ok, 'a manifest outside ritma must be refused'
    diagnostic_ok = bool(_err(capsys) == "harness.manifest: only for name ritma (a Ritma manifest path); "
                                         "remove it or set harness.name: ritma\n")
    assert diagnostic_ok, 'the manifest refusal text must name the field and the fix'


def test_run_on_echo_with_a_manifest_is_refused_not_ignored(tmp_path, repos, capsys):
    spec = write_spec(tmp_path, repos, harness={"name": "echo", "manifest": "x.yaml"})
    diagnostic_ok = bool(cli.main(["run", str(spec), "--prompt", "hi"]) == 1)
    assert diagnostic_ok, 'run on echo with a manifest must exit 1'
    diagnostic_ok = bool("harness.manifest: only for name ritma" in _err(capsys))
    assert diagnostic_ok, 'run must name the manifest refusal'


# F3 / F4: the README quotes the code's real text --------------------------------------------

def test_readme_quotes_the_empty_path_refusal(tmp_path):
    errors = validate({"name": "t", "model": {"provider": "p", "id": "i"},
                       "repos": [{"url": "https://host/org/repo", "path": ""}]})
    text = [str(e) for e in errors]
    diagnostic_ok = bool(text == ["repos[0].path: must not be empty"])
    assert diagnostic_ok, 'the empty path refusal text changed'
    readme = (ROOT / "README.md").read_text(encoding="utf-8")
    diagnostic_ok = bool("`repos[i].path: must not be empty`" in readme)
    assert diagnostic_ok, 'README must quote the empty path refusal'


def test_readme_names_the_unknown_run_target_refusal(apu_home, capsys):
    diagnostic_ok = bool(cli.main(["run", "ghost", "--as", A, "--prompt", "hi"]) == 2)
    assert diagnostic_ok, 'run on an unknown name must exit 2'
    diagnostic_ok = bool(_err(capsys) == "ghost: not a file and not a registered agent\n")
    assert diagnostic_ok, 'run on an unknown name text changed'
    readme = (ROOT / "README.md").read_text(encoding="utf-8")
    diagnostic_ok = bool("`<target>: not a file and not a registered agent` (exit 2)" in readme)
    assert diagnostic_ok, 'README must name the unknown run target refusal and its exit code'


def test_readme_harness_row_names_the_validate_refusal():
    readme = (ROOT / "README.md").read_text(encoding="utf-8")
    diagnostic_ok = bool("`harness.name: harness <name>: not supported in v1 (...)`" in readme)
    assert diagnostic_ok, 'README must say validate refuses an unsupported harness'
    diagnostic_ok = bool("`harness.manifest: only for name ritma" in readme)
    assert diagnostic_ok, 'README must say validate refuses a manifest outside ritma'


# N4: registry refusals are recorded --------------------------------------------------------

def _refusals(path: Path) -> list[tuple]:
    with sqlite3.connect(f"file:{path}?mode=ro", uri=True) as c:
        return c.execute('SELECT agent, actor, action, code, principal, "right" FROM refusals ORDER BY id').fetchall()


def _log_rows(path: Path) -> int:
    with sqlite3.connect(f"file:{path}?mode=ro", uri=True) as c:
        return c.execute("SELECT COUNT(*) FROM log").fetchone()[0]


@pytest.fixture
def registered(tmp_path, repos, apu_home, capsys):
    spec = write_spec(tmp_path, repos)
    assert cli.main(["register", str(spec), "--as", A]) == 0
    capsys.readouterr()
    return spec


def test_refused_registry_calls_are_recorded_with_a_fixed_code(registered, apu_home, capsys):
    db = apu_home / "registry.db"
    log_before = _log_rows(db)
    calls = [
        (["grant", "t-agent", B, "view", "--as", B], "refused: grant on t-agent needs owner; bob is not owner"),
        (["revoke", "t-agent", A, "run", "--as", B], "refused: revoke on t-agent needs owner; bob is not owner"),
        (["register", str(registered), "--as", B], "refused: register on t-agent needs owner; bob is not owner"),
        (["enqueue", "t-agent", "--as", B, "--prompt", "x"], "missing grant: write on t-agent for bob"),
        (["grant", "t-agent", B, "admin", "--as", A], "right must be one of ('view', 'run', 'write'): 'admin'"),
        (["grant", "ghost", B, "view", "--as", A], "agent ghost: not registered"),
    ]
    for argv, text in calls:
        diagnostic_ok = bool(cli.main(argv) == 1)
        assert diagnostic_ok, 'a refused registry call must exit 1'
        diagnostic_ok = bool(_err(capsys).strip() == text)
        assert diagnostic_ok, 'the refusal text must be unchanged'
    diagnostic_ok = bool(_refusals(db) == [
        ("t-agent", B, "grant", "not-owner", B, "view"),
        ("t-agent", B, "revoke", "not-owner", A, "run"),
        ("t-agent", B, "register", "not-owner", None, None),
        ("t-agent", B, "write", "missing-grant", B, "write"),
        ("t-agent", A, "grant", "invalid-right", B, None),
        ("ghost", A, "grant", "not-registered", B, "view"),
    ])
    assert diagnostic_ok, 'each refusal must be one refusals row with its fixed code'
    diagnostic_ok = bool(_log_rows(db) == log_before)
    assert diagnostic_ok, 'a refusal must not write a log row'


def test_run_and_list_refusals_are_recorded(registered, apu_home, tmp_path, capsys):
    db = apu_home / "registry.db"
    diagnostic_ok = bool(cli.main(["run", "t-agent", "--as", B, "--prompt", "hi"]) == 1)
    assert diagnostic_ok, 'run without the run grant must exit 1'
    diagnostic_ok = bool(cli.main(["list", "t-agent", "--as", B]) == 1)
    assert diagnostic_ok, 'list without the view grant must exit 1'
    capsys.readouterr()
    diagnostic_ok = bool(_refusals(db) == [("t-agent", B, "run", "missing-grant", B, "run"),
                                           ("t-agent", B, "view", "missing-grant", B, "view")])
    assert diagnostic_ok, 'run and list refusals must be recorded'


def test_known_negative_allowed_calls_record_no_refusal(registered, apu_home, capsys):
    db = apu_home / "registry.db"
    assert cli.main(["grant", "t-agent", B, "write", "--as", A]) == 0
    assert cli.main(["enqueue", "t-agent", "--as", B, "--prompt", "x"]) == 0
    assert cli.main(["register", str(registered), "--as", A]) == 0
    assert cli.main(["revoke", "t-agent", B, "write", "--as", A]) == 0
    diagnostic_ok = bool(_refusals(db) == [])
    assert diagnostic_ok, 'an allowed call must record no refusal'


def test_refusals_are_append_only_and_codes_are_fixed(registered, apu_home, capsys):
    db = apu_home / "registry.db"
    cli.main(["grant", "t-agent", B, "view", "--as", B])
    capsys.readouterr()
    with sqlite3.connect(db) as c:
        with pytest.raises(sqlite3.DatabaseError):
            c.execute("UPDATE refusals SET code = 'x'")
        with pytest.raises(sqlite3.DatabaseError):
            c.execute("DELETE FROM refusals")
        with pytest.raises(sqlite3.IntegrityError):
            c.execute("INSERT INTO refusals (ts, agent, actor, action, code) VALUES (0, 'a', 'b', 'grant', 'free text')")
    diagnostic_ok = bool(getattr(registry_mod, "REFUSAL_CODES", None) == ("not-owner", "missing-grant", "invalid-right", "not-registered"))
    assert diagnostic_ok, 'the refusal codes are a fixed set'


def test_an_unrecordable_refusal_still_refuses_and_says_so(registered, apu_home, monkeypatch, capsys):
    reg = Registry()

    def broken(*_a, **_k):
        raise RegistryStorageError("registry.db: cannot access registry storage")

    monkeypatch.setattr(reg, "_record_refusal", broken)
    with pytest.raises(RegistryError) as info:
        reg.grant(B, "t-agent", B, "view")
    diagnostic_ok = bool(str(info.value) == "refused: grant on t-agent needs owner; bob is not owner; "
                                           "registry.db: refusal not recorded")
    assert diagnostic_ok, 'an unrecorded refusal must still refuse and name that it was not recorded'
    diagnostic_ok = bool(isinstance(info.value, RegistryStorageError))
    assert diagnostic_ok, 'an unrecorded refusal is a storage error'


# CSO-CHANGES 14eac0f9 on c5b38531 ------------------------------------------------------------

def _read_only(db: Path) -> None:
    db.chmod(0o444)


def _make_old_store(db: Path) -> None:
    """The store as e0b0e10c left it: no refusals table, no triggers."""
    with sqlite3.connect(db) as c:
        c.executescript("DROP TRIGGER refusals_no_update; DROP TRIGGER refusals_no_delete; DROP TABLE refusals;")


def test_b1_a_read_only_store_does_not_reveal_whether_an_agent_exists(registered, apu_home, capsys):
    db = apu_home / "registry.db"
    _read_only(db)
    rc_ghost = cli.main(["list", "ghost", "--as", B])
    err_ghost = _err(capsys)
    rc_real = cli.main(["list", "t-agent", "--as", B])
    err_real = _err(capsys)
    diagnostic_ok = bool(rc_ghost == rc_real == 1)
    assert diagnostic_ok, 'an unknown and a real agent must give the same exit code'
    diagnostic_ok = bool(err_ghost == "missing grant: view on ghost for bob; registry.db: refusal not recorded\n")
    assert diagnostic_ok, 'an unknown agent must get the missing-grant text plus the suffix'
    diagnostic_ok = bool(err_real == "missing grant: view on t-agent for bob; registry.db: refusal not recorded\n")
    assert diagnostic_ok, 'a real agent must get the missing-grant text plus the suffix'


def test_b1_kn_a_writable_store_is_unchanged(registered, apu_home, capsys):
    db = apu_home / "registry.db"
    diagnostic_ok = bool(cli.main(["list", "ghost", "--as", B]) == 1)
    assert diagnostic_ok, 'an unknown agent must exit 1'
    diagnostic_ok = bool(_err(capsys) == "missing grant: view on ghost for bob\n")
    assert diagnostic_ok, 'a writable store keeps the plain missing-grant text'
    diagnostic_ok = bool(_refusals(db) == [("ghost", B, "view", "not-registered", B, "view")])
    assert diagnostic_ok, 'a writable store records the refusal'


def test_n1_a_read_only_old_store_still_opens(registered, apu_home, capsys):
    db = apu_home / "registry.db"
    _make_old_store(db)
    _read_only(db)
    diagnostic_ok = bool(cli.main(["list", "t-agent", "--as", A]) == 0)
    assert diagnostic_ok, 'the owner must still list a read-only old store'
    diagnostic_ok = bool(capsys.readouterr().out == "t-agent\towner=alice\trights=view,run,write\n")
    assert diagnostic_ok, 'the owner must see its agent'
    diagnostic_ok = bool(cli.main(["list", "t-agent", "--as", B]) == 1)
    assert diagnostic_ok, 'a missing grant must still exit 1'
    diagnostic_ok = bool(_err(capsys) == "missing grant: view on t-agent for bob; registry.db: refusal not recorded\n")
    assert diagnostic_ok, 'the refusal must say it was not recorded'


def test_n1_kn_a_writable_old_store_is_migrated_and_records(registered, apu_home, capsys):
    db = apu_home / "registry.db"
    _make_old_store(db)
    diagnostic_ok = bool(cli.main(["list", "t-agent", "--as", B]) == 1)
    assert diagnostic_ok, 'a missing grant must exit 1'
    diagnostic_ok = bool(_err(capsys) == "missing grant: view on t-agent for bob\n")
    assert diagnostic_ok, 'a writable old store records, so no suffix'
    diagnostic_ok = bool(_refusals(db) == [("t-agent", B, "view", "missing-grant", B, "view")])
    assert diagnostic_ok, 'the migrated store holds the refusal'


def test_n2_stored_typed_names_are_capped_with_a_marker(registered, apu_home, capsys):
    db = apu_home / "registry.db"
    long_agent, long_actor = "g" * 500, "b" * 500
    cli.main(["grant", long_agent, B, "view", "--as", A])
    cli.main(["grant", "t-agent", long_actor, "view", "--as", long_actor])
    capsys.readouterr()
    (agent0, _, _, _, _, _), (_, actor1, _, _, principal1, _) = _refusals(db)
    cap, marker = registry_mod.STORED_NAME_MAX, registry_mod.TRUNCATED_MARKER
    diagnostic_ok = bool(cap == 128 and marker)
    assert diagnostic_ok, 'the cap is 128 characters with a marker'
    for stored, typed in ((agent0, long_agent), (actor1, long_actor), (principal1, long_actor)):
        diagnostic_ok = bool(len(stored) == cap and stored.endswith(marker) and typed.startswith(stored[:-len(marker)]))
        assert diagnostic_ok, 'a long typed name is stored as its first characters plus the marker'


def test_n2_kn_a_name_at_the_cap_is_stored_unchanged(registered, apu_home, capsys):
    db = apu_home / "registry.db"
    name = "n" * 128
    cli.main(["grant", name, B, "view", "--as", A])
    capsys.readouterr()
    diagnostic_ok = bool(_refusals(db)[0][0] == name)
    assert diagnostic_ok, 'a name of exactly 128 characters is stored as typed'


def test_readme_documents_the_cso_changes_and_f5_n6():
    text = (ROOT / "README.md").read_text()
    diagnostic_ok = bool("first 128 characters" in text and "never prunes" in text)
    assert diagnostic_ok, 'N2: the README states the cap and that apu never prunes the refusals'
    diagnostic_ok = bool("even with `--harness`" in text)
    assert diagnostic_ok, 'N3: the README says an invalid yaml is refused even with --harness'
    diagnostic_ok = bool("--skip-git-repo-check --color never --output-last-message" in text)
    assert diagnostic_ok, 'F5: the codex shape names --color never'
    diagnostic_ok = bool("Its `cli-config.json` is read-only:" not in text and "read-only posture" in text)
    assert diagnostic_ok, 'N6: read-only names the posture, not the file mode'
