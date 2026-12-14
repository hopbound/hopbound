# SPDX-License-Identifier: Apache-2.0
# Copyright 2026 Lei Zhou
"""Per-item, per-branch ledger: hop deltas, sum, end-to-end, residual (integer ns throughout).

A branch is a path from a first boundary to a leaf of the chain's hop graph. For each item and
branch: every hop with both ends observed gets ``delta = t(to) - t(from)``, both mapped to the
reference clock, naming the clock or mapping used and its error; ``sum`` is the sum of the aligned
hop deltas; ``end_to_end`` is last minus first boundary of the branch, or the chain's
``end_to_end`` pair; ``residual = end_to_end - sum``. An item missing a boundary is kept with
``missing`` and no sum, never matched to another item. Items before the first complete
propagation are excluded and counted (``warmup_excluded``).

Errors: a hop's ``error_ns`` is the sum of its two endpoints' mapping errors;
``end_to_end_error_ns`` the sum of the end-to-end pair's; ``residual_error_ns`` the end-to-end
error plus every hop's. A branch with an interval on an unaligned clock (reported only within that
clock) or with a hop dropped because it crosses to an unmapped clock is ``incomplete``: no sum, no
residual, ``dropped_hops`` counted; its end-to-end is still reported when its own pair is aligned.

A boundary with ``match`` (a ground-truth edge whose counter is not the item id) is correlated by
time: an item's crossing is the unique edge, on the reference clock, inside ``[t - before_ns,
t + after_ns]`` of the item's anchor boundary ``t``. No edge: missing. Two or more, or an edge
inside two items' windows: ``ambiguous``, and missing. An edge given to no item: ``unmatched``.
"""

from __future__ import annotations

from collections.abc import Iterable, Mapping, Sequence
from dataclasses import dataclass
from fractions import Fraction
from typing import Any

from hopbound.instrument.adapters import Event
from hopbound.instrument.clocks import ClockError, ClockMap, ceil_float, identity

DEFAULT_BRANCH = "main"


@dataclass(frozen=True)
class Hop:
    """One hop of the chain."""

    source: str
    target: str
    branch: str | None


@dataclass(frozen=True)
class Stamp:
    """An event's time: raw, and mapped to the reference clock when its clock is aligned."""

    raw: int
    clock: str
    mapped: int | None
    error: Fraction
    mapping: str


@dataclass(frozen=True)
class Ledger:
    """The ledger of one bundle."""

    rows: tuple[dict[str, Any], ...]
    warmup_excluded: int
    correlation: Mapping[str, Mapping[str, int]] | None = None


def branches(chain: Mapping[str, Any]) -> list[tuple[str, list[Hop]]]:
    """Every path from a first boundary to a leaf, with its branch name, in declaration order."""
    hops = [Hop(h["from"], h["to"], h.get("branch")) for h in chain["hops"]]
    targets = {h.target for h in hops}
    order = [b["id"] for b in chain["boundaries"]]
    roots = [b for b in order if b not in targets and any(h.source == b for h in hops)]
    paths: list[list[Hop]] = []

    def walk(node: str, path: list[Hop]) -> None:
        out = [h for h in hops if h.source == node]
        if not out:
            paths.append(path)
            return
        for hop in out:
            if hop.target in {h.source for h in path}:
                continue  # a cycle is not a path
            walk(hop.target, [*path, hop])

    for root in roots:
        walk(root, [])
    named: list[tuple[str, list[Hop]]] = []
    seen: dict[str, int] = {}
    for path in paths:
        labels = [h.branch for h in path if h.branch]
        name = labels[-1] if labels else DEFAULT_BRANCH
        seen[name] = seen.get(name, 0) + 1
        named.append((name if seen[name] == 1 else f"{name}-{seen[name]}", path))
    return named


def stamp(event: Event, maps: Mapping[str, ClockMap]) -> Stamp:
    """Map an event's time to the reference clock (or leave it unaligned)."""
    clock_map = maps.get(event.clock)
    if clock_map is None or not clock_map.aligned:
        return Stamp(event.t, event.clock, None, Fraction(0), "unaligned")
    try:
        mapped = clock_map.map(event.t)
    except ClockError:
        return Stamp(event.t, event.clock, None, Fraction(0), "unaligned")
    name = "identity" if clock_map.method == "identity" else f"{event.clock}:{clock_map.method}"
    return Stamp(event.t, event.clock, mapped, clock_map.error, name)


def _error(value: Fraction) -> int | float:
    return 0 if value == 0 else ceil_float(value)


def _hop_row(hop: Hop, a: Stamp, b: Stamp, reference: str) -> dict[str, Any] | None:
    if a.mapped is not None and b.mapped is not None:
        row: dict[str, Any] = {
            "from": hop.source,
            "to": hop.target,
            "delta_ns": b.mapped - a.mapped,
            "error_ns": _error(a.error + b.error),
        }
        if a.mapping == b.mapping == "identity":
            row["clock"] = reference
        else:
            row["mapping"] = a.mapping if a.mapping == b.mapping else f"{a.mapping}+{b.mapping}"
        return row
    if a.clock == b.clock:  # same unaligned clock: the interval is reported within that clock
        return {
            "from": hop.source,
            "to": hop.target,
            "delta_ns": b.raw - a.raw,
            "error_ns": 0,
            "clock": a.clock,
            "unaligned": True,
        }
    return None


def _item_key(item: int | str) -> tuple[int, int | str]:
    return (0, item) if isinstance(item, int) else (1, item)


