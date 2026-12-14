# SPDX-License-Identifier: Apache-2.0
# Copyright 2026 Lei Zhou
"""Decoding a bundle: checksums, events in the window, lost counts, clock maps, ledger.

The same function serves ``capture`` (counts), ``ledger``, ``stat`` and conformance, so a bundle
decodes the same way everywhere. Clock-pair exchanges are probes of source ``pairs`` in the
domain of the clock they map; their raw file (``{"phase", "t_ref_send", "t_other",
"t_ref_recv"}`` per line) is refitted exactly on every decode.
"""

from __future__ import annotations

import hashlib
import json
from collections.abc import Mapping
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from hopbound.instrument.adapters import ADAPTERS, Event, make_adapter
from hopbound.instrument.clocks import (
    Calibrated,
    ClockError,
    ClockMap,
    Pair,
    calibrate,
    identity,
    unaligned,
)
from hopbound.instrument.files import HopboundFileError, dump_json, load
from hopbound.instrument.ledger import Ledger, build

PAIRS_SOURCE = "pairs"
PHASES = ("pre", "post")


@dataclass(frozen=True)
class Counts:
    """Per-probe counts for the window."""

    events: int
    lost: int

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


def clock_maps(
    bundle: Mapping[str, Any], raws: Mapping[str, Path]
) -> tuple[dict[str, ClockMap], dict[str, Calibrated]]:
    """Identity for the reference clock; for any other clock, the outcome of its clock pairing."""
    probes = bundle["probes"]
    reference = probes["reference_clock"]
    clocks = domain_clocks(probes)
    window = bundle["window"]
    mid = (window["start_ns"] + window["end_ns"]) // 2
    maps: dict[str, ClockMap] = {reference: identity(reference)}
    calibrated: dict[str, Calibrated] = {}
    for clock in sorted(set(clocks.values()) - {reference}):
        sources = [
            p["id"]
            for p in probes["probes"]
            if p["source"] == PAIRS_SOURCE and clocks[p["id"]] == clock
        ]
        if not sources or sources[0] not in raws:
            maps[clock] = unaligned(reference, clock)
            continue
        phases = read_pairs(raws[sources[0]])
        calibrated[clock] = calibrate(phases["pre"], phases["post"], reference, clock, mid)
        maps[clock] = calibrated[clock].used
    return maps, calibrated


def _in_window(event: Event, maps: Mapping[str, ClockMap], window: Mapping[str, Any]) -> bool:
    clock_map = maps.get(event.clock)
    if clock_map is None or not clock_map.aligned:
        return (
            True  # cannot be placed on the reference clock: kept, and its intervals stay unaligned
        )
    try:
        t = clock_map.map(event.t)
    except ClockError:
        return False  # outside the span of the mapping's pairs: never mapped, never in the window
    return bool(window["start_ns"] <= t <= window["end_ns"])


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


def decode(bundle_dir: Path, bundle: Mapping[str, Any]) -> Decoded:
    """Decode a bundle whose checksums verify."""
    verify(bundle_dir, bundle)
    probes = bundle["probes"]
    chain = bundle["chain"]
    if chain is None:
        raise HopboundFileError(f"{bundle_dir}: bundle has no chain; nothing to decode")
    raws = raw_by_probe(bundle_dir, bundle)
    maps, calibrated = clock_maps(bundle, raws)
    in_band = chain["correlation"]["strategy"] == "in-band"
    clocks = domain_clocks(probes)
    events: list[Event] = []
    counts: dict[str, Counts] = {}
    for probe in probes["probes"]:
        if probe["source"] not in ADAPTERS or probe["id"] not in raws:
            continue
        adapter = make_adapter(probe["source"], clocks[probe["id"]])
        window = [
            e
            for e in adapter.read(raws[probe["id"]], chain, probe)
            if _in_window(e, maps, bundle["window"])
        ]
        kept, repeats = _first_only(window)
        lost = adapter.lost + repeats + (_gaps(kept) if in_band else 0)
        counts[probe["id"]] = Counts(len(kept), lost)
        events.extend(kept)
    return Decoded(probes["reference_clock"], tuple(events), counts, maps, calibrated)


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
