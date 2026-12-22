# SPDX-License-Identifier: Apache-2.0
# Copyright 2026 Lei Zhou
"""``socketcan-log``: CAN frames in candump's log format, their kernel stamps mapped to the
reference clock by anchors taken while the frames came in.

The file, as a collector writes it::

    # collector=<name> clock_source=CLOCK_REALTIME anchor_clock=CLOCK_MONOTONIC_RAW
    # anchor raw=<ns> real=<ns> raw2=<ns> adj=<n> freq=<n> offset=<n> tick=<n> constant=<n> ...
    (<sec>.<usec>) <interface> <id>#<data> drops=<n>
    # stop drops=<n>

An anchor line ends with ``status=<n>``.

The kernel stamps a frame on CLOCK_REALTIME, which time discipline steers. An anchor reads that
clock between two reads of the raw one, with the state of the discipline (``adjtimex``, nothing
set). Between two anchors a stamp is mapped in proportion. Two errors travel with it:
``err_est_ns``, an estimate from how much the rate differs from the segments beside it (good when
the kernel changes the rate at most once a second and nobody sets the time in between), and
``err_bound_ns``, a bound from the discipline state at both anchors (it assumes that no change of
that state between two anchors is invisible at both). Both include the 1 us resolution of the
format's stamps.

A segment across which realtime was stepped, or whose discipline changed, gives its frames the
timing class ``order``: they came in this sequence, their times carry no claim. So do frames before
the first anchor or after the last: a mapping is not used outside its span.

``args.decode`` says what a frame means, by identifier: ``signals`` (each field is a signal, one
event each) or ``fields`` (one event that carries them all), with a ``boundary`` or, without one,
the probe's own id. A field is ``{shift, bits}`` of the data read as a little-endian integer;
``names`` turns its value into a name. A frame with another identifier is counted for the reader,
never lost."""

from __future__ import annotations

import math
import re
from collections import Counter
from collections.abc import Iterator, Mapping, Sequence
from dataclasses import dataclass
from itertools import pairwise
from pathlib import Path
from typing import Any

from hopbound.instrument.events import (
    MAPPED,
    ORDER,
    Event,
    Loss,
    clock_problem,
    field_value,
    lines_of,
    table_problem,
    timing_of,
)

NS_PER_S = 1_000_000_000
STAMP_RESOLUTION_NS = 1000
NOMINAL_TICK_US = 10_000  # 1 000 000 / USER_HZ
FREQ_SCALE = 65536 * 1_000_000  # timex.freq: ppm with a 16-bit fraction
MAX_TICKADJ = 500e-6  # Linux v6.8 kernel/time/ntp.c:43 `#define MAX_TICKADJ 500LL /* usecs */`
SHIFT_PLL = 2  # the same file, lines 130 and 212: the offset is worked off by this shift
MAX_SHIFT = 62
STA_PLL, STA_NANO = 0x0001, 0x2000
OFFSET_LIMIT_NS = 1_000_000

_FRAME = re.compile(
    r"\(([0-9]+)\.([0-9]{6})\) (\S+) ([0-9A-Fa-f]{3}|[0-9A-Fa-f]{8})#"
    r"((?:[0-9A-Fa-f]{2}){0,8}|R[0-9A-Fa-f]?)(?: drops=([0-9]+))?"
)
_STOP = re.compile(r"# stop drops=([0-9]+)")
_ANCHOR = re.compile(
    r"# anchor raw=([0-9]+) real=([0-9]+) raw2=([0-9]+) adj=(-?[0-9]+) freq=(-?[0-9]+) "
    r"offset=(-?[0-9]+) tick=(-?[0-9]+) constant=(-?[0-9]+) status=([0-9]+)"
)


@dataclass(frozen=True)
class Anchor:
    """Realtime read between two reads of the raw clock, and the discipline state."""

    raw1: int
    real: int
    raw2: int
    adj: int
    freq: int
    offset: int
    tick: int
    constant: int
    status: int

    @property
    def raw(self) -> int:
        """The raw time taken for the realtime read: the middle of its bracket."""
        return (self.raw1 + self.raw2) // 2

    @property
    def bracket(self) -> int:
        """How far apart the two raw reads are."""
        return self.raw2 - self.raw1

    @property
    def offset_ns(self) -> int:
        """The offset still to be worked off."""
        return abs(self.offset) * (1 if self.status & STA_NANO else 1000)


