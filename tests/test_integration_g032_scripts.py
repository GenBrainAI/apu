"""The other deterministic g032 integration scripts run inside pytest, so FULL catches them (lesson from #88).

Each starts a real APUQ HTTP queue at APU's pin and real `apu work` cores with a deterministic fake Claude, and
prints a JSON summary on success. tests/test_integration_g032_crash.py covers g032_crash.py; g032_real_model.py
needs a live model and g032_installed_joint.py needs an installed APU, so FULL does not run them.
Each test skips loudly without a local APUQ checkout at the pin (set APUQ_SRC), and fails under CI.
"""
import subprocess
import pytest

from g032_script_runner import ROOT, needs_waitid, not_run, run_script


@needs_waitid
def test_the_ambiguous_commit_script_passes():
    pinned, summary = run_script("g032_ambiguous.py", timeout=240)
    assert summary["result"] == "pass" and summary["apuq_head"] == pinned
    modes = [scenario["mode"] for scenario in summary["scenarios"]]
    assert modes == ["receipt", "identical_retry", "faulty_retry", "killed_before_ack"]
    assert all(scenario["model_calls"] == 1 for scenario in summary["scenarios"])


@needs_waitid
def test_the_fanout_race_script_passes():
    done = subprocess.run(["git", "-C", str(ROOT), "rev-parse", "HEAD"], capture_output=True, text=True, timeout=30)
    if done.returncode != 0:
        not_run("not a git checkout of APU; g032_fanout_race.py clones APU at a commit, NOT run")
    head = done.stdout.strip()
    pinned, summary = run_script("g032_fanout_race.py", "--apu-head", head, timeout=240)
    assert summary["result"] == "pass" and summary["apuq_head"] == pinned and summary["apu_head"] == head
    assert summary["stale_revision_refused_without_mutation"] is True
    assert summary["durable_responses_per_task"] == 1 and summary["reexecutions"] == 1


@needs_waitid
def test_the_joint_queue_script_passes():
    pinned, summary = run_script("g032_joint.py", timeout=240)
    assert summary["result"] == "pass"
    assert [phase["phase"] for phase in summary["phases"]] == ["default3", "default3-held"]
    for phase in summary["phases"]:
        assert phase["result"] == "pass" and phase["apuq_head"] == pinned
        assert phase["unauthorized_worker_refused"] is True and phase["worker_self_pass_refused"] is True
        assert phase["missing_grant_worker_refused"] is True


@needs_waitid
@pytest.mark.parametrize("null_then_success", [False, True])
def test_the_rolling_conversation_script_passes(null_then_success):
    args = ["--null-then-success"] if null_then_success else []
    pinned, summary = run_script("g032_rolling.py", *args, timeout=240)
    assert summary["model_calls"] == {"A": 2 if null_then_success else 1, "B": 1, "C": 1}
    assert summary["model_requested_compactions"] == 2
    assert summary["result"] == "pass" and summary["apuq_head"] == pinned
    assert summary["tasks_done"] == 3 and summary["responses_stored"] == 3 and summary["followups"] == 2
    assert summary["outsider_read_and_claim_refused"] is True and summary["missing_context_ref_refused"] is True
