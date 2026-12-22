# SPDX-License-Identifier: Apache-2.0
# Copyright 2026 Lei Zhou
"""Adapters for what a target already writes or shows: ``vcockpit-state``, ``stamped-lines`` and
``display``.

``vcockpit-state``: a guest program's samples of up to three 64-bit words in shared memory, one line
when a word changed::

    t_mono_ns=<ns> t_real_ns=<ns> commanded=<word> vehicle=<word> faults=<word> late=<0|1>

A word is ``absent`` or ``0x`` and 16 hexadecimal digits. The program stamps a line before it reads
the words, so a value first seen on a line was written after the stamp of the line before (which
still showed the old one) and before the stamp of the line after: ``t_lo`` and ``t_hi``, timing
class ``sampled``, ``t`` = ``t_hi``. The first line has nothing before it and the last nothing
after: class ``order``. ``args.words`` splits each word into ``fields`` (``{shift, bits}``), with a
``boundary``, an optional ``seq`` (publishes the sampler did not see are ``attrs.missed``:
recorded, not lost) and ``keep`` (fields copied into ``attrs``). An event is made when a field
changes.

``stamped-lines``: a text log, each line stamped when it was read. The first line is the collector's
header, then ``{"t": <ns>, "line": "<text>"}``; ``"partial": true`` marks a line that never ended,
which is lost. ``args.patterns`` (name -> regular expression) names what a line matches in
``attrs.match``; its named groups become ``attrs``. The event is no later than ``t``.

``display``: regions of a display, grabbed on a fixed period. The header also gives ``period_ns``,
``regions_confirmed`` and ``regions`` (their names); then ``{"t0": <ns>, "t1": <ns>,
"frame_sha256": "...", "regions": {"<name>": "on" | "off" | "unknown"}}``. An event is made when a
region changes: it did between the start of the grab before and the end of this one. A grab missing
from the period is lost. Regions a person has not confirmed make the probe unusable, which is no
fault of the target's. ``args.lit_region`` names a region that is ``on`` whenever the display can be
read at all: in a grab where it is not, no other region says anything. It is copied into ``attrs``,
and a file that was not calibrated for it makes the probe unusable."""

from __future__ import annotations

import re
import time
from collections import Counter
from collections.abc import Iterator, Mapping, Sequence
from dataclasses import dataclass, replace
from pathlib import Path
from statistics import median_low
from typing import Any

from hopbound.instrument.events import (
    ORDER,
    SAMPLED,
    UPPER_BOUND,
    Event,
    Loss,
    clock_problem,
    is_int,
    lines_of,
    object_of,
    table_problem,
    timing_of,
    word_value,
)

ARM_BOUND_S = 2.0
ARM_POLL_S = 0.05
WORDS = ("commanded", "vehicle", "faults")
_WORD = r"(absent|0x[0-9a-f]{16})"
_SAMPLE = re.compile(
    rf"t_mono_ns=([0-9]+) t_real_ns=(-?[0-9]+) commanded={_WORD} vehicle={_WORD} "
    rf"faults={_WORD} late=([01])"
)
STATES = ("on", "off", "unknown")


class _Reader:
    """What the three have in common: counting."""

    def __init__(self, clock: str) -> None:
        self.clock = clock
        self.lost = 0
        self.losses: list[Loss] = []
        self.refused: str | None = None
        self.report: list[str] = []

    def _lose(self, reason: str, count: int, first: int, last: int) -> None:
        self.lost += count
        self.losses.append(Loss(reason, count, first, last))


@dataclass(frozen=True)
class Sample:
    """One line of ``vcockpit-state``."""

    number: int
    t: int
    words: Mapping[str, int | None]
    late: int


def sample_of(number: int, text: str) -> Sample | None:
    """The sample a line holds, or None."""
    match = _SAMPLE.fullmatch(text.rstrip("\r\n"))
    if match is None:
        return None
    t, _, *words, late = match.groups()
    values = [None if w == "absent" else int(w, 16) for w in words]
    return Sample(number, int(t), dict(zip(WORDS, values, strict=True)), int(late))


