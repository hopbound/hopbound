# SPDX-License-Identifier: Apache-2.0
# Copyright 2026 Lei Zhou
"""``stat``: the calibration verdict, then per-probe counts, then per-hop count/min/median/max.

The median is the lower median (``median_low``): an observed value in integer ns, never an
average of two. A hop shared by several branches is counted once per item. Hops on an unaligned
clock are summarised within that clock and labelled so. A chain whose items are not correlated yet
has no hop figures, and the summary says so.
"""

from __future__ import annotations

import statistics
from pathlib import Path
from typing import Any

from hopbound.instrument.decode import decode, ledger_of, load_bundle, uncorrelated

LOST_RULE = (
    "lost counts: a line that does not parse or validate counts 1; each id missing from a "
    "boundary's in-band sequence counts 1; a repeated crossing of one item at one boundary "
    "counts 1. "
    "A corrupt line that was itself the record of a missing id is counted twice (once as corrupt, "
    "once as missing): the rule cannot tell the two apart."
)


def summary(bundle_dir: Path) -> dict[str, Any]:
    """Verdict, probe counts and hop statistics for a bundle whose checksums verify."""
    bundle = load_bundle(bundle_dir)
    decoded = decode(bundle_dir, bundle)
    calibration = bundle["calibration"]
    probes = {
        p: {"events": c.events, "lost": c.lost, "silent": c.silent}
        for p, c in sorted(decoded.counts.items())
    }
    for probe_id, entry in bundle["counts"].items():
        probes.setdefault(probe_id, entry)
    deltas: dict[tuple[str, str, str], dict[int | str, int]] = {}
    refused = uncorrelated(bundle)
    for row in () if refused else ledger_of(bundle_dir, bundle, decoded).rows:
        for hop in row["hops"]:
            clock = hop.get("clock") or hop.get("mapping", "")
            key = (hop["from"], hop["to"], clock + (" (unaligned)" if hop.get("unaligned") else ""))
            deltas.setdefault(key, {})[row["item"]] = hop["delta_ns"]
    hops = [
        {
            "from": a,
            "to": b,
            "clock": clock,
            "count": len(values),
            "min_ns": min(values.values()),
            "median_low_ns": statistics.median_low(values.values()),
            "max_ns": max(values.values()),
        }
        for (a, b, clock), values in deltas.items()
    ]
    return {
        "verdict": calibration["verdict"],
        "reasons": calibration["reasons"],
        "probes": probes,
        "hops": hops,
        "note": refused,
    }


def lines(result: dict[str, Any]) -> list[str]:
    """The summary as printed, verdict first."""
    out = [f"calibration: {result['verdict']}" + "".join(f"\n  {r}" for r in result["reasons"])]
    out.append("probe                 events      lost  silent")
    for probe_id, c in result["probes"].items():
        out.append(
            f"{probe_id:20} {c['events']:7d} {c['lost']:9d}  {'yes' if c['silent'] else 'no'}"
        )
    if result.get("note"):
        return [*out, str(result["note"])]
    out.append(
        f"{'hop':38} {'clock':16} {'count':>6} {'min_ns':>11} {'median_low_ns':>14} {'max_ns':>11}"
    )
    for h in result["hops"]:
        name = f"{h['from']} -> {h['to']}"
        out.append(
            f"{name:38} {h['clock']:16} {h['count']:6d} {h['min_ns']:11d} "
            f"{h['median_low_ns']:14d} {h['max_ns']:11d}"
        )
    return out
