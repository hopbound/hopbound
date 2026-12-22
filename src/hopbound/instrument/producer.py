# SPDX-License-Identifier: Apache-2.0
# Copyright 2026 Lei Zhou
"""What a source says it produced, beside what a probe saw of it.

A probe may declare ``args.producer``: another probe (``probe``) whose lines matching ``pattern``
carry running counts in named groups, and which group counts the frames of which CAN identifier
(``counts``: identifier -> group). Between two such lines the producer's own delta is set beside
the frames this probe saw between the same two times. The lines are stamped when read, so one frame
per identifier may fall on the wrong side at each end. ``restart`` names a pattern after which the
counts begin again; a delta across it is not taken. ``stimulus`` names the boundary at which every
step a ``stimulate`` action sent should show once.

These are lines for a reader. A difference is recorded, never judged: with nothing lost on this side
it may be a loss in the target.
"""

from __future__ import annotations

from collections import Counter
from collections.abc import Mapping, Sequence
from itertools import pairwise
from typing import Any

from hopbound.instrument.adapters import Event
from hopbound.instrument.decode import Decoded

EDGE_FRAMES = 2  # one frame at each end of the interval


def _count(event: Event, group: str) -> int | None:
    text = event.attrs.get(group)
    return int(text) if isinstance(text, str) and text.isdecimal() else None


def _between(
    frames: Sequence[Event], lines: tuple[Event, Event], counts: Mapping[str, str]
) -> list[str]:
    first, last = lines
    seen = Counter(e.attrs.get("can_id") for e in frames if first.t < e.t <= last.t)
    said = []
    for can_id, group in sorted(counts.items()):
        a, b = _count(first, group), _count(last, group)
        if a is None or b is None or b < a:
            said.append(f"{can_id}: no count to compare")
            continue
        differ = abs((b - a) - seen[can_id]) > EDGE_FRAMES
        said.append(f"{can_id}: sent {b - a}, seen {seen[can_id]}{' (differs)' if differ else ''}")
    return said


def _frames(events: Sequence[Event]) -> list[Event]:
    """One event per frame: a frame that carries several signals gives several events."""
    return list({e.src: e for e in events}.values())


def producer_lines(probes: Mapping[str, Any], decoded: Decoded, steps_sent: int = 0) -> list[str]:
    """The comparison, one line per interval and one per stimulus boundary."""
    out = []
    for probe in probes["probes"]:
        producer = probe.get("args", {}).get("producer")
        if not isinstance(producer, dict):
            continue
        frames = _frames(decoded.by_probe.get(probe["id"], ()))
        if "stimulus" in producer and steps_sent:
            at = producer["stimulus"]
            seen = sum(e.boundary == at for e in frames)
            out.append(f"{probe['id']}: {at}: steps sent {steps_sent}, frames seen {seen}")
        named = (producer.get("pattern"), producer.get("restart"))
        lines = [
            e
            for e in decoded.by_probe.get(str(producer.get("probe")), ())
            if any(n in e.attrs.get("match", ()) for n in named if n is not None)
        ]
        for pair in pairwise(lines):
            if all(named[0] in e.attrs.get("match", ()) for e in pair):
                said = _between(frames, pair, producer.get("counts", {}))
                out.append(f"{probe['id']}: producer counts: {'; '.join(said)}")
    return out
