"""Tests for the pace of the periodic loop, on a simulated clock."""

from __future__ import annotations

from collections.abc import Callable, Iterator
from dataclasses import replace
from unittest.mock import patch

import pytest

from styly_netsync.config import load_default_config
from styly_netsync.server import NetSyncServer

ROOM = "test_room"


class SimulatedTime:
    """Stand-in for the time module: only sleep() and advance() pass time."""

    def __init__(self, monotonic_step: float) -> None:
        self.now = 1000.0
        self._monotonic_step = monotonic_step
        # How much longer than requested each sleep takes, in turn.
        self._overshoots = (0.0005, 0.0012, 0.0002, 0.0021, 0.0)
        self._sleeps = 0

    def perf_counter(self) -> float:
        return self.now

    def monotonic(self) -> float:
        return self.now // self._monotonic_step * self._monotonic_step

    def sleep(self, seconds: float) -> None:
        self.now += seconds + self._overshoots[self._sleeps % len(self._overshoots)]
        self._sleeps += 1

    def advance(self, seconds: float) -> None:
        self.now += seconds


# monotonic() of Python 3.13, and of Python 3.11 and 3.12 on Windows
@pytest.fixture(params=[1e-7, 1 / 64], ids=["fine_clock", "coarse_clock"])
def clock(request: pytest.FixtureRequest) -> Iterator[SimulatedTime]:
    simulated = SimulatedTime(monotonic_step=request.param)
    with patch("styly_netsync.server.time", simulated):
        yield simulated


def _run(
    clock: SimulatedTime,
    rate: float,
    seconds: float,
    active: bool = True,
    on_broadcast: Callable[[int], None] = lambda count: None,
) -> tuple[list[float], list[float]]:
    """Run the loop with one room and return the times of its broadcasts and NV flushes."""
    config = replace(load_default_config(), transform_broadcast_rate=rate)
    server = NetSyncServer(config=config)
    broadcasts: list[float] = []
    flushes: list[float] = []
    end = clock.now + seconds

    def broadcast_room(room_id: str, snapshot: object) -> None:
        broadcasts.append(clock.now)
        on_broadcast(len(broadcasts))

    def flush_id_mappings(current_time: float) -> None:
        # Called once per turn of the loop: a pose has arrived since the last one.
        server.room_dirty_flags[ROOM] = active
        server.running = clock.now < end

    try:
        server._initialize_room(ROOM)
        server.rooms[ROOM]["device"] = {"client_no": 1, "last_update": clock.now}
        with (
            patch.object(server, "_broadcast_room", broadcast_room),
            patch.object(
                server, "_flush_nv_drain", lambda room_id: flushes.append(clock.now)
            ),
            patch.object(
                server, "_flush_debounced_id_mapping_broadcasts", flush_id_mappings
            ),
            patch.object(server, "_cleanup_clients"),
        ):
            server.running = True
            server._periodic_loop()
    finally:
        server.context.term()
    return broadcasts, flushes


def _per_second(times: list[float]) -> float:
    return (len(times) - 1) / (times[-1] - times[0])


def _gaps(times: list[float]) -> list[float]:
    return [b - a for a, b in zip(times, times[1:], strict=False)]


@pytest.mark.parametrize("rate", [1, 10, 20, 30, 45, 60])
def test_active_room_is_broadcast_at_the_configured_rate(
    clock: SimulatedTime, rate: int
) -> None:
    broadcasts, _ = _run(clock, rate, seconds=20)

    assert _per_second(broadcasts) == pytest.approx(rate, rel=0.001)
    # Evenly spread: no broadcast is skipped and made up for later.
    assert max(_gaps(broadcasts)) < 1 / rate + 0.003
    assert min(_gaps(broadcasts)) > 1 / rate - 0.003


@pytest.mark.parametrize(
    ("rate", "flushes_per_second"),
    # Every broadcast that is at least nv_flush_interval (50 ms) after the last flush
    [(10, 10), (20, 20), (30, 15), (60, 20)],
)
def test_network_variables_are_flushed_at_a_steady_rate(
    clock: SimulatedTime, rate: int, flushes_per_second: int
) -> None:
    _, flushes = _run(clock, rate, seconds=20)

    assert _per_second(flushes) == pytest.approx(flushes_per_second, rel=0.001)
    assert max(_gaps(flushes)) < 1 / flushes_per_second + 0.003


@pytest.mark.parametrize("rate", [0.5, 10, 30])
def test_idle_room_is_broadcast_once_per_idle_interval(
    clock: SimulatedTime, rate: float
) -> None:
    broadcasts, _ = _run(clock, rate, seconds=21, active=False)

    assert _gaps(broadcasts) == pytest.approx([2.0] * 10, abs=0.003)


def test_missed_broadcasts_are_not_made_up_for(clock: SimulatedTime) -> None:
    """After a stall, the loop goes on at the normal pace instead of in a burst."""

    def stall(count: int) -> None:
        if count == 30:
            clock.advance(0.5)

    broadcasts, _ = _run(clock, rate=30, seconds=3, on_broadcast=stall)

    gaps = _gaps(broadcasts)
    assert min(gaps) > 1 / 30 - 0.003
    assert [gap for gap in gaps if gap > 0.1] == pytest.approx([0.5], abs=1 / 30)
