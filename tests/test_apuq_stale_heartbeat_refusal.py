"""The APU-installed queue records a stale worker heartbeat as a readable refusal (apuq #91/#92).

Under D-2026-10-21-store-errors every refusal must read back at GET /queues/{q}/refusals. At the apuq pin
4d958db2 a stale heartbeat answered 409 and wrote no row; apuq 26f74fec records it with reason stale_claim.
Known-negative: a heartbeat with the right claim generation answers 200 and adds no row.
"""
import hashlib
import secrets

import pytest
from fastapi.testclient import TestClient

from apuq import APUQ, SQLiteStore
from apuq.http import create_app


@pytest.mark.parametrize("stale", [True, False], ids=["stale-generation", "right-generation"])
def test_installed_queue_records_a_stale_heartbeat_refusal(tmp_path, stale):
    db = str(tmp_path / "queue.db")
    q = APUQ(SQLiteStore(db))
    q.create_queue("tasks", "owner")
    q.grant("owner", "tasks", "worker", "write")
    q.add_goal("owner", "tasks", "a task",
               acceptance=[{"check": "answer"}, {"check": "refusal", "known_negative": True}])
    tokens = {who: secrets.token_urlsafe(48) for who in ("owner", "worker")}
    keys = {hashlib.sha256(token.encode()).hexdigest(): who for who, token in tokens.items()}
    worker = {"Authorization": "Bearer " + tokens["worker"]}
    owner = {"Authorization": "Bearer " + tokens["owner"]}
    with TestClient(create_app(db, keys)) as client:
        claimed = client.post("/queues/tasks/claim", headers=worker)
        assert claimed.status_code == 200, "claim refused"
        goal = claimed.json()["goal"]
        assert goal is not None, "nothing was claimed"
        generation = goal["claim_generation"] - 1 if stale else goal["claim_generation"]

        def refusals():
            read = client.get("/queues/tasks/refusals", headers=owner)
            assert read.status_code == 200, "refusals read failed"
            assert "refusals" in read.json(), "refusals field missing"
            return read.json()["refusals"]

        before = refusals()
        beat = client.post(f"/goals/{goal['ref']}/transition", headers=worker,
                           json={"action": "heartbeat", "claim_generation": generation})
        added = refusals()[len(before):]
        if stale:
            assert beat.status_code == 409, "a stale heartbeat was not refused"
            assert [(r["op"], r["code"], r["reason"]) for r in added] == [("heartbeat", 409, "stale_claim")], \
                "a stale heartbeat did not read back as one stale_claim refusal"
        else:
            assert beat.status_code == 200, "a right-generation heartbeat was refused"
            assert added == [], "a right-generation heartbeat added a refusal row"
