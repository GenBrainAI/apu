"""The APU agent registry: an owner per agent, grants (principal, right), a grant log and a queue.

The grant model follows the same owner/grant design as APUQ's:
the owner holds every right; anyone else holds only what the owner granted, by exact identity;
only the owner grants or revokes, and every grant and revoke is logged. The refusal wording is
the same contract: ``missing grant: <right> on <agent> for <principal>`` and
``refused: <action> on <agent> needs owner; <actor> is not owner``.

Rights: ``view`` (see it in ``apu list``), ``run`` (``apu run``), ``write`` (enqueue to its queue).
Storage: SQLite at ``$APU_HOME/registry.db``, else ``~/.local/share/apu/registry.db``.

Every refused registry call is one append-only ``refusals`` row (agent, actor, action, a fixed code from
``REFUSAL_CODES``, principal, right), so a reader of the store sees refusals as well as successes. The
stored ``right`` is NULL unless it is one of ``RIGHTS``: an invalid right is never stored as typed.
"""

from __future__ import annotations

from contextlib import contextmanager
import os
import re
import sqlite3
import time
from dataclasses import dataclass
from pathlib import Path

RIGHTS = ("view", "run", "write")
REFUSAL_CODES = ("not-owner", "missing-grant", "invalid-right", "not-registered")
# A refusals row stores the typed agent, actor and principal; a longer one keeps its first characters and ends
# in TRUNCATED_MARKER, STORED_NAME_MAX characters in all (CSO N2), so one refused call stays a bounded row.
STORED_NAME_MAX = 128
TRUNCATED_MARKER = "...[truncated]"


def _capped(value: str | None) -> str | None:
    if value is None or len(value) <= STORED_NAME_MAX:
        return value
    return value[:STORED_NAME_MAX - len(TRUNCATED_MARKER)] + TRUNCATED_MARKER


class RegistryError(Exception):
    status = 400


class RegistryStorageError(RegistryError):
    """Storage failure, distinct from an authorization refusal."""


class RefusalNotRecorded(RegistryStorageError):
    """A refusal the store could not record: still a refusal, its text plus ``; registry.db: refusal not recorded``.
    ``refusal`` is the original error, so a caller that hides existence can replace its text (CSO B1)."""

    def __init__(self, refusal: RegistryError):
        super().__init__(f"{refusal}; registry.db: refusal not recorded")
        self.refusal = refusal


class MissingGrant(RegistryError):
    """A principal lacks a right on an agent. The message is the contract."""

    status = 403

    def __init__(self, right: str, agent: str, principal: str):
        self.right, self.agent, self.principal = right, agent, principal
        super().__init__(f"missing grant: {right} on {agent} for {principal}")


class RoleRefused(RegistryError):
    """A move only the owner may make, by someone else; names the role it needed."""

    status = 403

    def __init__(self, action: str, agent: str, role: str, actor: str):
        self.action, self.agent, self.role, self.actor = action, agent, role, actor
        super().__init__(f"refused: {action} on {agent} needs {role}; {actor} is not {role}")


class NotFound(RegistryError):
    status = 404


class InvalidRight(RegistryError):
    status = 422


@dataclass(frozen=True)
class Agent:
    name: str
    owner: str
    spec_yaml: str
    base: str  # the directory the yaml was registered from (relative paths resolve against it)


@dataclass(frozen=True)
class Event:
    id: int
    ts: float
    agent: str
    actor: str
    event: str
    principal: str | None
    right: str | None


@dataclass(frozen=True)
class QueueItem:
    id: int
    ts: float
    agent: str
    actor: str
    prompt: str
    state: str


SCHEMA = """
CREATE TABLE IF NOT EXISTS agents (
    name TEXT PRIMARY KEY, owner TEXT NOT NULL, spec_yaml TEXT NOT NULL, base TEXT NOT NULL,
    created REAL NOT NULL);
CREATE TABLE IF NOT EXISTS grants (
    agent TEXT NOT NULL, principal TEXT NOT NULL, "right" TEXT NOT NULL,
    PRIMARY KEY (agent, principal, "right"));
CREATE TABLE IF NOT EXISTS log (
    id INTEGER PRIMARY KEY AUTOINCREMENT, ts REAL NOT NULL, agent TEXT NOT NULL, actor TEXT NOT NULL,
    event TEXT NOT NULL, principal TEXT, "right" TEXT);
CREATE TABLE IF NOT EXISTS refusals (
    id INTEGER PRIMARY KEY AUTOINCREMENT, ts REAL NOT NULL, agent TEXT NOT NULL, actor TEXT NOT NULL,
    action TEXT NOT NULL CHECK(action IN ('register','grant','revoke','view','run','write')),
    code TEXT NOT NULL CHECK(code IN ('not-owner','missing-grant','invalid-right','not-registered')),
    principal TEXT, "right" TEXT CHECK("right" IS NULL OR "right" IN ('view','run','write')));
CREATE TRIGGER IF NOT EXISTS refusals_no_update BEFORE UPDATE ON refusals
    BEGIN SELECT RAISE(ABORT, 'refusals are append-only'); END;
CREATE TRIGGER IF NOT EXISTS refusals_no_delete BEFORE DELETE ON refusals
    BEGIN SELECT RAISE(ABORT, 'refusals are append-only'); END;
CREATE TABLE IF NOT EXISTS queue (
    id INTEGER PRIMARY KEY AUTOINCREMENT, ts REAL NOT NULL, agent TEXT NOT NULL, actor TEXT NOT NULL,
    prompt TEXT NOT NULL, state TEXT NOT NULL DEFAULT 'queued');
"""
_SCHEMA_OBJECTS = frozenset((kind.lower(), name) for kind, name in
                            re.findall(r"CREATE (TABLE|TRIGGER) IF NOT EXISTS (\w+)", SCHEMA))


