# SPDX-License-Identifier: Apache-2.0
# Copyright 2026 Lei Zhou
"""Ledger: exact integer arithmetic, residual identity, missing and unaligned items."""

from __future__ import annotations

from pathlib import Path
from typing import Any

from hypothesis import given, settings
from hypothesis import strategies as st

from hopbound.instrument.adapters import Event
from hopbound.instrument.clocks import fit, unaligned
from hopbound.instrument.decode import read_pairs
from hopbound.instrument.files import check, load
from hopbound.instrument.ledger import build
from instrument_support import DATA, KNOWN

ROW = Path("ledger.jsonl")


def _events(path: Path) -> list[Event]:
    lines = load(path, expect="events").lines
    return [Event(e["boundary"], e["item"], e["t"], e["clock"], e["src"]) for e in lines]


def _hop(a: str, b: str, delta: int, clock: str = "c") -> dict[str, Any]:
    return {"from": a, "to": b, "delta_ns": delta, "error_ns": 0, "clock": clock}


ZERO_ERRORS = {"status": "complete", "end_to_end_error_ns": 0, "residual_error_ns": 0}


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
            **ZERO_ERRORS,
        },
        {
            "item": 1,
            "branch": "alt",
            "hops": [_hop("b0", "b1", 1000), _hop("b1", "b3", 2000)],
            "sum_ns": 3000,
            "end_to_end": PAIR,
            "end_to_end_ns": 5000,
            "residual_ns": 2000,
            **ZERO_ERRORS,
        },
        {
            "item": 2,
            "branch": "main",
            "hops": [_hop("b0", "b1", 7), _hop("b1", "b2", 12)],
            "sum_ns": 19,
            "end_to_end": PAIR,
            "end_to_end_ns": 20,
            "residual_ns": 1,
            **ZERO_ERRORS,
        },
        {
            "item": 2,
            "branch": "alt",
            "hops": [_hop("b0", "b1", 7), _hop("b1", "b3", 3)],
            "sum_ns": 10,
            "end_to_end": PAIR,
            "end_to_end_ns": 20,
            "residual_ns": 10,
            **ZERO_ERRORS,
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
            **ZERO_ERRORS,
        },
    ]
    for row in ledger.rows:
        check(row, "ledger", ROW, "row")
        for value in (row.get("sum_ns"), row.get("end_to_end_ns"), row.get("residual_ns")):
            assert value is None or type(value) is int


def test_unaligned_interval_makes_the_row_incomplete() -> None:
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
            "status": "incomplete",
            "sum_ns": None,
            "residual_ns": None,
            "dropped_hops": 1,  # b1 -> b2 crosses from host-mono to the unaligned clock
            "unaligned": ["b2", "b3"],
        }
    ]
    check(ledger.rows[0], "ledger", ROW, "row")


def test_unaligned_middle_segment_is_not_reported_as_residual() -> None:
    # b0 and b3 on the reference clock, b1 and b2 on an unaligned clock
    chain = {
        "boundaries": [{"id": b, "probe": "p"} for b in ("b0", "b1", "b2", "b3")],
        "hops": [
            {"from": "b0", "to": "b1"},
            {"from": "b1", "to": "b2"},
            {"from": "b2", "to": "b3"},
        ],
    }
    events = [
        Event("b0", 1, 1000, "host-mono", "x"),
        Event("b1", 1, 7, "gt", "x"),
        Event("b2", 1, 57, "gt", "x"),
        Event("b3", 1, 5000, "host-mono", "x"),
    ]
    (row,) = build(events, chain, {"gt": unaligned("host-mono", "gt")}, "host-mono").rows
    assert row == {
        "item": 1,
        "branch": "main",
        "hops": [{**_hop("b1", "b2", 50, "gt"), "unaligned": True}],
        "status": "incomplete",
        "sum_ns": None,
        "residual_ns": None,
        "dropped_hops": 2,
        "end_to_end_ns": 4000,
        "end_to_end_error_ns": 0,
        "unaligned": ["b1", "b2"],
    }
    check(row, "ledger", ROW, "row")


# Error of hops through a mapped clock

KA10_CHAIN = {
    "boundaries": [{"id": b, "probe": "p"} for b in ("b0", "b1", "b2")],
    "hops": [{"from": "b0", "to": "b1"}, {"from": "b1", "to": "b2"}],
}
KA10_EVENTS = [
    Event("b0", 1, 1000, "gt", "x"),  # maps to 1_001_000
    Event("b1", 1, 1500, "gt", "x"),  # maps to 1_001_500
    Event("b2", 1, 1_001_700, "host-mono", "x"),
]


def _ka10(gt_error: float, within: float, total: float) -> dict[str, Any]:
    return {
        "item": 1,
        "branch": "main",
        "hops": [
            {
                "from": "b0",
                "to": "b1",
                "delta_ns": 500,
                "error_ns": within,
                "mapping": "gt:paired-event",
            },
            {
                "from": "b1",
                "to": "b2",
                "delta_ns": 200,
                "error_ns": gt_error,
                "mapping": "gt:paired-event+identity",
            },
        ],
        "status": "complete",
        "sum_ns": 700,
        "end_to_end_ns": 700,
        "end_to_end_error_ns": gt_error,
        "residual_ns": 0,
        "residual_error_ns": total,
    }


