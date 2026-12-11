"""Unit tests for HeartbeatWatchdog (vendor-node-local copy).

Ported from tests/rpc/test_watchdog.py with the import path changed to
agibot_a2_node._watchdog. Two extra tests are added to cover beat()-returns-
deadline and re-arm-after-timeout behaviours.
"""

from __future__ import annotations

import pytest

from agibot_a2_node._watchdog import HeartbeatWatchdog


class FakeClock:
    def __init__(self) -> None:
        self.t = 0.0

    def __call__(self) -> float:
        return self.t


def test_beat_returns_deadline():
    clock = FakeClock()
    clock.t = 10.0
    wd = HeartbeatWatchdog(timeout_s=2.0, clock=clock)
    deadline = wd.beat()
    assert deadline == pytest.approx(12.0)


def test_tick_returns_false_when_no_motion_active():
    clock = FakeClock()
    wd = HeartbeatWatchdog(timeout_s=1.0, clock=clock)
    wd.beat()
    wd.set_motion_active(False)
    clock.t = 5.0
    assert wd.tick() is False


def test_watchdog_fires_when_heartbeat_lapses_with_active_motion():
    clock = FakeClock()
    fired = []
    wd = HeartbeatWatchdog(
        timeout_s=1.0,
        clock=clock,
        on_timeout=lambda: fired.append("fire"),
    )
    wd.beat()
    wd.set_motion_active(True)
    clock.t = 0.5
    assert wd.tick() is False
    clock.t = 1.5
    assert wd.tick() is True
    assert fired == ["fire"]


def test_watchdog_fires_once_per_lapse():
    """tick() is one-shot per lapse; a new beat() re-arms."""
    clock = FakeClock()
    n = []
    wd = HeartbeatWatchdog(1.0, clock, lambda: n.append(1))
    wd.beat()
    wd.set_motion_active(True)
    clock.t = 2.0
    wd.tick()
    wd.tick()
    wd.tick()
    assert n == [1]
    wd.beat()  # re-arm
    clock.t = 4.0
    wd.tick()
    assert n == [1, 1]


def test_beat_rearms_after_timeout():
    """After a timeout fires, beat() clears _already_fired so the next lapse fires again."""
    clock = FakeClock()
    fired = []
    wd = HeartbeatWatchdog(1.0, clock, lambda: fired.append(1))
    wd.beat()
    wd.set_motion_active(True)
    clock.t = 2.0
    wd.tick()               # fires once
    assert len(fired) == 1
    wd.beat()               # re-arm
    clock.t = 5.0
    result = wd.tick()
    assert result is True
    assert len(fired) == 2