def words_problem(words: object, served: set[str]) -> str | None:
    """Why ``args.words`` cannot be used, or None."""
    if not isinstance(words, dict) or not words or not set(words) <= set(WORDS):
        return f"args.words is not a table of {', '.join(WORDS)}"
    for name, word in words.items():
        where = f"args.words {name}"
        if not isinstance(word, dict):
            return f"{where}: not a table"
        if "boundary" in word and word["boundary"] not in served:
            return f"{where}: boundary {word['boundary']} is not this probe's"
        extra = {**word.get("keep", {}), **({"seq": word["seq"]} if "seq" in word else {})}
        problem = table_problem(word.get("fields"), where) or (
            table_problem(extra, where) if extra else None
        )
        if problem is not None:
            return problem
    return None


class StateWordsAdapter(_Reader):
    """``vcockpit-state``; ``lost`` counts lines that do not parse or whose stamp runs back."""

    def read(
        self, raw_path: Path, chain: Mapping[str, Any], probe: Mapping[str, Any]
    ) -> Iterator[Event]:
        """Yield an event per field that changed, in file order."""
        words = probe.get("args", {}).get("words")
        self.refused = words_problem(words, _served(chain, probe))
        lines = list(lines_of(raw_path))
        if self.refused is not None:
            self.lost = len(lines)
            return
        samples: list[Sample] = []
        broken = 0
        for number, text in lines:
            sample = sample_of(number, text)
            if sample is None or (samples and sample.t < samples[-1].t):
                broken += 1
                self.lost += 1
                continue
            samples.append(sample)
        if broken:
            self.report.append(f"{broken} line(s) partial or not readable")
        self.report.append(f"{len(samples)} line(s), {sum(s.late for s in samples)} late")
        yield from self._events(raw_path.name, probe, samples)

    def _events(
        self, name: str, probe: Mapping[str, Any], samples: Sequence[Sample]
    ) -> Iterator[Event]:
        words = probe["args"]["words"]
        before: dict[tuple[str, str], int | None] = {}
        seqs: dict[str, int | None] = {}
        missed: Counter[str] = Counter()
        widths: list[int] = []
        item = 0
        for i, sample in enumerate(samples):
            timing: dict[str, Any] = {"timing": ORDER}
            t = sample.t
            if 0 < i < len(samples) - 1:
                t = samples[i + 1].t
                timing = {
                    "timing": timing_of(probe, SAMPLED),
                    "t_lo": samples[i - 1].t,
                    "t_hi": t,
                }
                widths.append(t - samples[i - 1].t)
            for word, table in words.items():
                value = sample.words[word]
                attrs = {"word": word, "late": sample.late, **timing}
                if value is not None:
                    attrs |= {n: word_value(value, f) for n, f in table.get("keep", {}).items()}
                if "seq" in table:
                    gap = _gap(seqs.get(word), value, table["seq"])
                    seqs[word] = None if value is None else word_value(value, table["seq"])
                    missed[word] += gap
                    attrs |= {"seq": seqs[word], "missed": gap}
                for signal, where in table["fields"].items():
                    now = None if value is None else word_value(value, where)
                    changed = now is not None and now != before.get((word, signal))
                    before[(word, signal)] = now
                    if changed:
                        yield Event(
                            str(table.get("boundary", probe["id"])),
                            item,
                            t,
                            self.clock,
                            f"{name}:{sample.number}",
                            {**attrs, "signal": signal, "value": now},
                        )
                        item += 1
        self.report += [f"{w}: {n} publish(es) not sampled" for w, n in sorted(missed.items())]
        if widths:
            self.report.append(
                f"bracket width ns: median {median_low(widths)}, largest {max(widths)}"
            )


def _gap(before: int | None, word: int | None, where: Mapping[str, Any]) -> int:
    """Publishes between two samples of a word; none are counted across a restart."""
    if before is None or word is None:
        return 0
    return max(word_value(word, where) - before - 1, 0)


def _served(chain: Mapping[str, Any], probe: Mapping[str, Any]) -> set[str]:
    return {b["id"] for b in chain["boundaries"] if b["probe"] == probe["id"]}


