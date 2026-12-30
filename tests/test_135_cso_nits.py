"""apu #135 CSO r2 NITs (board seeds/cso/2026-11-29-apu-135-cso-r2.md).

N-a: a LOCKED store (another connection holds BEGIN IMMEDIATE) refuses like a read-only one: an
unknown and a real agent get the same exit code and text, so a lock is no existence oracle.
N-b: the schema migration is all-or-nothing: a failure part-way leaves no `refusals` table
without its append-only triggers.
"""

from __future__ import annotations

import sqlite3

import pytest

from apu import cli, registry as registry_mod
from apu.registry import Registry, RegistryStorageError
from test_readme_truth_8b29648a import A, B, _err, _make_old_store, registered, repos  # noqa: F401

SUFFIX = "; registry.db: refusal not recorded\n"


@pytest.fixture
def short_busy(monkeypatch):
    """A lock waits 0.2 s, not 10 s, so the test is quick; the code path is the same."""
    real = sqlite3.connect

    def connect(*args, **kwargs):
        kwargs["timeout"] = 0.2
        return real(*args, **kwargs)
    monkeypatch.setattr(registry_mod.sqlite3, "connect", connect)


@pytest.fixture
def locked(registered, apu_home, short_busy):
    holder = sqlite3.connect(apu_home / "registry.db", isolation_level=None)
    holder.execute("BEGIN IMMEDIATE")
    yield
    holder.execute("ROLLBACK")
    holder.close()


def test_na_a_locked_store_does_not_reveal_whether_an_agent_exists(locked, capsys):
    rc_ghost = cli.main(["list", "ghost", "--as", B])
    err_ghost = _err(capsys)
    rc_real = cli.main(["list", "t-agent", "--as", B])
    err_real = _err(capsys)
    diagnostic_ok = bool(rc_ghost == rc_real == 1)
    assert diagnostic_ok, 'an unknown and a real agent must give the same exit code on a locked store'
    diagnostic_ok = bool(err_ghost == "missing grant: view on ghost for bob" + SUFFIX)
    assert diagnostic_ok, 'an unknown agent on a locked store must get the missing-grant text plus the suffix'
    diagnostic_ok = bool(err_real == "missing grant: view on t-agent for bob" + SUFFIX)
    assert diagnostic_ok, 'a real agent on a locked store must get the missing-grant text plus the suffix'


def test_na_kn_the_owner_still_lists_a_locked_store(locked, capsys):
    diagnostic_ok = bool(cli.main(["list", "t-agent", "--as", A]) == 0)
    assert diagnostic_ok, 'reading a locked store must still work for the owner'


def _objects(db) -> set[str]:
    with sqlite3.connect(f"file:{db}?mode=ro", uri=True) as c:
        return {row[0] for row in c.execute("SELECT name FROM sqlite_master WHERE type IN ('table','trigger')")}


def test_nb_a_failed_migration_leaves_no_refusals_table_without_its_triggers(registered, apu_home, monkeypatch):
    db = apu_home / "registry.db"
    _make_old_store(db)
    broken = registry_mod.SCHEMA.replace(
        "CREATE TRIGGER IF NOT EXISTS refusals_no_update",
        "INSERT INTO no_such_table VALUES (1);\nCREATE TRIGGER IF NOT EXISTS refusals_no_update", 1)
    diagnostic_ok = bool(broken != registry_mod.SCHEMA)
    assert diagnostic_ok, 'the failure must be injected between the refusals table and its triggers'
    monkeypatch.setattr(registry_mod, "SCHEMA", broken)
    try:
        Registry(db)
    except RegistryStorageError:
        pass
    objects = _objects(db)
    diagnostic_ok = bool("refusals" not in objects)
    assert diagnostic_ok, 'a failed migration kept the refusals table'
    diagnostic_ok = bool(not {"refusals_no_update", "refusals_no_delete"} & objects)
    assert diagnostic_ok, 'a failed migration kept a trigger'


def test_nb_kn_a_complete_migration_creates_the_table_and_both_triggers(registered, apu_home):
    db = apu_home / "registry.db"
    _make_old_store(db)
    Registry(db)
    diagnostic_ok = bool({"refusals", "refusals_no_update", "refusals_no_delete"} <= _objects(db))
    assert diagnostic_ok, 'the migration must create the refusals table and both triggers'


def test_nit1_an_index_with_a_trigger_name_does_not_skip_the_trigger(registered, apu_home):
    """secrev NIT-1 on 739b78ca: the completeness check compares (type, name), not names only."""
    db = apu_home / "registry.db"
    with sqlite3.connect(db) as c:
        c.executescript("DROP TRIGGER refusals_no_delete; CREATE INDEX refusals_no_delete ON log(id);")
    Registry(db)
    with sqlite3.connect(f"file:{db}?mode=ro", uri=True) as c:
        triggers = {r[0] for r in c.execute("SELECT name FROM sqlite_master WHERE type='trigger'")}
    diagnostic_ok = bool("refusals_no_delete" in triggers)
    assert diagnostic_ok, 'an index named like a trigger made the migration skip the trigger'
