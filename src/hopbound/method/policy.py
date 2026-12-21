# SPDX-License-Identifier: Apache-2.0
# Copyright 2026 Lei Zhou
"""Policy check: after a fault, detection plus reaction within the fault-tolerant time interval.

A contract's ``policy`` names the fault and reaction boundaries, the interval (``ftti``) and,
when the target marks it, the boundary at which the fault is ``detected``. For every occurrence
of the fault, the time to the first reaction after it is measured; when detection is marked,
the two parts are reported separately. Every occurrence must stay within the interval, judged with
its stated clock error like any contract: ``pass`` or ``fail`` only when the error cannot change
the answer, else ``incomplete``. A fault with no reaction after it fails. One occurrence that fails
makes the verdict ``fail``; else one that is undecided makes it ``incomplete``.
"""

from __future__ import annotations

from collections.abc import Iterable, Mapping, Sequence
from fractions import Fraction
from typing import Any

from hopbound.instrument.adapters import Event
from hopbound.instrument.clocks import ClockMap, ceil_float, identity
from hopbound.instrument.comply import ContractError, judge, quantity_ns
from hopbound.instrument.ledger import Stamp, stamp


def _first(
    stamps: Sequence[tuple[int, Stamp]], start: int, end: int | None
) -> tuple[int, Stamp] | None:
    """The first stamp at or after ``start`` (and not after ``end``)."""
    for t, one in stamps:
        if t >= start and (end is None or t <= end):
            return t, one
    return None


def _why(occurrence: Mapping[str, Any]) -> str:
    """Why an occurrence does not pass."""
    if "total_ns" not in occurrence:
        return "no reaction after it"
    if occurrence["verdict"] == "incomplete":
        return f"{occurrence['total_ns']} ns, within measurement error"
    return f"{occurrence['total_ns']} ns, over the interval"


def check_policy(
    contract: Mapping[str, Any],
    events: Iterable[Event],
    maps: Mapping[str, ClockMap],
    reference: str,
) -> dict[str, Any]:
    """The verdict (``pass``, ``fail``, ``incomplete``) and one entry per fault occurrence."""
    policy = contract.get("policy")
    if policy is None:
        raise ContractError(f"contract {contract['id']}: no policy")
    ftti = quantity_ns(policy["ftti"], f"contract {contract['id']}")
    names = [policy["fault"], policy["reaction"], policy.get("detected")]
    all_maps = {reference: identity(reference), **maps}
    times: dict[str, list[tuple[int, Stamp]]] = {name: [] for name in names if name}
    for event in events:
        if event.boundary in times:
            placed = stamp(event, all_maps)
            if placed.mapped is None:
                raise ContractError(
                    f"contract {contract['id']}: {event.boundary} is on clock {event.clock}, "
                    f"not aligned to {reference}"
                )
            times[event.boundary].append((placed.mapped, placed))
    for series in times.values():
        series.sort(key=lambda entry: entry[0])
    occurrences: list[dict[str, Any]] = []
    for t, fault in times[policy["fault"]]:
        entry: dict[str, Any] = {"fault_ns": t, "verdict": "fail", "within": False}
        occurrences.append(entry)
        reaction = _first(times[policy["reaction"]], t, None)
        if reaction is None:
            continue
        entry["total_ns"] = reaction[0] - t
        error = fault.error + reaction[1].error
        entry["error_ns"] = ceil_float(error)
        entry["verdict"] = judge(Fraction(entry["total_ns"]), error, ftti)
        entry["within"] = entry["verdict"] == "pass"
        detected = (
            _first(times[policy["detected"]], t, reaction[0]) if "detected" in policy else None
        )
        if detected is not None:
            entry["detection_ns"] = detected[0] - t
            entry["reaction_ns"] = reaction[0] - detected[0]
    reasons = [f"fault at {o['fault_ns']} ns: {_why(o)}" for o in occurrences if not o["within"]]
    if not occurrences:
        reasons = ["no fault occurred"]
    found = {o["verdict"] for o in occurrences}
    undecided = "incomplete" in found or not occurrences
    return {
        "contract": contract["id"],
        "verdict": "fail" if "fail" in found else "incomplete" if undecided else "pass",
        "ftti_ns": ftti,
        "occurrences": occurrences,
        "reasons": reasons,
    }