def home() -> Path:
    env = os.environ.get("APU_HOME")
    return Path(env) if env else Path.home() / ".local" / "share" / "apu"


class Registry:
    def __init__(self, path: Path | None = None):
        path = path or home() / "registry.db"
        path.parent.mkdir(parents=True, exist_ok=True)
        self.path = path
        try:
            with self._conn() as c:
                present = {(row[0], row[1]) for row in c.execute("SELECT type, name FROM sqlite_master")}
                if not _SCHEMA_OBJECTS <= present:
                    # All-or-nothing (CSO r2 N-b): a failure part-way rolls back, so no refusals table
                    # ever exists without its append-only triggers. A complete store takes no write lock.
                    c.executescript("BEGIN IMMEDIATE;\n" + SCHEMA + "\nCOMMIT;")
        except RegistryStorageError:
            # A store that cannot take the migration write (read-only, full, locked) still opens for reading
            # (CSO N1); a refusal it cannot record then refuses with the not-recorded suffix.
            with self._conn() as c:
                c.execute("SELECT 1 FROM agents LIMIT 1").fetchall()

    @contextmanager
    def _conn(self):
        connection = None
        try:
            connection = sqlite3.connect(self.path, timeout=10, isolation_level=None)
            with connection:
                yield connection
        except sqlite3.Error:
            # Never include SQLite's text (which can contain stored values).
            raise RegistryStorageError('registry.db: cannot access registry storage') from None
        finally:
            if connection is not None:
                connection.close()

    @staticmethod
    def _log(c: sqlite3.Connection, agent: str, actor: str, event: str,
             principal: str | None = None, right: str | None = None) -> None:
        c.execute('INSERT INTO log (ts, agent, actor, event, principal, "right") VALUES (?,?,?,?,?,?)',
                  (time.time(), agent, actor, event, principal, right))

    def _record_refusal(self, agent: str, actor: str, action: str, code: str,
                        principal: str | None = None, right: str | None = None) -> None:
        with self._conn() as c:
            c.execute('INSERT INTO refusals (ts, agent, actor, action, code, principal, "right") VALUES (?,?,?,?,?,?,?)',
                      (time.time(), _capped(agent), _capped(actor), action, code, _capped(principal),
                       right if right in RIGHTS else None))

    def _refuse(self, exc: RegistryError, agent: str, actor: str, action: str, code: str,
                principal: str | None = None, right: str | None = None) -> RegistryError:
        """Record the refusal, then return ``exc`` to raise. An unrecordable refusal still refuses, as a
        storage error that keeps the refusal text and says it was not recorded (fail closed, never silent)."""
        try:
            self._record_refusal(agent, actor, action, code, principal, right)
        except RegistryStorageError:
            return RefusalNotRecorded(exc)
        return exc

    def _owned(self, name: str, actor: str, action: str, principal: str, right: str) -> Agent:
        """The agent, if ``actor`` owns it and ``right`` is valid; else the recorded refusal."""
        try:
            a = self.agent(name)
        except NotFound as exc:
            raise self._refuse(exc, name, actor, action, "not-registered", principal, right) from None
        if actor != a.owner:
            raise self._refuse(RoleRefused(action, name, "owner", actor), name, actor, action, "not-owner", principal, right)
        if right not in RIGHTS:
            raise self._refuse(InvalidRight(f"right must be one of {RIGHTS}: {right!r}"), name, actor, action,
                               "invalid-right", principal, right)
        return a

    # agents

    def agent(self, name: str) -> Agent:
        with self._conn() as c:
            row = c.execute("SELECT name, owner, spec_yaml, base FROM agents WHERE name = ?", (name,)).fetchone()
        if row is None:
            raise NotFound(f"agent {name}: not registered")
        return Agent(*row)

    def find(self, name: str) -> Agent | None:
        try:
            return self.agent(name)
        except NotFound:
            return None

    def register(self, actor: str, name: str, spec_yaml: str, base: str) -> tuple[Agent, bool]:
        """Register (or, for its owner, update) an agent. Returns (agent, created)."""
        with self._conn() as c:
            c.execute("BEGIN IMMEDIATE")
            row = c.execute("SELECT owner FROM agents WHERE name = ?", (name,)).fetchone()
            refused = row is not None and row[0] != actor
            if refused:
                c.execute("ROLLBACK")
            elif row is None:
                c.execute("INSERT INTO agents (name, owner, spec_yaml, base, created) VALUES (?,?,?,?,?)",
                          (name, actor, spec_yaml, base, time.time()))
                self._log(c, name, actor, "registered", principal=actor)
            else:
                c.execute("UPDATE agents SET spec_yaml = ?, base = ? WHERE name = ?", (spec_yaml, base, name))
                self._log(c, name, actor, "updated")
            if not refused:
                c.execute("COMMIT")
        if refused:  # recorded after the write lock is released, in its own transaction
            raise self._refuse(RoleRefused("register", name, "owner", actor), name, actor, "register", "not-owner")
        return Agent(name, actor, spec_yaml, base), row is None

    # rights and grants

    def rights(self, name: str, principal: str) -> set[str]:
        a = self.agent(name)
        if principal == a.owner:
            return set(RIGHTS)
        with self._conn() as c:
            rows = c.execute('SELECT "right" FROM grants WHERE agent = ? AND principal = ?', (name, principal)).fetchall()
        return {r for (r,) in rows}

    def require(self, name: str, principal: str, right: str) -> Agent:
        try:
            a = self.agent(name)
        except NotFound as exc:
            raise self._refuse(exc, name, principal, right, "not-registered", principal, right) from None
        if right not in self.rights(name, principal):
            raise self._refuse(MissingGrant(right, name, principal), name, principal, right, "missing-grant", principal, right)
        return a

    def grant(self, actor: str, name: str, principal: str, right: str) -> None:
        self._owned(name, actor, "grant", principal, right)
        with self._conn() as c:
            c.execute("BEGIN IMMEDIATE")
            c.execute('INSERT OR IGNORE INTO grants (agent, principal, "right") VALUES (?,?,?)', (name, principal, right))
            self._log(c, name, actor, "grant", principal, right)
            c.execute("COMMIT")

    def revoke(self, actor: str, name: str, principal: str, right: str) -> None:
        self._owned(name, actor, "revoke", principal, right)
        with self._conn() as c:
            c.execute("BEGIN IMMEDIATE")
            c.execute('DELETE FROM grants WHERE agent = ? AND principal = ? AND "right" = ?', (name, principal, right))
            self._log(c, name, actor, "revoke", principal, right)
            c.execute("COMMIT")

    def grants(self, name: str) -> list[tuple[str, str]]:
        with self._conn() as c:
            return c.execute('SELECT principal, "right" FROM grants WHERE agent = ? ORDER BY principal, "right"',
                             (name,)).fetchall()

    def log(self, name: str) -> list[Event]:
        with self._conn() as c:
            rows = c.execute('SELECT id, ts, agent, actor, event, principal, "right" FROM log WHERE agent = ? ORDER BY id',
                             (name,)).fetchall()
        return [Event(*r) for r in rows]

    def visible(self, principal: str) -> list[tuple[Agent, set[str]]]:
        """Agents the principal owns or holds `view` on, with the principal's rights on each."""
        with self._conn() as c:
            rows = c.execute(
                """SELECT name, owner, spec_yaml, base FROM agents WHERE owner = ? OR name IN
                   (SELECT agent FROM grants WHERE principal = ? AND "right" = 'view') ORDER BY name""",
                (principal, principal)).fetchall()
        return [(a, self.rights(a.name, principal)) for a in (Agent(*r) for r in rows)]

    def count(self) -> int:
        """How many agents are registered (all owners)."""
        with self._conn() as c:
            return c.execute("SELECT COUNT(*) FROM agents").fetchone()[0]

    # queue

    def enqueue(self, actor: str, name: str, prompt: str) -> QueueItem:
        self.require(name, actor, "write")
        ts = time.time()
        with self._conn() as c:
            cur = c.execute("INSERT INTO queue (ts, agent, actor, prompt) VALUES (?,?,?,?)", (ts, name, actor, prompt))
            return QueueItem(cur.lastrowid, ts, name, actor, prompt, "queued")

    def queued(self, name: str) -> list[QueueItem]:
        with self._conn() as c:
            rows = c.execute("SELECT id, ts, agent, actor, prompt, state FROM queue WHERE agent = ? ORDER BY id",
                             (name,)).fetchall()
        return [QueueItem(*r) for r in rows]
