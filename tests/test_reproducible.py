# SPDX-License-Identifier: Apache-2.0
# Copyright 2026 Lei Zhou
"""A recorded stub bundle: decoding is byte-reproducible, and its ledger is complete.

``stub-expected/`` holds the decode outputs of ``stub-bundle/`` from the checkout that recorded
it (the ledger's rows; its header line is compared field by field, the bundle checksum against
the committed bundle). Every later decode, here or in a fresh clone, must give the same bytes.
"""

from __future__ import annotations

import json

from hopbound.instrument.decode import render, sha256_file
from hopbound.instrument.files import check, dump_json, load
from instrument_support import KNOWN

BUNDLE = KNOWN / "stub-bundle"
EXPECTED = KNOWN / "stub-expected"


def test_decode_twice_and_against_the_recorded_outputs() -> None:
    first, second = render(BUNDLE), render(BUNDLE)
    assert first == second
    assert first.events == (EXPECTED / "events.jsonl").read_text(encoding="utf-8")
    assert first.clocks == (EXPECTED / "clocks.json").read_text(encoding="utf-8")
    header, rows = first.ledger.split("\n", 1)
    assert header == dump_json(
        {
            "schema": "hopbound/ledger/v0",
            "bundle_sha256": sha256_file(BUNDLE / "bundle.json"),
            "reference_clock": "host-mono",
            "warmup_excluded": 0,
            "calibration": {"verdict": "ok", "reasons": []},
            "definition": "reaction_time",
        }
    ).rstrip("\n")
    assert rows == (EXPECTED / "ledger-rows.jsonl").read_text(encoding="utf-8")


def test_recorded_outputs_validate() -> None:
    for name, kind in (
        ("events.jsonl", "events"),
        ("clocks.json", "clocks"),
    ):
        assert load(EXPECTED / name, expect=kind).kind == kind
    for line in (EXPECTED / "ledger-rows.jsonl").read_text(encoding="utf-8").splitlines():
        check(json.loads(line), "ledger", EXPECTED / "ledger-rows.jsonl", "row")


def test_stub_ledger_every_complete_item_has_deltas_sum_end_to_end_residual() -> None:
    bundle = load(BUNDLE / "bundle.json", expect="bundle").data
    assert bundle["calibration"]["verdict"] == "ok"
    header, *rows = [json.loads(line) for line in render(BUNDLE).ledger.splitlines()]
    assert header["calibration"] == {"verdict": "ok", "reasons": []}
    complete = [r for r in rows if "missing" not in r]
    assert len(complete) >= 20
    for row in complete:
        check(row, "ledger", EXPECTED / "ledger-rows.jsonl", "row")
        assert [(h["from"], h["to"]) for h in row["hops"]] == [
            ("b-emit", "b-stage-in"),
            ("b-stage-in", "b-stage-out"),
            ("b-stage-out", "b-sink"),
        ]
        assert all(type(h["delta_ns"]) is int and h["clock"] == "host-mono" for h in row["hops"])
        assert row["sum_ns"] == sum(h["delta_ns"] for h in row["hops"])
        assert row["end_to_end_ns"] - row["sum_ns"] == row["residual_ns"] == 0  # one clock
    for row in rows:
        if "missing" in row:
            assert "sum_ns" not in row