@dataclass(frozen=True)
class Segment:
    """Between two anchors: how a realtime stamp maps, how well, or why it does not."""

    first: Anchor
    last: Anchor
    void: str | None  # why its frames are only ordered
    est: int
    bound: int

    def map(self, real: int) -> int:
        """A realtime stamp on the raw clock."""
        ahead = (real - self.first.real) * (self.last.raw - self.first.raw)
        return self.first.raw + ahead // (self.last.real - self.first.real)


def _bound(a: Anchor, b: Anchor) -> int:
    """Half the wider bracket, and what the rate may do between the anchors."""
    shift = min(max(min(a.constant, b.constant), 0) + SHIFT_PLL, MAX_SHIFT)
    slew = (max(a.offset_ns, b.offset_ns) >> shift) / NS_PER_S
    rate = abs(b.freq - a.freq) / FREQ_SCALE + slew + MAX_TICKADJ
    return _half(a, b) + math.ceil(rate * (b.raw - a.raw) / 2)


def _half(a: Anchor, b: Anchor) -> int:
    return (max(a.bracket, b.bracket) + 1) // 2 + STAMP_RESOLUTION_NS


def _excess(a: Anchor, b: Anchor) -> int:
    """How much further realtime went than the raw clock did."""
    return (b.real - b.raw) - (a.real - a.raw)


def _disciplined(a: Anchor, b: Anchor) -> str | None:
    """Why the discipline state does not allow a mapping between two anchors."""
    if min(a.adj, b.adj) < 0:
        return "adjtimex failed"
    if (a.tick, a.constant, a.status) != (b.tick, b.constant, b.status):
        return "discipline-changed"
    if a.status & STA_PLL and max(a.offset_ns, b.offset_ns) > OFFSET_LIMIT_NS:
        return "discipline-changed"
    return None


def segments_of(anchors: Sequence[Anchor], nominal_tick: int = NOMINAL_TICK_US) -> list[Segment]:
    """A segment per pair of neighbouring anchors."""
    pairs = list(pairwise(anchors))
    drift = [_excess(a, b) / (b.raw - a.raw) for a, b in pairs]  # the rate, minus one
    bounds = [_bound(a, b) for a, b in pairs]

    def stepped(i: int, expected: float) -> bool:
        a, b = pairs[i]
        off = abs(_excess(a, b) - expected * (b.raw - a.raw))
        return b.real <= a.real or off > a.bracket + b.bracket + 2 * bounds[i]

    steps: list[bool] = []
    for i, (a, _) in enumerate(pairs):
        left = next((j for j in range(i - 1, -1, -1) if not steps[j]), None)
        if left is not None:
            expected = drift[left]
        elif i + 1 < len(pairs):
            expected = drift[i + 1]
        else:  # nothing beside it to compare with: the rate the kernel was told to run at
            expected = a.freq / FREQ_SCALE + (a.tick - nominal_tick) / nominal_tick
        steps.append(stepped(i, expected))
    steady = next((i for i, s in enumerate(steps) if not s), None)
    if steps and steps[0] and steady is not None:
        steps[0] = stepped(0, drift[steady])  # judged against a neighbour that was itself stepped
    out = []
    for i, (a, b) in enumerate(pairs):
        usable = [j for j in (i - 1, i + 1) if 0 <= j < len(pairs) and not steps[j]]
        beside = [abs(drift[i] - drift[j]) for j in usable]
        est = _half(a, b) + math.ceil(max(beside) * (b.raw - a.raw)) if beside else bounds[i]
        void = "step" if steps[i] else _disciplined(a, b)
        out.append(Segment(a, b, void, est, bounds[i]))
    return out


@dataclass(frozen=True)
class _Frame:
    number: int
    slot: int  # how many anchors came before it in the file
    real: int
    can_id: int
    data: bytes | None  # None: a remote frame
    drops: int | None


@dataclass(frozen=True)
class _Placed:
    t: int
    segment: Segment | None
    why: str | None