def build(
    events: Iterable[Event],
    chain: Mapping[str, Any],
    maps: Mapping[str, ClockMap],
    reference: str,
) -> Ledger:
    """Compute the ledger; deterministic for the same inputs."""
    maps = {reference: identity(reference), **maps}
    matched = {b["id"]: b["match"] for b in chain["boundaries"] if "match" in b}
    stamps: dict[tuple[int | str, str], Stamp] = {}
    edges: dict[str, list[Stamp]] = {b: [] for b in matched}
    for event in events:
        if event.boundary in matched:
            edges[event.boundary].append(stamp(event, maps))
        else:
            stamps.setdefault((event.item, event.boundary), stamp(event, maps))
    items = sorted({item for item, _ in stamps}, key=_item_key)
    correlation = (
        {b: _correlate(b, rule, edges[b], items, stamps) for b, rule in matched.items()}
        if matched
        else None
    )
    context = _Context(chain.get("end_to_end"), stamps, reference)
    paths = branches(chain)
    rows_by_item: dict[int | str, list[dict[str, Any]]] = {}
    complete: set[int | str] = set()
    for item in items:
        rows = [_row(item, name, path, context) for name, path in paths]
        rows_by_item[item] = rows
        if rows and all("missing" not in r for r in rows):
            complete.add(item)
    first = {item: _earliest(item, stamps) for item in items}
    starts = [t for i in complete if (t := first[i]) is not None]
    start = min(starts) if starts else None
    excluded = set()
    for i in items:
        t = first[i]
        if start is not None and t is not None and t < start and i not in complete:
            excluded.add(i)
    ordered = sorted((i for i in items if i not in excluded), key=lambda i: _order(first[i], i))
    rows_out = tuple(row for item in ordered for row in rows_by_item[item])
    return Ledger(rows_out, len(excluded), correlation)


def _correlate(
    boundary: str,
    rule: Mapping[str, Any],
    edges: Sequence[Stamp],
    items: Sequence[int | str],
    stamps: dict[tuple[int | str, str], Stamp],
) -> dict[str, int]:
    """Give each item the unique edge inside its window around its anchor; count the rest."""
    candidates: dict[int | str, list[int]] = {}
    for item in items:
        anchor = stamps.get((item, rule["anchor"]))
        if anchor is None or anchor.mapped is None:
            continue
        low, high = anchor.mapped - rule["before_ns"], anchor.mapped + rule["after_ns"]
        candidates[item] = [
            k for k, e in enumerate(edges) if e.mapped is not None and low <= e.mapped <= high
        ]
    claims: dict[int, int] = {}
    for found in candidates.values():
        for k in found:
            claims[k] = claims.get(k, 0) + 1
    ambiguous = 0
    used: set[int] = set()
    for item, found in candidates.items():
        if len(found) == 1 and claims[found[0]] == 1:
            stamps[(item, boundary)] = edges[found[0]]
            used.add(found[0])
        elif found:
            ambiguous += 1
    return {"ambiguous": ambiguous, "unmatched": len(edges) - len(used)}


def _order(first: int | None, item: int | str) -> tuple[bool, int, tuple[int, int | str]]:
    """Rows by first mapped time; items with no mapped time last; then by item."""
    return (first is None, first if first is not None else 0, _item_key(item))


@dataclass(frozen=True)
class _Context:
    pair: Mapping[str, str] | None
    stamps: Mapping[tuple[int | str, str], Stamp]
    reference: str


def _earliest(item: int | str, stamps: Mapping[tuple[int | str, str], Stamp]) -> int | None:
    times = [s.mapped for (i, _), s in stamps.items() if i == item and s.mapped is not None]
    return min(times) if times else None


def _row(item: int | str, branch: str, path: Sequence[Hop], context: _Context) -> dict[str, Any]:
    pair, stamps, reference = context.pair, context.stamps, context.reference
    nodes = [path[0].source, *(h.target for h in path)] if path else []
    required = list(dict.fromkeys([*nodes, *([pair["from"], pair["to"]] if pair else [])]))
    missing = [b for b in required if (item, b) not in stamps]
    hops: list[dict[str, Any]] = []
    hop_errors = Fraction(0)
    dropped = 0
    for hop in path:
        a, b = stamps.get((item, hop.source)), stamps.get((item, hop.target))
        if a is None or b is None:
            continue
        hop_row = _hop_row(hop, a, b, reference)
        if hop_row is None:
            dropped += 1
            continue
        hops.append(hop_row)
        hop_errors += a.error + b.error
    row: dict[str, Any] = {"item": item, "branch": branch, "hops": hops}
    unaligned = [
        b for b in required if (s := stamps.get((item, b))) is not None and s.mapped is None
    ]
    if unaligned:
        row["unaligned"] = unaligned  # boundaries not placed on the reference clock
    if missing:
        row["missing"] = missing
        return row
    incomplete = dropped > 0 or any(h.get("unaligned") for h in hops)
    row["status"] = "incomplete" if incomplete else "complete"
    if incomplete:
        row["sum_ns"] = None
        row["residual_ns"] = None
        row["dropped_hops"] = dropped
    else:
        row["sum_ns"] = sum(h["delta_ns"] for h in hops)
    first, last = (pair["from"], pair["to"]) if pair else (nodes[0], nodes[-1])
    if pair:
        row["end_to_end"] = {"from": first, "to": last}
    a, b = stamps[(item, first)], stamps[(item, last)]
    if a.mapped is not None and b.mapped is not None:
        row["end_to_end_ns"] = b.mapped - a.mapped
        row["end_to_end_error_ns"] = _error(a.error + b.error)
        if not incomplete:
            row["residual_ns"] = row["end_to_end_ns"] - row["sum_ns"]
            row["residual_error_ns"] = _error(a.error + b.error + hop_errors)
    elif not incomplete:
        row["residual_ns"] = None  # the end-to-end pair is not on the reference clock
    return row
