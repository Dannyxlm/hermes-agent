"""Checkpoint store pruning rides the gateway housekeeping tick, not the constructor.

Its ``git gc`` repacks the whole store (tens of seconds on a GB store); run at construction it
delayed the control socket, adapters and the code_sha stamp, so the first restart of the day (the
``hermes update`` one) looked hung and failed fleet verification.
"""

from threading import Event

import gateway.run as gateway_run


class _TwoTickStopEvent(Event):
    def __init__(self, started):
        super().__init__()
        self.ticks = 0
        self.started = started

    def is_set(self):
        return self.ticks == 2

    def wait(self, timeout=None):
        assert self.started.wait(5)
        self.ticks += 1
        return True


def test_gateway_heartbeat_advances_while_one_checkpoint_prune_is_in_flight(monkeypatch):
    import agent.checkpoints.maintenance as cm

    started, release, done = Event(), Event(), Event()
    completed, calls, heartbeats = [], [], []

    def slow_prune():
        calls.append(True)
        started.set()
        completed.append(release.wait(5))
        done.set()
        return {"skipped": False}

    monkeypatch.setattr(cm, "auto_prune_from_config", slow_prune)
    monkeypatch.setattr(gateway_run, "_write_runtime_status_quiet", lambda: heartbeats.append(True))
    try:
        gateway_run._start_gateway_housekeeping(_TwoTickStopEvent(started), interval=0)
        assert heartbeats == [True, True]
        assert not done.is_set(), "the gateway waited for GC before advancing housekeeping"
        assert calls == [True]
    finally:
        release.set()
        assert done.wait(5)
    assert completed == [True]
