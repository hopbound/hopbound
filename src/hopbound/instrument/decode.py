# SPDX-License-Identifier: Apache-2.0
# Copyright 2026 Lei Zhou
"""Decoding a bundle: checksums, events in the window, lost counts, clock maps, ledger.

The same function serves ``capture`` (counts), ``ledger``, ``stat`` and conformance, so a bundle
decodes the same way everywhere. Clock-pair exchanges are probes of source ``pairs`` in the
domain of the clock they map; their raw file (``{"phase", "t_ref_send", "t_other",
"t_ref_recv"}`` per line) is refitted exactly on every decode, with the reference clock's
resolution (the floor's ``getres_ns``) and the other clock's declared ``resolution_ns``.

The window: on a mapped clock an event is tested on its mapped time; one outside the span of the
mapping's pairs is counted ``out_of_span``. On an unaligned clock the window is that clock's own
pairing stamps: after the last pre ``t_other``, before the first post ``t_other``. A clock with no
pairs has its events dropped and counted ``no_pairs``.

Loss: an adapter may say when a loss happened (``losses``, on its event clock); one that lies wholly
outside the window is not the window's and is not counted. Loss without a time always counts.
"""

from __future__ import annotations

import hashlib
import json
from collections.abc import Mapping
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

from hopbound.instrument.adapters import ADAPTERS, make_adapter
from hopbound.instrument.clocks import (
    Calibrated,
    ClockError,
    ClockMap,
    Pair,
    calibrate,
    identity,
    unaligned,
)
from hopbound.instrument.events import Adapter, Event
from hopbound.instrument.files import HopboundFileError, dump_json, load
from hopbound.instrument.ledger import Ledger, build

PAIRS_SOURCE = "pairs"
PHASES = ("pre", "post")


@dataclass(frozen=True)
class Counts:
    """Per-probe counts for the window. ``lost`` is an upper bound: a repeat and the gap it
    leaves can both count, and loss at the window's edges is not seen."""

    events: int
    lost: int
    out_of_span: int = 0
    no_pairs: int = 0

    @property
    def silent(self) -> bool:
        """A probe with no event in the window."""
        return self.events == 0


@dataclass(frozen=True)
class Decoded:
    """Everything decoded from one bundle."""

    reference: str
    events: tuple[Event, ...]
    counts: Mapping[str, Counts]
    maps: Mapping[str, ClockMap]
    calibrated: Mapping[str, Calibrated]
    no_pairs: tuple[str, ...] = ()
    refused: Mapping[str, str] = field(default_factory=dict)  # probe -> why its file is refused
    unusable: Mapping[str, str] = field(default_factory=dict)  # probe -> why it says nothing yet
    by_probe: Mapping[str, tuple[Event, ...]] = field(default_factory=dict)
    reports: Mapping[str, tuple[str, ...]] = field(default_factory=dict)  # what to tell a reader
    regions: Mapping[str, frozenset[str]] = field(default_factory=dict)  # a display's, calibrated
    clocks: Mapping[str, str] = field(default_factory=dict)  # probe -> the clock of its domain
    opened: int = 0  # when the window opened, on the reference clock
    opening: Mapping[str, Event] = field(default_factory=dict)  # probe -> its last event before


def sha256_file(path: Path) -> str:
    """Hex sha256 of a file."""
    return hashlib.sha256(path.read_bytes()).hexdigest()


def verify(bundle_dir: Path, bundle: Mapping[str, Any]) -> None:
    """Refuse a bundle whose raw files are missing or do not match their checksums."""
    for raw in bundle["raw"]:
        path = (bundle_dir / raw["path"]).resolve()
        if not path.is_relative_to(bundle_dir.resolve()) or not path.is_file():
            raise HopboundFileError(f"{bundle_dir}: raw file {raw['path']} missing")
        if sha256_file(path) != raw["sha256"]:
            raise HopboundFileError(f"{bundle_dir}: checksum of {raw['path']} does not verify")


def domain_clocks(probes: Mapping[str, Any]) -> dict[str, str]:
    """Probe id -> the clock of its domain."""
    clocks = {d["id"]: d["clock"] for d in probes["domains"]}
    return {p["id"]: clocks[p["domain"]] for p in probes["probes"]}


