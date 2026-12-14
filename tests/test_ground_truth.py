# SPDX-License-Identifier: Apache-2.0
# Copyright 2026 Lei Zhou
"""Ground truth: end-to-end from two edge-timer boundaries on clock gt, mapped to host-mono.

Inputs: one edges file per timer input (in, out), a pairs file mapping gt to host-mono, and the
stub's own records. Expected values are written by hand from those files: gt maps to host-mono
as gt + 1_000_000 (every pair has a round trip of 2 ns around that line).
"""

from __future__ import annotations

import json
from pathlib import Path

from hopbound.instrument.decode import render
from instrument_support import DATA, BundleSpec, build_bundle

FILES = {
    "p-source": DATA / "gt-source.jsonl",
    "p-stage": DATA / "gt-stage.jsonl",
    "p-sink": DATA / "gt-sink.jsonl",
    "p-in": DATA / "edges-stub-in.jsonl",
    "p-out": DATA / "edges-stub-out.jsonl",
}
PAIR = {"from": "b-in", "to": "b-out"}


def _hop(a: str, b: str, delta: int) -> dict[str, object]:
    return {"from": a, "to": b, "delta_ns": delta, "error_ns": 0, "clock": "host-mono"}


def _row(item: int, hops: tuple[int, int, int], e2e: int, residual: int) -> dict[str, object]:
    return {
        "item": item,
        "branch": "main",
        "hops": [
            _hop("b-emit", "b-stage-in", hops[0]),
            _hop("b-stage-in", "b-stage-out", hops[1]),
            _hop("b-stage-out", "b-sink", hops[2]),
        ],
        "sum_ns": sum(hops),
        "end_to_end": PAIR,
        "end_to_end_ns": e2e,
        "residual_ns": residual,
    }


def test_end_to_end_from_replayed_edges(tmp_path: Path) -> None:
    spec = BundleSpec(
        DATA / "gt-probes.yaml",
        DATA / "gt-chain.yaml",
        (1_000_500, 1_101_000),
        FILES,
        pairs_probe=("p-gt-pairs", DATA / "pairs-gt.jsonl"),
    )
    bundle = build_bundle(tmp_path / "bundle", spec)
    assert bundle["calibration"]["verdict"] == "ok"
    assert [m["agree"] for m in bundle["calibration"]["mappings"]] == [True]
    text = render(tmp_path / "bundle")
    header, *rows = [json.loads(line) for line in text.ledger.splitlines()]
    assert header["warmup_excluded"] == 0
    assert rows == [
        _row(1, (150, 1000, 80), 1700, 470),
        _row(2, (120, 1080, 90), 1800, 510),
        _row(3, (110, 1010, 80), 1650, 450),
    ]
    entries = json.loads(text.clocks)["entries"]
    assert entries == [
        {
            "pair": ["host-mono", "gt"],
            "method": "paired-event",
            "offset_ns": 1_000_000.0,
            "drift_ppm": 0.0,
            "error_ns": 1.5,
            "window": {"start_ns": 999_999, "end_ns": 1_102_001},
            "n": 6,
        },
        {
            "pair": ["host-mono", "host-mono"],
            "method": "identity",
            "offset_ns": 0.0,
            "drift_ppm": 0.0,
            "error_ns": 0.0,
            "window": None,
            "n": 0,
        },
    ]
