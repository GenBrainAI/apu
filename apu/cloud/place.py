"""G016: the Place interface — where `apu send` puts an agent.

APU's own narrow interface (resolve/plan/provision/run/destroy). Its rules: plan -> approval-receipt -> provision (provision without a receipt is
refused), destroy is tombstone-then-leftover-check, and the named errors below. v1 Places are FakeCloud
(offline, for tests and the conformance suite) and, later, a real one.
"""
from __future__ import annotations

import hashlib
import json
from dataclasses import dataclass, field
from typing import Any, Protocol, runtime_checkable


def plan_hash(descriptor: dict[str, Any], bundle: dict[str, bytes] | None = None) -> str:
    """The receipt hash binding the descriptor AND the bundled file CONTENTS. Shared by every Place so a
    receipt means the same thing everywhere. U5 + U7 NITs: the FULL sha256 hex (not truncated to
    48 bits); each dest is LENGTH-PREFIXED so {'a','bc'} and {'ab','c'} cannot collide; contents go in by
    digest, never embedded; an empty/None bundle leaves the hash == descriptor-only (backward compatible)."""
    h = hashlib.sha256(json.dumps(descriptor, sort_keys=True).encode())
    for dest in sorted(bundle or {}):
        d = dest.encode("utf-8")
        h.update(len(d).to_bytes(4, "big"))
        h.update(d)
        h.update(hashlib.sha256(bundle[dest]).digest())
    return h.hexdigest()


class PlaceError(Exception):
    """Base for the named Place errors (the vocabulary shared with BAgent's contract design)."""


class AuthMissing(PlaceError):
    """No held credential for the org — raised by resolve(), before any provision."""

    def __init__(self, org: str):
        super().__init__(f"auth-missing: no held credential for org {org!r}")
        self.org = org


class NotApproved(PlaceError):
    """provision() without an approval receipt; nothing is created."""


class PlanChanged(PlaceError):
    """the approval receipt is for a different plan than the one being provisioned."""


class OverCeiling(PlaceError):
    """the plan exceeds the approved cost ceiling."""


class Quota(PlaceError):
    """the place is out of quota."""


class NotFound(PlaceError):
    """the seat does not exist."""


class Conflict(PlaceError):
    """a conflicting seat or state."""


@dataclass(frozen=True)
class Identity:
    org: str


@dataclass
class Plan:
    name: str
    plan_hash: str


@dataclass
class Approval:
    """An approval receipt bound to a plan: provision takes it only if its plan_hash matches the plan of the
    descriptor AND bundle being provisioned (so a receipt for a different descriptor, or for a bundled file
    edited after the approval, is refused with PlanChanged — U5)."""
    plan_hash: str


@dataclass
class Seat:
    id: str
    descriptor: dict[str, Any]
    state: str = "stopped"            # stopped | running | destroyed
    compute_seconds: float = 0.0      # billable-compute detector: 0 right after provision, grows only in run()
    bundle: dict[str, bytes] = field(default_factory=dict)   # the checked bundle, stored BY provision (U5 NIT)
    identity: Any = None              # the org identity/credential-ref this seat's gateway calls run AS (U7 B2)


@runtime_checkable
class Place(Protocol):
    def resolve(self, org: str) -> Identity: ...
    def plan(self, descriptor: dict[str, Any], bundle: dict[str, bytes] | None = None) -> Plan: ...
    def provision(self, descriptor: dict[str, Any], approval: Any | None = None,
                  bundle: dict[str, bytes] | None = None, *, identity: Identity | None = None) -> Seat: ...
    def run(self, seat: Seat, prompt: str, timeout: float = 60.0): ...   # -> apu.run.RunResult
    def destroy(self, seat: Seat) -> None: ...
