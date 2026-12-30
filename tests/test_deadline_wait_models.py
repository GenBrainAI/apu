"""Run the live timeout tests with deterministic startup and scheduling delays."""
import subprocess
import sys
import time
from pathlib import Path

import pytest
import harness_deadline_fixture  # capture the real watchdog before modelling the product timer
import test_fix_harness_group as group
import test_fix_harness_group_record as record

pytestmark = pytest.mark.skipif(sys.platform == 'win32', reason='POSIX process groups and signals')

CASES = [group.test_n1_max_seconds_also_stops_what_the_harness_child_started,
         record.test_a_stopped_harness_leaves_no_group_record]


@pytest.mark.parametrize('case', CASES, ids=['descendants', 'group-record'])
@pytest.mark.parametrize('slow', [False, True], ids=['normal', 'held-startup'])
def test_timeout_waits_for_harness_entry(tmp_path, monkeypatch, case, slow):
    if slow:
        (tmp_path / 'hold-startup').write_text('hold')
        original_popen = subprocess.Popen
        def gated(args, *a, **kw):
            if kw.get('start_new_session'):
                args = [sys.executable, str(Path(__file__).with_name('deadline_start_gate.py')),
                        str(tmp_path), *args]
            return original_popen(args, *a, **kw)  # launch: the real Popen, passing through the argv apu itself launches
        class ExpiredTimer:
            # A startup delay has consumed the whole budget when the timer is armed.
            # No wall sleep or load: deliver its real product callback immediately.
            def __init__(self, interval, function, *a, **kw):
                self.function = function
            def start(self):
                self.function()
            def cancel(self):
                pass
        monkeypatch.setattr(subprocess, 'Popen', gated)
        monkeypatch.setattr(group.harness.threading, 'Timer', ExpiredTimer)
    case(tmp_path, monkeypatch)
    if slow:
        assert (tmp_path / 'startup-entered').exists(), 'startup delay was not exercised'
        assert (tmp_path / 'allow-startup').exists(), 'startup was not released by readiness observation'


def test_correct_cleanup_survives_a_slow_call(tmp_path, monkeypatch):
    original_run = group.harness.ClaudeCodeHarness.run
    original_clock = time.monotonic
    offset, called = [0.0], []
    def delayed(*a, **kw):
        try:
            return original_run(*a, **kw)
        finally:
            offset[0] += 10.0  # descheduled after correct cleanup; not a product defect
            called.append(True)
    monkeypatch.setattr(time, 'monotonic', lambda: original_clock() + offset[0])
    monkeypatch.setattr(group.harness.ClaudeCodeHarness, 'run', delayed)
    group.test_n1_max_seconds_also_stops_what_the_harness_child_started(tmp_path, monkeypatch)
    assert called == [True], 'slow call was not exercised'
