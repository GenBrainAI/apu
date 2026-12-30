"""Pin acceptance-instrument expectations to the current HTTP contracts."""
import sys
from pathlib import Path
import pytest

sys.path.insert(0, str(Path(__file__).parent / "integration"))
from g032_joint import check_claim_refusal
from g032_crash import check_stale_claim


def test_g032_current_queue_claim_refusal_contract():
    check_claim_refusal({"missing_grant": {"right": "run", "queue": "joint", "principal": "outsider"},
                         "detail": "missing grant: run on joint for outsider"})


def test_g032_current_stale_generation_contract():
    check_stale_claim({"error": "StaleClaim", "detail": "stale claim: crash/G001 is at claim generation 2; this call presented 1"})


def test_claim_refusal_control_rejects_wrong_right():
    with pytest.raises(AssertionError):
        check_claim_refusal({"missing_grant": {"right": "read", "queue": "joint", "principal": "outsider"},
                             "detail": "missing grant: read on joint for outsider"})


def test_stale_claim_control_rejects_untyped_conflict():
    with pytest.raises(AssertionError):
        check_stale_claim({"error": "Conflict", "detail": "execution lease is not live"})