def read_pairs(path: Path) -> dict[str, list[Pair]]:
    """A pairs file by phase; a malformed line is refused (it is calibration input)."""
    phases: dict[str, list[Pair]] = {phase: [] for phase in PHASES}
    for number, line in enumerate(path.read_text(encoding="utf-8").splitlines(), 1):
        if not line.strip():
            continue
        try:
            data = json.loads(line)
            phases[data["phase"]].append(
                Pair(int(data["t_ref_send"]), int(data["t_other"]), int(data["t_ref_recv"]))
            )
        except (json.JSONDecodeError, KeyError, TypeError, ValueError) as exc:
            raise HopboundFileError(f"{path}:{number}: not a pairs line: {exc}") from exc
    return phases


def raw_by_probe(bundle_dir: Path, bundle: Mapping[str, Any]) -> dict[str, Path]:
    """Probe id -> its raw file in the bundle."""
    return {raw["probe"]: bundle_dir / raw["path"] for raw in bundle["raw"]}


def resolution(probes: Mapping[str, Any], clock: str) -> int:
    """The declared resolution of a paired clock; refused when absent."""
    declared = probes.get("clocks", {}).get(clock, {}).get("resolution_ns")
    if declared is None:
        raise HopboundFileError(
            f"clock {clock}: paired, but probes declare no clocks.{clock}.resolution_ns"
        )
    return int(declared)


def pair_probes(probes: Mapping[str, Any]) -> dict[str, str]:
    """Each non-reference clock with a pairs probe -> its first pairs probe."""
    clocks = domain_clocks(probes)
    found: dict[str, str] = {}
    for probe in probes["probes"]:
        clock = clocks[probe["id"]]
        if probe["source"] == PAIRS_SOURCE and clock != probes["reference_clock"]:
            found.setdefault(clock, probe["id"])
    return found


def clock_maps(
    probes: Mapping[str, Any], raws: Mapping[str, Path], res_ref: int
) -> tuple[dict[str, ClockMap], dict[str, Calibrated]]:
    """Identity for the reference clock; for any other clock, the outcome of its clock pairing."""
    reference = probes["reference_clock"]
    sources = pair_probes(probes)
    maps: dict[str, ClockMap] = {reference: identity(reference, res_ref=res_ref)}
    calibrated: dict[str, Calibrated] = {}
    for clock in sorted(set(domain_clocks(probes).values()) - {reference}):
        source = sources.get(clock)
        if source is None or source not in raws:
            maps[clock] = unaligned(reference, clock, res_ref=res_ref)
            continue
        phases = read_pairs(raws[source])
        calibrated[clock] = calibrate(
            phases["pre"],
            phases["post"],
            reference,
            clock,
            res_ref=res_ref,
            res_other=resolution(probes, clock),
        )
        maps[clock] = calibrated[clock].used
    return maps, calibrated


@dataclass(frozen=True)
class _Window:
    start: int
    end: int
    maps: Mapping[str, ClockMap]
    bounds: Mapping[str, tuple[int, int]]  # an unaligned clock's own pairing stamps

    def place(self, event: Event) -> str:
        """``in``, ``out``, ``out_of_span`` or ``no_pairs``."""
        clock_map = self.maps.get(event.clock)
        if clock_map is not None and clock_map.aligned:
            try:
                t = clock_map.map(event.t)
            except ClockError:
                return "out_of_span"
            return "in" if self.start <= t <= self.end else "out"
        bounds = self.bounds.get(event.clock)
        if bounds is None:
            return "no_pairs"
        return "in" if bounds[0] < event.t < bounds[1] else "out"

    def last_before(self, events: list[Event]) -> Event | None:
        """The last of ``events`` that lies before the window, on a mapped clock."""
        found: tuple[int, Event] | None = None
        for event in events:
            clock_map = self.maps.get(event.clock)
            if clock_map is None or not clock_map.aligned:
                continue
            t = clock_map.map(event.t)  # it was placed, so it lies in the mapping's span
            if t < self.start and (found is None or t >= found[0]):
                found = t, event
        return found[1] if found is not None else None

    def excludes(self, clock: str, first: int, last: int) -> bool:
        """Whether a span of ``clock`` lies wholly before or wholly after the window. Unknown (no
        mapping, or outside its span) is no."""
        clock_map = self.maps.get(clock)
        if clock_map is None or not clock_map.aligned:
            return False
        try:
            return clock_map.map(last) < self.start or clock_map.map(first) > self.end
        except ClockError:
            return False