def _anchor(text: str) -> Anchor | None:
    match = _ANCHOR.fullmatch(text)
    return Anchor(*(int(g) for g in match.groups())) if match else None


def _frame(number: int, slot: int, text: str) -> _Frame | None:
    match = _FRAME.fullmatch(text)
    if match is None:
        return None
    sec, usec, _, can_id, data, drops = match.groups()
    return _Frame(
        number,
        slot,
        int(sec) * NS_PER_S + int(usec) * 1000,
        int(can_id, 16),
        None if data.startswith("R") else bytes.fromhex(data),
        None if drops is None else int(drops),
    )


def decode_problem(decode: object, served: Mapping[str, str]) -> str | None:
    """Why ``args.decode`` cannot be used, or None."""
    if not isinstance(decode, dict) or not decode:
        return "args.decode is not a table of identifiers"
    for can_id, entry in decode.items():
        where = f"args.decode {can_id}"
        if re.fullmatch(r"0x[0-9a-f]+", str(can_id)) is None:
            return f"{where}: not an identifier in lower-case hexadecimal"
        kinds = {"signals", "fields"} & set(entry) if isinstance(entry, dict) else set()
        if len(kinds) != 1:
            return f"{where}: needs signals or fields"
        if "boundary" in entry and entry["boundary"] not in served:
            return f"{where}: boundary {entry['boundary']} is not this probe's"
        problem = table_problem(entry[kinds.pop()], where)
        if problem is not None:
            return problem
    return None


class SocketcanLogAdapter:
    """Reads the file described above; ``lost`` counts lines that are none of its forms, frames the
    socket dropped, and a missing stop line."""

    def __init__(self, clock: str) -> None:
        self.clock = clock
        self.lost = 0
        self.losses: list[Loss] = []
        self.refused: str | None = None
        self.report: list[str] = []

    def _lose(self, reason: str, count: int, first: int, last: int) -> None:
        self.lost += count
        self.losses.append(Loss(reason, count, first, last))

    def read(
        self, raw_path: Path, chain: Mapping[str, Any], probe: Mapping[str, Any]
    ) -> Iterator[Event]:
        """Yield an event per decoded signal of each frame, in file order."""
        lines = [(n, text.rstrip("\r\n")) for n, text in lines_of(raw_path)]
        args = probe.get("args", {})
        served = {b["id"]: b["probe"] for b in chain["boundaries"] if b["probe"] == probe["id"]}
        self.refused = clock_problem(lines[0][1] if lines else "", args) or decode_problem(
            args.get("decode"), served
        )
        anchors: list[Anchor] = []
        frames: list[_Frame] = []
        stop: int | None = None
        malformed = 0
        for number, text in lines[1:]:
            stopped = _STOP.fullmatch(text)
            anchor = _anchor(text)
            frame = _frame(number, len(anchors), text)
            if stopped:
                stop = int(stopped.group(1))
            elif anchor is not None and (not anchors or anchor.raw1 >= anchors[-1].raw2):
                anchors.append(anchor)
            elif frame is not None:
                frames.append(frame)
            else:
                malformed += 1
        if self.refused is None and not anchors:
            self.refused = "no anchor: no stamp can be mapped"
        if self.refused is not None:
            self.lost = len(lines)
            return
        self.lost = malformed
        segments = segments_of(anchors)
        self._summarise(segments, malformed)
        yield from self._events(raw_path.name, probe, frames, (anchors, segments))
        self._stop(stop, anchors)

    def _events(
        self,
        name: str,
        probe: Mapping[str, Any],
        frames: Sequence[_Frame],
        mapping: tuple[Sequence[Anchor], Sequence[Segment]],
    ) -> Iterator[Event]:
        decode = probe["args"]["decode"]
        timing = timing_of(probe, MAPPED)
        unknown: Counter[str] = Counter()
        unmapped: Counter[str] = Counter()
        item = 0
        self._drops, self._last = 0, mapping[0][0].raw
        for frame in frames:
            placed = _place(frame, *mapping)
            self._dropped(frame, placed.t)
            attrs: dict[str, Any] = {"can_id": f"0x{frame.can_id:x}", "timing": timing}
            if placed.segment is None:
                attrs["timing"] = ORDER
                unmapped[str(placed.why)] += 1
            else:
                attrs["err_est_ns"] = placed.segment.est
                attrs["err_bound_ns"] = placed.segment.bound
            entry = decode.get(attrs["can_id"])
            if entry is None or frame.data is None:
                unknown[attrs["can_id"]] += 1
                continue
            attrs["data"] = frame.data.hex()
            if "kind" in entry:
                attrs["kind"] = entry["kind"]
            boundary = str(entry.get("boundary", probe["id"]))
            for said in _contents(entry, frame.data):
                src = f"{name}:{frame.number}"
                yield Event(boundary, item, placed.t, self.clock, src, {**attrs, **said})
                item += 1
        self.report += [f"unknown-id {i}: {n} frame(s)" for i, n in sorted(unknown.items())]
        self.report += [f"{n} frame(s) only ordered: {w}" for w, n in sorted(unmapped.items())]

    def _dropped(self, frame: _Frame, t: int) -> None:
        """The socket's drop counter as this frame came in."""
        if frame.drops is not None and frame.drops > self._drops:
            self._lose("socket drops", frame.drops - self._drops, min(self._last, t), t)
            self._drops = frame.drops
        self._last = t

    def _stop(self, stop: int | None, anchors: Sequence[Anchor]) -> None:
        end = max(anchors[-1].raw2, self._last)
        if stop is None:
            self.report.append("no stop line: what was dropped after the last frame is not known")
            self._lose("no stop line", 1, self._last, end)
        elif stop > self._drops:
            self._lose("socket drops", stop - self._drops, self._last, end)

    def _summarise(self, segments: Sequence[Segment], malformed: int) -> None:
        voided = Counter(s.void for s in segments if s.void is not None)
        why = "".join(f", {n} {reason}" for reason, n in sorted(voided.items()))
        self.report.append(f"mapped over {len(segments)} segment(s){why}")
        good = [s for s in segments if s.void is None]
        if good:
            self.report.append(
                f"largest err_est_ns {max(s.est for s in good)} (if the rate changes at most once "
                f"a second and nobody sets the time), err_bound_ns {max(s.bound for s in good)} "
                "(if no change of the discipline is invisible at both anchors)"
            )
        self.report += [
            f"realtime stepped by about {_excess(s.first, s.last)} ns after raw={s.first.raw}"
            for s in segments
            if s.void == "step"
        ]
        if malformed:
            self.report.append(f"{malformed} malformed line(s)")


