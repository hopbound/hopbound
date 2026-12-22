# SPDX-License-Identifier: Apache-2.0
# Copyright 2026 Lei Zhou
"""What a producer says it sent beside what a probe saw: recorded, never judged."""

from __future__ import annotations

from typing import Any

import pytest

from hopbound.instrument.clocks import identity
from hopbound.instrument.decode import Decoded
from hopbound.instrument.events import Event
from hopbound.instrument.producer import producer_lines

PROBES: dict[str, Any] = {
    "probes": [
        {
            "id": "p-can",
            "args": {
                "producer": {
                    "probe": "p-log",
                    "pattern": "sent",
                    "restart": "boot",
                    "counts": {"0x100": "speed", "0x110": "lamps"},
                    "stimulus": "b0",
                }
            },
        },
        {"id": "p-log"},
    ]
}


def frame(t: int, can_id: str, boundary: str = "b1", signals: int = 1) -> list[Event]:
    attrs = {"can_id": can_id}
    return [Event(boundary, t * 10 + n, t, "c", f"can.log:{t}", attrs) for n in range(signals)]


def line(t: int, match: str, **attrs: str) -> Event:
    return Event("p-log", t, t, "c", f"log:{t}", {"match": [match], **attrs})


def said(frames: list[Event], lines: list[Event], steps: int = 0) -> list[str]:
    by_probe = {"p-can": tuple(frames), "p-log": tuple(lines)}
    return producer_lines(
        PROBES, Decoded("c", (), {}, {"c": identity("c")}, {}, by_probe=by_probe), steps
    )


@pytest.mark.parametrize(("sent", "differs"), [("20", ""), ("22", ""), ("23", " (differs)")])
def test_deltas_between_two_lines_with_one_frame_of_edge(sent: str, differs: str) -> None:
    frames = [e for t in range(11, 21) for e in frame(t, "0x100")]
    frames += [e for t in range(11, 16) for e in frame(t * 100, "0x100")]  # after the second line
    lines = [line(10, "sent", speed="10", lamps="3"), line(30, "sent", speed=sent, lamps="3")]
    (one,) = said(frames, lines)
    assert one == (
        f"p-can: producer counts: 0x100: sent {int(sent) - 10}, seen 10{differs}; "
        "0x110: sent 0, seen 0"
    )


def test_a_frame_with_several_signals_counts_once() -> None:
    lines = [line(0, "sent", speed="0", lamps="0"), line(9, "sent", speed="0", lamps="4")]
    (one,) = said([e for t in range(1, 5) for e in frame(t, "0x110", signals=2)], lines)
    assert "0x110: sent 4, seen 4" in one


def test_no_delta_across_a_restart_or_without_a_count() -> None:
    a, b = line(0, "sent", speed="5", lamps="x"), line(9, "sent", speed="7", lamps="1")
    assert said([], [a, line(5, "boot"), b]) == []
    (one,) = said([], [a, b])
    assert "0x110: no count to compare" in one


def test_steps_sent_beside_step_frames_seen() -> None:
    frames = [*frame(1, "0x300", "b0"), *frame(2, "0x300", "b0"), *frame(3, "0x100")]
    assert said(frames, [], steps=3) == ["p-can: b0: steps sent 3, frames seen 2"]