def _first_only(events: list[Event]) -> tuple[list[Event], int]:
    """Keep the first crossing of each (item, boundary); each repeat is counted lost."""
    seen: set[tuple[int | str, str]] = set()
    kept: list[Event] = []
    for event in events:
        key = (event.item, event.boundary)
        if key not in seen:
            seen.add(key)
            kept.append(event)
    return kept, len(events) - len(kept)


def _gaps(events: list[Event]) -> int:
    """Missing in-band integer ids between the first and last id seen, per boundary."""
    missing = 0
    by_boundary: dict[str, set[int]] = {}
    for event in events:
        if isinstance(event.item, int):
            by_boundary.setdefault(event.boundary, set()).add(event.item)
    for ids in by_boundary.values():
        ordered = sorted(ids)
        missing += sum(b - a - 1 for a, b in zip(ordered, ordered[1:], strict=False))
    return missing


def _outside(adapter: Adapter, clock: str, window: _Window) -> int:
    """How much of an adapter's loss happened wholly outside the window."""
    return sum(
        loss.count
        for loss in getattr(adapter, "losses", ())
        if window.excludes(clock, loss.first, loss.last)
    )


def floor_resolution(bundle: Mapping[str, Any]) -> int:
    """The reference clock's resolution, as the floor recorded it."""
    return int(bundle["calibration"]["floor"]["getres_ns"])


def decode(bundle_dir: Path, bundle: Mapping[str, Any], res_ref: int | None = None) -> Decoded:
    """Decode a bundle whose checksums verify."""
    verify(bundle_dir, bundle)
    probes = bundle["probes"]
    chain = bundle["chain"]
    if chain is None:
        raise HopboundFileError(f"{bundle_dir}: bundle has no chain; nothing to decode")
    raws = raw_by_probe(bundle_dir, bundle)
    res = floor_resolution(bundle) if res_ref is None else res_ref
    maps, calibrated = clock_maps(probes, raws, res)
    bounds = {c: cal.bounds for c, cal in calibrated.items() if cal.bounds is not None}
    window = _Window(bundle["window"]["start_ns"], bundle["window"]["end_ns"], maps, bounds)
    in_band = chain["correlation"]["strategy"] == "in-band"
    clocks = domain_clocks(probes)
    events: list[Event] = []
    counts: dict[str, Counts] = {}
    no_pairs: set[str] = set()
    refused: dict[str, str] = {}
    unusable: dict[str, str] = {}
    by_probe: dict[str, tuple[Event, ...]] = {}
    reports: dict[str, tuple[str, ...]] = {}
    regions: dict[str, frozenset[str]] = {}
    opening: dict[str, Event] = {}
    for probe in probes["probes"]:
        if probe["source"] not in ADAPTERS or probe["id"] not in raws:
            continue
        adapter = make_adapter(probe["source"], clocks[probe["id"]])
        placed: dict[str, list[Event]] = {"in": [], "out": [], "out_of_span": [], "no_pairs": []}
        for event in adapter.read(raws[probe["id"]], chain, probe):
            placed[window.place(event)].append(event)
        why = getattr(adapter, "refused", None)
        if why is not None:
            refused[probe["id"]] = why
        why = getattr(adapter, "unusable", None)
        if why is not None:
            unusable[probe["id"]] = why
        regions[probe["id"]] = getattr(adapter, "regions", frozenset())
        reports[probe["id"]] = tuple(getattr(adapter, "report", ()))
        no_pairs.update(e.clock for e in placed["no_pairs"])
        before = window.last_before(placed["out"])
        if before is not None:
            opening[probe["id"]] = before
        kept, repeats = _first_only(placed["in"])
        lost = (
            adapter.lost
            - _outside(adapter, clocks[probe["id"]], window)
            + repeats
            + (_gaps(kept) if in_band else 0)
        )
        counts[probe["id"]] = Counts(
            len(kept), lost, len(placed["out_of_span"]), len(placed["no_pairs"])
        )
        events.extend(kept)
        by_probe[probe["id"]] = tuple(kept)
    return Decoded(
        probes["reference_clock"],
        tuple(events),
        counts,
        maps,
        calibrated,
        tuple(sorted(no_pairs)),
        refused,
        unusable,
        by_probe,
        {p: lines for p, lines in reports.items() if lines},
        {p: names for p, names in regions.items() if names},
        clocks,
        window.start,
        opening,
    )


