from __future__ import annotations

import gc
import time

import pytest

from gramly_welcome.loop_probe import LoopProbe


def test_probe_stops_and_unregisters_after_failure() -> None:
    probe = LoopProbe()
    with pytest.raises(RuntimeError):
        with probe:
            assert probe.thread.is_alive() and probe.gc_pause in gc.callbacks
            raise RuntimeError("request contents must never be inspected")
    assert not probe.thread.is_alive() and probe.gc_pause not in gc.callbacks


def test_probe_records_only_bounded_slow_gc_timings(monkeypatch: pytest.MonkeyPatch) -> None:
    probe = LoopProbe()
    now = 1.0
    monkeypatch.setattr(time, "perf_counter", lambda: now)
    for generation in [0] * 22:
        probe.gc_pause("start", {"generation": generation})
        now += 0.02
        probe.gc_pause("stop", {"generation": generation})
    assert probe.pauses == [(0, 20.0)] * 20
    assert probe.starts == {}