def _place(frame: _Frame, anchors: Sequence[Anchor], segments: Sequence[Segment]) -> _Placed:
    """Where a stamp lies on the raw clock; one that cannot be mapped gets the time of the anchor
    written before it, which carries no claim."""
    found = _segment(frame, anchors, segments)
    if isinstance(found, Segment):
        return _Placed(found.map(frame.real), found, None)
    return _Placed(anchors[max(frame.slot - 1, 0)].raw, None, found)


def _segment(
    frame: _Frame, anchors: Sequence[Anchor], segments: Sequence[Segment]
) -> Segment | str:
    """The segment a stamp lies in, or why it is not mapped. A frame is read before the anchor that
    follows it in the file, so its stamp lies in the segment it was written in or, when it was read
    late, in one before: never across a step, where one stamp can mean two times."""
    at = max(frame.slot - 1, 0)
    if at >= len(segments):
        if not segments or frame.real > anchors[-1].real:
            return "after the last anchor"
        at -= 1
    while segments[at].void != "step" and frame.real < segments[at].first.real:
        if at == 0:
            return "before the first anchor"
        at -= 1
    segment = segments[at]
    if segment.void is None and frame.real > segment.last.real:
        return "stamp ahead of its anchors"
    return segment if segment.void is None else segment.void


def _contents(entry: Mapping[str, Any], data: bytes) -> list[dict[str, Any]]:
    """What a frame says: one entry per event. A field beyond the data has no value."""
    if "signals" in entry:
        values = {n: field_value(data, f) for n, f in entry["signals"].items()}
        return [{"signal": n, "value": v} for n, v in values.items() if v is not None]
    return [{n: field_value(data, f) for n, f in entry["fields"].items()}]
