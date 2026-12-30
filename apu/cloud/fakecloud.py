"""FakeCloud: an in-memory Place for offline tests and the conformance suite (G016).

No model and no cloud: `run` builds the real workspace via apu.run (the same build apu run uses) and answers
with the `echo` harness, which lists the repo directories it sees, so it exercises send -> build -> run
without a provider call. The conformance suite proves two things from observable output: that provision
starts no compute (seat.state stays "stopped", seat.compute_seconds stays 0), and that run actually builds
the workspace (the echo answer names a repo's path).
"""
from __future__ import annotations

import uuid
from typing import Any

from apu.cloud.place import AuthMissing, Identity, NotApproved, NotFound, Plan, PlanChanged, Seat, plan_hash


class FakeCloud:
    def __init__(self, held_orgs=()):
        self.held = set(held_orgs)
        self.seats: dict[str, Seat] = {}

    def resolve(self, org: str) -> Identity:
        if org not in self.held:            # unheld org is refused here, before any provision
            raise AuthMissing(org)
        return Identity(org)

    def plan(self, descriptor: dict[str, Any], bundle: dict[str, bytes] | None = None) -> Plan:
        return Plan(descriptor["name"], plan_hash(descriptor, bundle))   # shared receipt hash (U5/U7 NITs)

    def provision(self, descriptor: dict[str, Any], approval: Any | None = None,
                  bundle: dict[str, bytes] | None = None, *, identity: Identity | None = None) -> Seat:
        if identity is not None and identity.org not in self.held:
            raise AuthMissing(identity.org)
        if approval is None:                 # plan -> approval-receipt -> provision
            raise NotApproved("not-approved: provision needs an approval receipt; nothing created")
        if getattr(approval, "plan_hash", None) != self.plan(descriptor, bundle).plan_hash:
            # a different descriptor OR a bundled file changed after the receipt (U5)
            raise PlanChanged("plan-changed: the approval receipt is for a different plan")
        seat = Seat(id="seat-" + uuid.uuid4().hex[:8], descriptor=descriptor, bundle=bundle or {}, identity=identity)
        self.seats[seat.id] = seat           # stopped, 0 compute-seconds; provision stores the checked bundle
        return seat

    def run(self, seat: Seat, prompt: str, timeout: float = 60.0):
        if seat.id not in self.seats:
            raise NotFound(f"not-found: seat {seat.id}")
        import apu.run as _run                # the same build apu run uses; echo harness => no model call
        seat.state = "running"
        try:
            # Build from the uploaded bundle (what the seat actually received), never the sender's disk:
            # base=None, and place_bundle writes the delivered files at their dest.
            result = _run.run(seat.descriptor, prompt, harness_name="echo", base=None,
                              files_bundle=getattr(seat, "bundle", None))
        finally:
            seat.state = "stopped"
        seat.compute_seconds += result.seconds   # compute is billed only here, in run()
        return result

    def destroy(self, seat: Seat) -> None:
        if seat.id not in self.seats:
            raise NotFound(f"not-found: seat {seat.id}")
        self.seats[seat.id].state = "destroyed"   # tombstone first
        del self.seats[seat.id]                    # then delete; the caller's leftover check finds it gone
