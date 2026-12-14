# SPDX-License-Identifier: Apache-2.0
# Copyright 2026 Lei Zhou
"""Ledger: exact integer arithmetic, residual identity, missing and unaligned items."""

from __future__ import annotations

from pathlib import Path
from typing import Any

from hypothesis import given, settings
from hypothesis import strategies as st

from hopbound.instrument.adapters import Event
from hopbound.instrument.clocks import unaligned
from hopbound.instrument.files import check, load
from hopbound.instrument.ledger import build
from instrument_support import KNOWN

ROW = Path("ledger.jsonl")


def _events(path: Path) -> list[Event]:
    lines = load(path, expect="events").lines
    return [Event(e["boundary"], e["item"], e["t"], e["clock"], e["src"]) for e in lines]


def _hop(a: str, b: str, delta: int, clock: str = "c") -> dict[str, Any]:
    return {"from": a, "to": b, "delta_ns": delta, "error_ns": 0, "clock": clock}


PAIR = {"from": "b-in", "to": "b-out"}


def test_ledger_exact_hand_values() -> None:
    chain = load(KNOWN / "ledger-exact-chain.yaml", expect="chain").data
    ledger = build(_events(KNOWN / "ledger-exact-events.jsonl"), chain, {}, "c")
    assert ledger.warmup_excluded == 1  # item 0: seen before the first complete item, incomplete
    assert list(ledger.rows) == [
        {
            "item": 1,
            "branch": "main",
            "hops": [_hop("b0", "b1", 1000), _hop("b1", "b2", 0)],
            "sum_ns": 1000,
            "end_to_end": PAIR,
            "end_to_end_ns": 5000,
            "residual_ns": 4000,
        },
        {
            "item": 1,
            "branch": "alt",
            "hops": [_hop("b0", "b1", 1000), _hop("b1", "b3", 2000)],
            "sum_ns": 3000,
            "end_to_end": PAIR,
            "end_to_end_ns": 5000,
            "residual_ns": 2000,
        },
        {
            "item": 2,
            "branch": "main",
            "hops": [_hop("b0", "b1", 7), _hop("b1", "b2", 12)],
            "sum_ns": 19,
            "end_to_end": PAIR,
            "end_to_end_ns": 20,
            "residual_ns": 1,
        },
        {
            "item": 2,
            "branch": "alt",
            "hops": [_hop("b0", "b1", 7), _hop("b1", "b3", 3)],
            "sum_ns": 10,
            "end_to_end": PAIR,
            "end_to_end_ns": 20,
            "residual_ns": 10,
        },
        {"item": 3, "branch": "main", "hops": [_hop("b0", "b1", 1)], "missing": ["b2"]},
        {
            "item": 3,
            "branch": "alt",
            "hops": [_hop("b0", "b1", 1), _hop("b1", "b3", 2)],
            "sum_ns": 3,
            "end_to_end": PAIR,
            "end_to_end_ns": 5,
            "residual_ns": 2,
        },
    ]
    for row in ledger.rows:
        check(row, "ledger", ROW, "row")
        for value in (row.get("sum_ns"), row.get("end_to_end_ns"), row.get("residual_ns")):
            assert value is None or type(value) is int


def test_unaligned_interval_left_out_of_sum_and_end_to_end() -> None:
    chain = {
        "boundaries": [{"id": b, "probe": "p"} for b in ("b0", "b1", "b2", "b3")],
        "hops": [
            {"from": "b0", "to": "b1", "branch": "main"},
            {"from": "b1", "to": "b2", "branch": "main"},
            {"from": "b2", "to": "b3", "branch": "main"},
        ],
    }
    events = [
        Event("b0", 1, 1000, "host-mono", "x"),
        Event("b1", 1, 1100, "host-mono", "x"),
        Event("b2", 1, 7, "gt", "x"),
        Event("b3", 1, 57, "gt", "x"),
    ]
    ledger = build(events, chain, {"gt": unaligned("host-mono", "gt")}, "host-mono")
    assert list(ledger.rows) == [
        {
            "item": 1,
            "branch": "main",
            "hops": [
                _hop("b0", "b1", 100, "host-mono"),
                {**_hop("b2", "b3", 50, "gt"), "unaligned": True},
            ],
            "sum_ns": 100,
            "unaligned": ["b2", "b3"],
        }
    ]
    check(ledger.rows[0], "ledger", ROW, "row")


@st.composite
def shapes(draw: st.DrawFn) -> tuple[dict[str, Any], list[Event], tuple[str, str] | None]:
    count = draw(st.integers(2, 9))
    parents = [draw(st.integers(0, i - 1)) for i in range(1, count)]
    labels = st.sampled_from(["a", "b", "c"]) | st.none()
    hops = [
        {"from": f"n{p}", "to": f"n{i}", **({"branch": lab} if (lab := draw(labels)) else {})}
        for i, p in enumerate(parents, 1)
    ]
    chain: dict[str, Any] = {
        "boundaries": [{"id": f"n{i}", "probe": "p"} for i in range(count)],
        "hops": hops,
    }
    leaves = sorted({f"n{i}" for i in range(count)} - {h["from"] for h in hops})
    pair = (draw(st.sampled_from([f"n{i}" for i in range(count)])), draw(st.sampled_from(leaves)))
    use_pair = draw(st.booleans())
    if use_pair:
        chain["end_to_end"] = {"from": pair[0], "to": pair[1]}
    events = []
    for item in range(draw(st.integers(1, 4))):
        for i in range(count):
            t = draw(st.integers(-(2**63), 2**63))
            events.append(Event(f"n{i}", item, t, "c", "x"))
    return chain, events, pair if use_pair else None


@settings(max_examples=300, deadline=None)
@given(shapes())
def test_residual_identity_over_branch_shapes(
    case: tuple[dict[str, Any], list[Event], tuple[str, str] | None],
) -> None:
    chain, events, pair = case
    ledger = build(events, chain, {}, "c")
    assert ledger.rows
    for row in ledger.rows:
        assert row["residual_ns"] == row["end_to_end_ns"] - row["sum_ns"]
        assert row["sum_ns"] == sum(h["delta_ns"] for h in row["hops"])
        first, last = row["hops"][0]["from"], row["hops"][-1]["to"]
        if pair is None or pair == (first, last):
            assert row["residual_ns"] == 0
