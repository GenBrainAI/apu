"""Deterministic scheduling models run the live regression tests, not copies.

No CPU load/sleep is added to model slowness. Signal tests require the namespace;
the real child driver gate stays closed until the test observes cleanup readiness.
"""
import os
import signal
import time
import pytest
import test_send
import test_fix_harness_group as group


@pytest.mark.parametrize('delay', [0.0, 10.0], ids=['normal-control', 'slow-step'])
def test_sparse_refusal_survives_a_slow_stat_step(monkeypatch, delay):
    case = test_send.Bundle('test_huge_sparse_file_is_refused_on_stat_not_read')
    case.setUp()
    clock, called = [0.0], []
    real_bundle = test_send.build_bundle

    def delayed(*args, **kwargs):
        called.append(True)
        try:
            return real_bundle(*args, **kwargs)
        finally:
            clock[0] += delay  # a correct stat-first refusal, descheduled for ten seconds

    try:
        with monkeypatch.context() as patch:
            patch.setattr(time, 'monotonic', lambda: clock[0])
            patch.setattr(test_send, 'build_bundle', delayed)
            case.test_huge_sparse_file_is_refused_on_stat_not_read()
        assert len(called) == 1, 'slow step was not exercised'
    finally:
        case.doCleanups()


@pytest.mark.skipif(os.name != 'posix', reason='POSIX signals')
@pytest.mark.parametrize('delayed', [False, True], ids=['normal-control', 'slow-step'])
def test_second_interrupt_waits_for_delayed_cleanup_entry(tmp_path, monkeypatch, delayed):
    if delayed:
        (tmp_path / 'hold-cleanup').write_text('hold')
    real_start = group.start_apu
    owned, signals = [], []

    def start(*args, **kwargs):
        kwargs['observe_grace'] = True
        proc = real_start(*args, **kwargs)
        owned.append(proc)
        real_send = proc.send_signal
        def deliver(signum):
            if signum == signal.SIGINT:
                signals.append(signum)
                if len(signals) == 2:
                    assert (tmp_path / 'grace-entered').is_file(), 'second interrupt preceded cleanup wait'
            return real_send(signum)
        proc.send_signal = deliver
        return proc

    monkeypatch.setattr(group, 'start_apu', start)
    group.test_n2_a_second_ctrl_c_during_the_grace_still_kills_the_child(tmp_path)
    assert len(signals) == 2, 'both interrupts must be delivered'
    if delayed:
        assert (tmp_path / 'cleanup-pending').is_file(), 'slow cleanup step was not entered'
        assert (tmp_path / 'allow-cleanup').is_file(), 'slow cleanup step was not released by observation'
    assert (tmp_path / 'grace-interrupted').is_file(), 'second interrupt did not reach the grace wait'
