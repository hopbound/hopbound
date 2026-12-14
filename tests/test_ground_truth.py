# SPDX-License-Identifier: Apache-2.0
# Copyright 2026 Lei Zhou
"""Ground truth: end-to-end from two edge-timer boundaries on clock gt, mapped to host-mono.

Inputs: one edges file per timer input (in, out), a pairs file mapping gt to host-mono, and the
stub's own records. Expected values are written by hand from those files: gt maps to host-mono
as gt + 1_000_000 (every pair has a round trip of 2 ns around that line; both clocks have a
resolution of 1 ns, so a gt time carries ceil(1 + 0 + 1 + 1) + 1/2 = 3.5 ns). Each edge is
matched to its item by time: b-in within 1000 ns before the item's b-emit, b-out within 1000 ns
after its b-sink; the edge counter is not the item id.
"""

from __future__ import annotations

import json
from pathlib import Path
from typing import Any

from hopbound.instrument.decode import render
from instrument_support import DATA, KNOWN, BundleSpec, build_bundle

FILES = {
    "p-source": DATA / "gt-source.jsonl",
    "p-stage": DATA / "gt-stage.jsonl",
    "p-sink": DATA / "gt-sink.jsonl",
    "p-in": DATA / "edges-stub-in.jsonl",
    "p-out": DATA / "edges-stub-out.jsonl",
}
PAIR = {"from": "b-in", "to": "b-out"}
GT_ERROR = 3.5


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
        "status": "complete",
        "sum_ns": sum(hops),
        "end_to_end": PAIR,
        "end_to_end_ns": e2e,
        "end_to_end_error_ns": 2 * GT_ERROR,
        "residual_ns": residual,
        "residual_error_ns": 2 * GT_ERROR,
    }


ROWS = [
    _row(1, (150, 1000, 80), 1700, 470),
    _row(2, (120, 1080, 90), 1800, 510),
    _row(3, (110, 1010, 80), 1650, 450),
]


def _ledger(tmp_path: Path, **files: Path) -> tuple[dict[str, Any], list[dict[str, Any]]]:
    spec = BundleSpec(
        DATA / "gt-probes.yaml",
        DATA / "gt-chain.yaml",
        (1_000_500, 1_101_000),
        {**FILES, **files},
        pairs_probe=("p-gt-pairs", DATA / "pairs-gt.jsonl"),
    )
    build_bundle(tmp_path / "bundle", spec)
    header, *rows = [json.loads(line) for line in render(tmp_path / "bundle").ledger.splitlines()]
    return header, rows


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
    assert header["time_correlation"] == {
        "b-in": {"ambiguous": 0, "unmatched": 0},
        "b-out": {"ambiguous": 0, "unmatched": 0},
    }
    assert rows == ROWS
    entries = json.loads(text.clocks)["entries"]
    assert entries == [
        {
            "pair": ["host-mono", "gt"],
            "method": "paired-event",
            "t_other0": 51_000,
            "t_ref0": 1_051_000,
            "slope": "1/1",
            "drift_ppm": 0.0,
            "error_ns": GT_ERROR,
            "resolution_ns": {"ref": 1, "other": 1},
            "window": {"start_ns": 999_999, "end_ns": 1_102_001},
            "n": 6,
        },
        {
            "pair": ["host-mono", "host-mono"],
            "method": "identity",
            "t_other0": 0,
            "t_ref0": 0,
            "slope": "1/1",
            "drift_ppm": 0.0,
            "error_ns": 0,
            "resolution_ns": {"ref": 1, "other": 1},
            "window": None,
            "n": 0,
        },
    ]


def test_a_missed_edge_leaves_that_item_missing_and_shifts_no_other(tmp_path: Path) -> None:
    # the timer missed item 2's input edge and numbered the two it saw 1 and 2
    header, rows = _ledger(tmp_path, **{"p-in": KNOWN / "edges-missed-in.jsonl"})
    assert rows[0] == ROWS[0]
    assert rows[1]["item"] == 2
    assert rows[1]["missing"] == ["b-in"]
    assert rows[2] == ROWS[2]
    assert header["time_correlation"]["b-in"] == {"ambiguous": 0, "unmatched": 0}


def test_two_edges_in_one_window_are_ambiguous_and_a_stray_edge_unmatched(tmp_path: Path) -> None:
    header, rows = _ledger(tmp_path, **{"p-in": KNOWN / "edges-ambiguous-in.jsonl"})
    # item 1 first: an incomplete item before the first complete one would be warm-up
    assert rows[:2] == ROWS[:2]
    assert rows[2]["item"] == 3
    assert rows[2]["missing"] == ["b-in"]
    # the two edges near item 3 and the stray edge are matched to no item
    assert header["time_correlation"]["b-in"] == {"ambiguous": 1, "unmatched": 3}
