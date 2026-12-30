"""The APU-installed queue records a stale commit (apuq #91) and a stale release (apuq #92) as one refusal each.

Sibling of test_apuq_stale_heartbeat_refusal.py (apu #133 NIT-1): it shows that both apuq moves arrive through
APU's pin, not only the heartbeat. At the apuq pin 4d958db2 a stale commit or release answered 409 and wrote no row;
apuq 26f74fec records exactly one stale_claim row per stale move. Each case reads the refusals back at the reader's
path (GET /queues/{q}/refusals) and from the SQLite store the test leaves, and counts them exactly.
Known-negative: the same move with the right claim generation answers 200 and adds 0 rows.
Neither read path carries the commit's response body (CSO NIT-1 on apu #134): the HTTP page and every
column of the mode=ro store are searched for it, so a writer that starts recording bodies fails.
"""
import hashlib
import json
import secrets
import sqlite3

import pytest
from fastapi.testclient import TestClient

from apuq import APUQ, SQLiteStore
from apuq.http import create_app

BODY = "made-up response body 5c1e"


def _store_rows(db):
    with sqlite3.connect(f"file:{db}?mode=ro", uri=True) as conn:
        return [(r[0], r[1], r[2]) for r in conn.execute("SELECT op, code, reason FROM refusals ORDER BY seq")]


def _store_dump(db):
    """Every column of every refusal row, so a writer that starts recording the body is seen."""
    with sqlite3.connect(f"file:{db}?mode=ro", uri=True) as conn:
        return repr(conn.execute("SELECT * FROM refusals").fetchall())


@pytest.mark.parametrize("stale", [True, False], ids=["stale-generation", "right-generation"])
@pytest.mark.parametrize("move", ["commit", "release"])
def test_installed_queue_records_one_refusal_per_stale_move(tmp_path, move, stale):
    db = str(tmp_path / "queue.db")
    q = APUQ(SQLiteStore(db))
    q.create_queue("tasks", "owner", protocol="conversation")  # conversation-bound goals (apuq #116 D2)
    q.grant("owner", "tasks", "worker", "write")
    q.create_conversation("owner", "tasks", id="c", objective="o", instructions="i", context={"doc": "d"})
    q.add_goal("owner", "tasks", "a task", conversation="tasks:c", context_refs=["doc"],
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
        assert goal["conversation"] == "tasks:c", "the claimed goal has no conversation"
        generation = goal["claim_generation"] - 1 if stale else goal["claim_generation"]

        def refusals():
            read = client.get("/queues/tasks/refusals", headers=owner)
            assert read.status_code == 200, "refusals read failed"
            assert "refusals" in read.json(), "refusals field missing"
            refusals.raw = json.dumps(read.json())
            return [(r["op"], r["code"], r["reason"]) for r in read.json()["refusals"]]

        before, stored_before = refusals(), _store_rows(db)
        if move == "commit":
            moved = client.post(f"/goals/{goal['ref']}/commit", headers=worker,
                                json={"commit_id": "e1", "claim_generation": generation,
                                      "expected_revision": 0, "response": BODY})
        else:
            moved = client.post(f"/goals/{goal['ref']}/transition", headers=worker,
                                json={"action": "release", "claim_generation": generation})
        added, stored_added = refusals()[len(before):], _store_rows(db)[len(stored_before):]
        if stale:
            assert moved.status_code == 409, f"a stale {move} was not refused"
            assert added == [(move, 409, "stale_claim")], f"a stale {move} did not read back as one stale_claim refusal"
            assert stored_added == [(move, 409, "stale_claim")], f"a stale {move} left not exactly one store row"
            assert BODY not in refusals.raw, f"a stale {move} refusal carries the response body at the reader"
            assert BODY not in _store_dump(db), f"a stale {move} refusal carries the response body in the store"
        else:
            assert moved.status_code == 200, f"a right-generation {move} was refused"
            assert added == [], f"a right-generation {move} added a refusal row"
            assert stored_added == [], f"a right-generation {move} added a store row"
