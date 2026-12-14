# SPDX-License-Identifier: Apache-2.0
# Copyright 2026 Lei Zhou
"""Conformance check, instrument part: judged on one bundle.

Every probe produces events or is declared unobserved; the bundle's checksums verify; decoding
the bundle twice gives byte-identical output. Each check returns ``(passed, detail)``.
"""

from __future__ import annotations

from pathlib import Path
from typing import Any

from hopbound.instrument.decode import decode, load_bundle, render, verify
from hopbound.instrument.files import HopboundFileError


def probes_produce_events(bundle_dir: Path) -> tuple[bool, dict[str, Any]]:
    """Every probe has events, or is declared unobserved."""
    bundle = load_bundle(bundle_dir)
    unobserved = {p["id"] for p in bundle["probes"]["probes"] if p.get("unobserved")}
    silent = sorted(
        p for p, c in bundle["counts"].items() if c["events"] == 0 and p not in unobserved
    )
    return not silent, {
        "counts": bundle["counts"],
        "declared_unobserved": sorted(unobserved),
        "silent": silent,
    }


def checksums_verify(bundle_dir: Path) -> tuple[bool, dict[str, Any]]:
    """Every raw file is present and matches its sha256."""
    bundle = load_bundle(bundle_dir)
    try:
        verify(bundle_dir, bundle)
    except HopboundFileError as exc:
        return False, {"error": str(exc)}
    return True, {"raw": bundle["raw"]}


def decode_twice_identical(bundle_dir: Path) -> tuple[bool, dict[str, Any]]:
    """Two decodes give the same bytes for events, clocks and ledger."""
    first, second = render(bundle_dir), render(bundle_dir)
    same = {
        "events": first.events == second.events,
        "clocks": first.clocks == second.clocks,
        "ledger": first.ledger == second.ledger,
    }
    return all(same.values()), {"identical": same, "ledger_lines": first.ledger.count("\n")}


def observed_boundaries_have_events(bundle_dir: Path) -> tuple[bool, dict[str, Any]]:
    """Every chain boundary with ``observed: true`` has at least one event in the window."""
    bundle = load_bundle(bundle_dir)
    seen = {e.boundary for e in decode(bundle_dir, bundle).events}
    required = [b["id"] for b in bundle["chain"]["boundaries"] if b["observed"] is True]
    missing = [b for b in required if b not in seen]
    return not missing, {"observed_true": required, "without_events": missing}


def raw_checksum(bundle_dir: Path, probe_id: str) -> str | None:
    """The sha256 the bundle records for a probe's raw file."""
    for raw in load_bundle(bundle_dir)["raw"]:
        if raw["probe"] == probe_id:
            return str(raw["sha256"])
    return None
