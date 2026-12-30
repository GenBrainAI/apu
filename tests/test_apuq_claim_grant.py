"""The APU-installed queue must not reserve work its worker cannot execute."""
import hashlib
import secrets

import pytest
from fastapi.testclient import TestClient

from apuq import APUQ, SQLiteStore
from apuq.http import create_app


@pytest.mark.parametrize("can_write", [False, True])
def test_installed_queue_claim_requires_execution_grant(tmp_path, can_write):
    db = str(tmp_path / "queue.db")
    q = APUQ(SQLiteStore(db))
    q.create_queue("tasks", "owner", protocol="conversation")  # conversation-bound goals (apuq #116 D2)
    q.create_queue("conversations", "owner")
    q.grant("owner", "tasks", "worker", "run")
    q.grant("owner", "conversations", "worker", "write")
    if can_write:
        q.grant("owner", "tasks", "worker", "write")
    q.create_conversation("owner", "conversations", id="thread",
                          objective="objective", instructions="instructions")
    ref = q.add_goal("owner", "tasks", "private-task-marker",
                     acceptance=[{"check": "answer"},
                                 {"check": "refusal", "known_negative": True}],
                     conversation="conversations:thread").ref

    def snapshot():
        goal = q.get(ref)
        return (goal.state, goal.worker, goal.claim_generation, goal.version,
                [entry.event for entry in q.log(ref)])

    before = snapshot()
    token = secrets.token_urlsafe(48)
    headers = {"Authorization": "Bearer " + token}
    with TestClient(create_app(db, {hashlib.sha256(token.encode()).hexdigest(): "worker"})) as client:
        response = client.post("/queues/tasks/claim", headers=headers)
        assert response.status_code == 200
        goal = response.json()["goal"]
        if not can_write:
            assert goal is None, "claim reserved a task without its execution grant"
            assert "private-task-marker" not in response.text
            assert snapshot() == before
        else:
            assert goal["ref"] == ref and goal["state"] == "in_progress"
            generation = {"claim_generation": goal["claim_generation"]}
            result = client.get(f"/goals/{ref}/input", headers=headers, params=generation)
            assert result.status_code == 200
            assert result.json()["goal"] == "private-task-marker"
            released = client.post(f"/goals/{ref}/transition", headers=headers,
                                   json={"action": "release", **generation})
            assert released.status_code == 200
            assert q.get(ref).state == "todo"