def patterns_of(args: Mapping[str, Any]) -> dict[str, re.Pattern[str]] | str:
    """``args.patterns`` compiled, or why it cannot be."""
    patterns = args.get("patterns", {})
    if not isinstance(patterns, dict) or not all(isinstance(p, str) for p in patterns.values()):
        return "args.patterns is not a table of regular expressions"
    try:
        return {str(name): re.compile(p) for name, p in patterns.items()}
    except re.error as exc:
        return f"args.patterns: {exc}"


class StampedLinesAdapter(_Reader):
    """``stamped-lines``: every line is an event at the probe's own id."""

    def read(
        self, raw_path: Path, chain: Mapping[str, Any], probe: Mapping[str, Any]
    ) -> Iterator[Event]:
        """Yield the log's lines in the order they were read."""
        del chain  # a log line is no crossing of a boundary by an item
        lines = list(lines_of(raw_path))
        args = probe.get("args", {})
        self.refused = clock_problem(lines[0][1] if lines else "", args)
        patterns = patterns_of(args)
        if isinstance(patterns, str):
            self.refused = self.refused or patterns
        if self.refused is not None or isinstance(patterns, str):
            self.lost = len(lines)
            return
        item = 0
        for number, text in lines[1:]:
            data = object_of(text)
            if data is None or not is_int(data.get("t")) or not isinstance(data.get("line"), str):
                self.lost += 1
                continue
            t, line = data["t"], data["line"]
            if data.get("partial"):
                self._lose("partial line", 1, t, t)
                continue
            attrs: dict[str, Any] = {"timing": timing_of(probe, UPPER_BOUND), "match": []}
            for name, pattern in patterns.items():
                match = pattern.search(line)
                if match is not None:
                    attrs["match"].append(name)
                    attrs |= {k: v for k, v in match.groupdict().items() if v is not None}
            src = f"{raw_path.name}:{number}"
            yield Event(str(probe["id"]), item, t, self.clock, src, {**attrs, "line": line})
            item += 1
        if self.lost:
            self.report.append(f"{self.lost} line(s) partial or not readable")


@dataclass(frozen=True)
class _Grab:
    number: int
    t0: int
    t1: int
    sha256: str
    regions: Mapping[str, str]


def _grab(number: int, text: str) -> _Grab | None:
    data = object_of(text)
    if data is None or not is_int(data.get("t0")) or not is_int(data.get("t1")):
        return None
    regions, sha256 = data.get("regions"), data.get("frame_sha256")
    if data["t1"] < data["t0"] or not isinstance(regions, dict) or not isinstance(sha256, str):
        return None
    if any(state not in STATES for state in regions.values()):
        return None
    return _Grab(number, data["t0"], data["t1"], sha256, regions)