def test_mapped_hop_errors_add_their_endpoints() -> None:
    # gt = host-mono - 1_000_000, every pair a 2 ns round trip: error ceil(1) + 1/2 = 1.5
    pairs = read_pairs(DATA / "pairs-gt.jsonl")
    gt = fit([*pairs["pre"], *pairs["post"]], "host-mono", "gt")
    (row,) = build(KA10_EVENTS, KA10_CHAIN, {"gt": gt}, "host-mono").rows
    # within gt: 1.5 + 1.5; gt to host-mono: 1.5 + 0; end-to-end 1.5; residual 1.5 + 3 + 1.5
    assert row == _ka10(1.5, 3.0, 6.0)
    check(row, "ledger", ROW, "row")


def test_mapped_hop_errors_with_resolution() -> None:
    # resolution 1 ns on both clocks: error ceil(1 + 0 + 1 x 1 + 1) + 1/2 = 3.5
    pairs = read_pairs(DATA / "pairs-gt.jsonl")
    gt = fit([*pairs["pre"], *pairs["post"]], "host-mono", "gt", res_ref=1, res_other=1)
    (row,) = build(KA10_EVENTS, KA10_CHAIN, {"gt": gt}, "host-mono").rows
    assert row == _ka10(3.5, 7.0, 14.0)


# Ground-truth boundaries correlated by time, not by edge number

MATCH_CHAIN = {
    "boundaries": [
        {"id": "b-in", "probe": "p-in", "match": {"anchor": "b0", "before_ns": 100, "after_ns": 0}},
        {"id": "b0", "probe": "p"},
        {"id": "b1", "probe": "p"},
    ],
    "hops": [{"from": "b0", "to": "b1"}],
    "end_to_end": {"from": "b-in", "to": "b1"},
}


def test_ground_truth_edge_matched_by_time_missing_ambiguous_unmatched() -> None:
    host = [Event("b0", i, 1000 * i, "c", "x") for i in (1, 2, 3)]
    host += [Event("b1", i, 1000 * i + 50, "c", "x") for i in (1, 2, 3)]
    # edge counters 11..14 are not item ids: 950 serves item 1; none near item 2; two near
    # item 3 (ambiguous); 5000 near nothing
    edges = [
        Event("b-in", n, t, "c", "x") for n, t in ((11, 950), (12, 2950), (13, 2980), (14, 5000))
    ]
    ledger = build([*edges, *host], MATCH_CHAIN, {}, "c")
    rows = {r["item"]: r for r in ledger.rows}
    assert rows[1]["end_to_end_ns"] == 100
    assert rows[1]["status"] == "complete"
    assert rows[2]["missing"] == ["b-in"]
    assert rows[3]["missing"] == ["b-in"]
    assert set(rows) == {1, 2, 3}
    assert ledger.correlation == {"b-in": {"ambiguous": 1, "unmatched": 3}}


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
    raw = {(e.item, e.boundary): e.t for e in events}
    ledger = build(events, chain, {}, "c")
    assert ledger.rows
    for row in ledger.rows:
        item = row["item"]
        for hop in row["hops"]:
            assert hop["delta_ns"] == raw[(item, hop["to"])] - raw[(item, hop["from"])]
        first, last = row["hops"][0]["from"], row["hops"][-1]["to"]
        a, b = pair if pair is not None else (first, last)
        assert row["end_to_end_ns"] == raw[(item, b)] - raw[(item, a)]
        hop_sum = sum(raw[(item, h["to"])] - raw[(item, h["from"])] for h in row["hops"])
        assert row["sum_ns"] == hop_sum
        assert row["residual_ns"] == row["end_to_end_ns"] - hop_sum
        if pair is None or pair == (first, last):
            assert row["residual_ns"] == 0


def test_an_item_without_its_anchor_has_the_matched_boundary_missing() -> None:
    events = [
        Event("b-in", 1, 950, "c", "x"),
        Event("b0", 1, 1000, "c", "x"),
        Event("b1", 1, 1050, "c", "x"),
        Event("b1", 2, 2050, "c", "x"),  # item 2's anchor b0 was not seen
    ]
    ledger = build(events, MATCH_CHAIN, {}, "c")
    rows = {r["item"]: r for r in ledger.rows}
    assert rows[1]["end_to_end_ns"] == 100
    assert rows[2]["missing"] == ["b0", "b-in"]
    assert ledger.correlation == {"b-in": {"ambiguous": 0, "unmatched": 0}}


def test_complete_branch_whose_end_to_end_pair_is_unaligned_has_no_residual() -> None:
    chain = {
        "boundaries": [{"id": b, "probe": "p"} for b in ("e-in", "b0", "b1", "e-out")],
        "hops": [{"from": "b0", "to": "b1"}],
        "end_to_end": {"from": "e-in", "to": "e-out"},
    }
    events = [
        Event("e-in", 1, 10, "gt", "x"),
        Event("b0", 1, 1000, "c", "x"),
        Event("b1", 1, 1100, "c", "x"),
        Event("e-out", 1, 300, "gt", "x"),
    ]
    (row,) = build(events, chain, {"gt": unaligned("c", "gt")}, "c").rows
    assert row["status"] == "complete"
    assert row["sum_ns"] == 100
    assert row["residual_ns"] is None
    assert "end_to_end_ns" not in row
    assert row["unaligned"] == ["e-in", "e-out"]
    check(row, "ledger", ROW, "row")