UNCORRELATED = "none-yet"  # correlation.decoder of a chain whose items are not yet correlated


def uncorrelated(bundle: Mapping[str, Any]) -> str | None:
    """Why no ledger is made of a bundle whose chain says its items are not correlated yet."""
    chain = bundle["chain"]
    if chain is None or chain["correlation"].get("decoder") != UNCORRELATED:
        return None
    return f"items are not yet correlated (correlation.decoder: {UNCORRELATED}); no hop is timed"


def load_bundle(bundle_dir: Path) -> dict[str, Any]:
    """Read and validate ``bundle.json``."""
    return load(bundle_dir / "bundle.json", expect="bundle").data


def ledger_of(bundle_dir: Path, bundle: Mapping[str, Any], decoded: Decoded) -> Ledger:
    """The bundle's ledger."""
    return build(decoded.events, bundle["chain"], decoded.maps, decoded.reference)


@dataclass(frozen=True)
class Rendered:
    """The three decode outputs as text, exactly as written."""

    events: str
    clocks: str
    ledger: str


def render(bundle_dir: Path) -> Rendered:
    """Decode a bundle into ``events.jsonl``, ``clocks.json`` and ``ledger.jsonl`` text.

    Refuses a bundle whose calibration verdict is ``fail``; a ``degraded`` verdict is copied into
    the ledger header.
    """
    bundle = load_bundle(bundle_dir)
    calibration = bundle["calibration"]
    if calibration["verdict"] == "fail":
        raise HopboundFileError(
            f"{bundle_dir}: calibration verdict fail: {'; '.join(calibration['reasons'])}"
        )
    decoded = decode(bundle_dir, bundle)
    ledger = ledger_of(bundle_dir, bundle, decoded)
    header = {"schema": "hopbound/events/v0", "bundle": bundle_dir.name}
    clocks = {
        "schema": "hopbound/clocks/v0",
        "reference": decoded.reference,
        "entries": [decoded.maps[c].entry() for c in sorted(decoded.maps)],
    }
    ledger_header: dict[str, Any] = {
        "schema": "hopbound/ledger/v0",
        "bundle_sha256": sha256_file(bundle_dir / "bundle.json"),
        "reference_clock": decoded.reference,
        "warmup_excluded": ledger.warmup_excluded,
        "calibration": {"verdict": calibration["verdict"], "reasons": calibration["reasons"]},
    }
    if "definition" in bundle["chain"]:
        ledger_header["definition"] = bundle["chain"]["definition"]
    if ledger.correlation is not None:
        ledger_header["time_correlation"] = ledger.correlation
    return Rendered(
        dump_json(header) + "".join(dump_json(e.as_json()) for e in decoded.events),
        dump_json(clocks),
        dump_json(ledger_header) + "".join(dump_json(r) for r in ledger.rows),
    )


@dataclass(frozen=True)
class Outputs:
    """The three files ``ledger`` writes beside the bundle."""

    events: Path
    clocks: Path
    ledger: Path


def write_outputs(bundle_dir: Path) -> Outputs:
    """Write the decode outputs beside the bundle directory (never inside it)."""
    text = render(bundle_dir)
    out = bundle_dir.resolve().parent
    outputs = Outputs(out / "events.jsonl", out / "clocks.json", out / "ledger.jsonl")
    outputs.events.write_text(text.events, encoding="utf-8")
    outputs.clocks.write_text(text.clocks, encoding="utf-8")
    outputs.ledger.write_text(text.ledger, encoding="utf-8")
    return outputs