class DisplayAdapter(_Reader):
    """``display``; ``lost`` counts grabs missing from the period and lines that do not parse."""

    def __init__(self, clock: str) -> None:
        super().__init__(clock)
        self.unusable: str | None = None
        self.regions: frozenset[str] = frozenset()  # those the file can say something of

    def read(
        self, raw_path: Path, chain: Mapping[str, Any], probe: Mapping[str, Any]
    ) -> Iterator[Event]:
        """Yield an event per region that changed, in the order of the grabs."""
        lines = list(lines_of(raw_path))
        header = (object_of(lines[0][1]) if lines else None) or {}
        self.refused = clock_problem(lines[0][1] if lines else "", probe.get("args", {}))
        period = header["period_ns"] if is_int(header.get("period_ns")) else 0
        if self.refused is None and period <= 0:
            self.refused = "header has no period_ns"
        if self.refused is not None:
            self.lost = len(lines)
            return
        if header.get("regions_confirmed") is not True:
            self.unusable = "regions not confirmed"
        grabs: list[_Grab] = []
        for number, text in lines[1:]:
            grab = _grab(number, text)
            if grab is None or (grabs and grab.t0 <= grabs[-1].t0):
                self.lost += 1
                continue
            if grabs:
                self._missed(grabs[-1], grab, period)
            grabs.append(grab)
        named = header.get("regions")
        self.regions = frozenset(map(str, named) if isinstance(named, list) else ()).union(
            *(g.regions for g in grabs)
        )
        self._summarise(grabs)
        lit = probe.get("args", {}).get("lit_region")
        if lit is not None:
            if self.unusable is None and lit not in self.regions:
                self.unusable = f"region {lit} not calibrated: not judged"
            dark = sum(g.regions.get(lit) != "on" for g in grabs)
            if dark:
                self.report.append(f"{dark} grab(s) with region {lit} not on: not readable")
        served = sorted(_served(chain, probe))
        boundary = served[0] if len(served) == 1 else str(probe["id"])
        fixed = {} if lit is None else {"lit_region": lit}
        for event in self._events(raw_path.name, (boundary, timing_of(probe, SAMPLED)), grabs):
            yield replace(event, attrs={**event.attrs, **fixed})

    def _missed(self, a: _Grab, b: _Grab, period: int) -> None:
        missing = round((b.t0 - a.t0) / period) - 1
        if missing > 0:
            self._lose("missed grabs", missing, a.t0, b.t0)

    def _summarise(self, grabs: Sequence[_Grab]) -> None:
        missed = sum(loss.count for loss in self.losses)
        self.report.append(f"{len(grabs)} grab(s) of {len(grabs) + missed} expected")
        if grabs:
            took = [g.t1 - g.t0 for g in grabs]
            self.report.append(f"grab_ns: median {median_low(took)}, largest {max(took)}")
        unknown = sum("unknown" in g.regions.values() for g in grabs)
        if unknown:
            self.report.append(f"{unknown} grab(s) with a region that is neither on nor off")

    def _events(self, name: str, kind: tuple[str, str], grabs: Sequence[_Grab]) -> Iterator[Event]:
        boundary, sampled = kind
        before: _Grab | None = None
        item = 0
        for grab in grabs:
            timing: dict[str, Any] = {"timing": ORDER}
            if before is not None:
                timing = {"timing": sampled, "t_lo": before.t0, "t_hi": grab.t1}
            for region, state in sorted(grab.regions.items()):
                was = before.regions.get(region) if before else None
                if state == was:
                    continue
                attrs = {
                    "region": region,
                    "state": state,
                    "was": was,
                    "regions": dict(grab.regions),
                    "grab_ns": grab.t1 - grab.t0,
                    "frame_sha256": grab.sha256,
                    **timing,
                }
                src = f"{name}:{grab.number}"
                yield Event(boundary, item, grab.t1, self.clock, src, attrs)
                item += 1
            before = grab


def arm_headed(
    path: Path, probe: Mapping[str, Any], grows: bool, bound_s: float = ARM_BOUND_S
) -> tuple[str, str]:
    """Arm on a collector's file: its header must name the clocks the probe declares and, with
    ``grows``, lines must be coming in."""
    deadline = time.monotonic() + bound_s
    start: int | None = None
    while True:
        first = _first_line(path)
        if first is not None:
            problem = clock_problem(first, probe.get("args", {}))
            if problem is not None:
                return "not_armed", problem
            size = path.stat().st_size
            if not grows or (start is not None and size > start):
                return "armed", "the header names the declared clocks"
            start = size if start is None else start
        if time.monotonic() >= deadline:
            missing = f"{path.name}: no header line" if first is None else f"{path.name}: no growth"
            return "not_armed", f"{missing} within {bound_s:g} s"
        time.sleep(ARM_POLL_S)


def _first_line(path: Path) -> str | None:
    """The first line of a file being written, once it is complete."""
    if not path.is_file():
        return None
    with path.open("rb") as handle:
        line = handle.readline()
    return line.decode("utf-8", "replace") if line.endswith(b"\n") else None


def arm_state(path: Path, probe: Mapping[str, Any]) -> tuple[str, str]:
    """Arm on ``args.arm_file``, beside the probe's file: lines the target wrote, fetched early,
    since the probe's own file is fetched at ``stop``."""
    early = path.parent / str(probe.get("args", {}).get("arm_file", ""))
    if early.is_file() and any(sample_of(n, text) for n, text in lines_of(early)):
        return "armed", f"{early.name} holds samples"
    return "not_armed", f"{early.name}: no sample in it"
