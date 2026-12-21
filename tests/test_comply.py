# SPDX-License-Identifier: Apache-2.0
# Copyright 2026 Lei Zhou
"""Compliance on synthetic ledgers with known answers: every outcome, and the verdict's edges."""

from __future__ import annotations

from fractions import Fraction
from pathlib import Path
from typing import Any

import pytest
import yaml

from hopbound.instrument import comply as module
from hopbound.instrument.comply import (
    CaptureView,
    ContractError,
    comply,
    find_span,
    lines,
    load_contracts,
    statistic,
    write_compliance,
)
from hopbound.instrument.files import check

CHAIN: dict[str, Any] = {
    "boundaries": [{"id": b} for b in ("a", "b", "c")],
    "hops": [
        {"id": "first", "from": "a", "to": "b", "branch": "main"},
        {"id": "second", "from": "b", "to": "c", "branch": "main"},
    ],
}
THRESHOLD = 1000
HIGH = {"load": "cpu", "level": "high", "holds": True}


def contract(**changes: Any) -> dict[str, Any]:
    data = {
        "id": "k",
        "spans": ["a", "c"],
        "definition": "reaction_time",
        "status": "assumed",
        "source": "test",
        "objective": {"statistic": "max", "threshold": {"value": THRESHOLD, "unit": "ns"}},
        "conditions": [
            {"id": "idle", "aggressors": []},
            {"id": "busy", "aggressors": [{"id": "cpu", "level": "high"}]},
        ],
    }
    return {**data, **changes}


def contracts(tmp_path: Path, *items: dict[str, Any]) -> module.Contracts:
    path = tmp_path / "contracts.yaml"
    data = {"schema": "hopbound/contract/v0", "version": "3", "contracts": list(items)}
    path.write_text(yaml.safe_dump(data), encoding="utf-8")
    return load_contracts(path)


def row(item: int, first: int, second: int, error: float = 0) -> dict[str, Any]:
    return {
        "item": item,
        "branch": "main",
        "hops": [
            {"from": "a", "to": "b", "delta_ns": first, "error_ns": error},
            {"from": "b", "to": "c", "delta_ns": second, "error_ns": 0},
        ],
        "end_to_end_ns": first + second,
        "end_to_end_error_ns": error,
    }


def capture(
    *times: int, arm: str = "R0", condition: str | None = "idle", **more: Any
) -> CaptureView:
    error = more.pop("error", 0)
    rows = [row(i, t - 100, 100, error) for i, t in enumerate(times)]
    fields = {
        "arm": arm,
        "repetition": 1,
        "condition": condition,
        "positivity": (),
        "calibration": "ok",
        "reasons": (),
        "silent": (),
        "rows": rows,
    }
    return CaptureView(**{**fields, **more})


def one(
    tmp_path: Path, item: dict[str, Any], *views: CaptureView, at: str = "idle"
) -> dict[str, Any]:
    rows = comply(contracts(tmp_path, item), CHAIN, views)
    for r in rows:
        check(r, "record", Path("r"), "compliance_row")
    (found,) = [r for r in rows if r["condition"] == at]
    return found


def test_pass_and_its_numbers(tmp_path: Path) -> None:
    found = one(tmp_path, contract(), capture(400, 900, 700))
    assert found == {
        "contract": "k",
        "condition": "idle",
        "arms": ["R0"],
        "status": "assumed",
        "source": "test",
        "verdict": "pass",
        "n": 3,
        "missing": 0,
        "statistic": "max",
        "statistic_ns": 900,
        "threshold_ns": 1000,
        "error_ns": 0,
        "violations": 0,
        "worst_excess_ns": 0,
        "margin_ns": 100,
        "reasons": [],
    }


def test_fail_counts_violations_and_the_worst(tmp_path: Path) -> None:
    found = one(tmp_path, contract(), capture(400, 1200, 1001, 1000))
    assert (found["verdict"], found["violations"]) == ("fail", 2)
    assert (found["worst_excess_ns"], found["margin_ns"]) == (200, -200)


@pytest.mark.parametrize(
    ("value", "error", "verdict"),
    [
        (THRESHOLD - 7, 7, "pass"),  # threshold - error: the error cannot reach over
        (THRESHOLD - 6, 7, "incomplete"),
        (THRESHOLD, 0, "pass"),
        (THRESHOLD, 7, "incomplete"),
        (THRESHOLD + 7, 7, "incomplete"),  # threshold + error is not above it
        (THRESHOLD + 7 + 1, 7, "fail"),  # threshold + error + 1
        (THRESHOLD + 1, 0, "fail"),
        (THRESHOLD - 7, 7.25, "incomplete"),  # fractional errors are not rounded away
        (THRESHOLD + 8, 7.75, "fail"),
    ],
)
def test_error_aware_verdict(tmp_path: Path, value: int, error: float, verdict: str) -> None:
    found = one(tmp_path, contract(), capture(value, error=error))
    assert found["verdict"] == verdict
    assert found["error_ns"] == error
    assert (found["reasons"] == ["within measurement error"]) == (verdict == "incomplete")


def test_quantile_is_the_nearest_rank_and_equals_the_target_fraction(tmp_path: Path) -> None:
    objective = {"statistic": "quantile", "quantile": 0.99}
    assert statistic(range(1, 101), objective) == 99
    assert statistic(range(1, 102), objective) == 100
    over = {**contract()["objective"], **objective}
    for violations, verdict in ((2, "pass"), (3, "fail")):  # 2 of 200 is exactly 1 percent
        times = [500] * (200 - violations) + [2000] * violations
        found = one(tmp_path, contract(objective=over), capture(*times))
        assert (found["verdict"], found["violations"]) == (verdict, violations)


def test_mean_is_exact(tmp_path: Path) -> None:
    objective = {**contract()["objective"], "statistic": "mean"}
    assert statistic([1, 2], objective) == Fraction(3, 2)
    found = one(tmp_path, contract(objective=objective), capture(1000, 1000, 1001))
    assert (found["verdict"], found["statistic_ns"]) == ("fail", 1001)  # 1000 + 1/3


def test_uncovered_condition_is_incomplete(tmp_path: Path) -> None:
    found = one(tmp_path, contract(), capture(400), at="busy")
    assert (found["verdict"], found["reasons"]) == ("incomplete", ["condition not run"])


@pytest.mark.parametrize(
    ("evidence", "why"),
    [((), "no evidence"), (({**HIGH, "holds": False, "reason": "0.000 CPU used"},), "0.000 CPU")],
)
def test_silent_aggressor_is_incomplete(tmp_path: Path, evidence: Any, why: str) -> None:
    busy = capture(400, condition="busy", positivity=evidence)
    found = one(tmp_path, contract(), busy, at="busy")
    assert (found["verdict"], found["n"]) == ("incomplete", 0)
    assert "aggressor silent: cpu high in R0 r1" in found["reasons"][0]
    assert why in found["reasons"][0]


def test_a_silent_arm_is_left_out_whole_and_another_arm_still_covers(tmp_path: Path) -> None:
    views = (
        capture(400, condition="busy", positivity=(HIGH,)),
        capture(5000, condition="busy", repetition=2),  # same arm, no evidence: both left out
        capture(600, arm="R1", condition="busy", positivity=(HIGH,)),
    )
    found = one(tmp_path, contract(), *views, at="busy")
    assert (found["verdict"], found["n"], found["arms"]) == ("pass", 1, ["R1"])
    assert "aggressor silent" in found["reasons"][0]


def test_an_aggressor_the_condition_does_not_list_is_not_that_condition(tmp_path: Path) -> None:
    found = one(tmp_path, contract(), capture(400, positivity=(HIGH,)))
    assert found["verdict"] == "incomplete"
    assert found["reasons"] == ["R0 r1 ran cpu high, not in the condition"]


@pytest.mark.parametrize("condition", ["hot", None])
def test_undeclared_condition_is_outside(tmp_path: Path, condition: str | None) -> None:
    views = (capture(400), capture(9000, arm="R9", condition=condition))
    rows = comply(contracts(tmp_path, contract()), CHAIN, views)
    outside = [r for r in rows if r["verdict"] == "outside"]
    assert [(r["condition"], r["arms"]) for r in outside] == [(condition, ["R9"])]
    assert rows[0]["verdict"] == "pass"  # the foreign arm's items are in no other row


@pytest.mark.parametrize(
    ("more", "why"),
    [
        ({"calibration": "fail", "reasons": ("kernel changed",)}, "calibration fail: kernel"),
        ({"silent": ("p-c",)}, "probe p-c silent"),
    ],
)
def test_failed_check_comes_before_every_other_rule(
    tmp_path: Path, more: dict[str, Any], why: str
) -> None:
    found = one(tmp_path, contract(), capture(400), capture(5000, repetition=2, **more))
    assert found["verdict"] == "failed check"
    assert why in found["reasons"][0]


def test_degraded_calibration_alone_does_not_fail_the_check(tmp_path: Path) -> None:
    view = capture(400, calibration="degraded", reasons=("clock asserted at read",))
    assert one(tmp_path, contract(), view)["verdict"] == "pass"


def test_too_few_items(tmp_path: Path) -> None:
    found = one(tmp_path, contract(min_items=3), capture(5000, 5000))
    assert (found["verdict"], found["reasons"]) == ("incomplete", ["too few items: 2, needs 3"])
    empty = one(tmp_path, contract(), capture())
    assert (empty["verdict"], empty["reasons"]) == ("incomplete", ["too few items: 0"])


def test_missing_status_measures_and_gives_no_verdict(tmp_path: Path) -> None:
    item = contract(status="missing", objective={"statistic": "max"})
    found = one(tmp_path, item, capture(400, 5000))
    assert (found["verdict"], found["statistic_ns"], found["n"]) == ("no verdict", 5000, 2)
    assert "threshold_ns" not in found


def test_conflicting_status_gives_one_verdict_per_value(tmp_path: Path) -> None:
    values = [
        {"threshold": {"value": v, "unit": "ns"}, "source": s, "date": "2026-01-01"}
        for v, s in ((800, "A"), (1200, "B"))
    ]
    item = contract(status="conflicting", values=values)
    rows = comply(contracts(tmp_path, item), CHAIN, (capture(1000),))
    idle = [r for r in rows if r["condition"] == "idle"]
    assert [(r["source"], r["verdict"]) for r in idle] == [("A", "fail"), ("B", "pass")]


@pytest.mark.parametrize("status", ["agreed", "proposed", "derived"])
def test_the_status_label_is_copied(tmp_path: Path, status: str) -> None:
    found = one(tmp_path, contract(status=status), capture(400))
    assert (found["status"], found["verdict"]) == (status, "pass")


def test_retired_contracts_and_policies_have_no_row(tmp_path: Path) -> None:
    retired = contract(id="old", status="retired")
    policy = {k: contract()[k] for k in ("spans", "definition", "status", "source")}
    rows = comply(contracts(tmp_path, retired, {**policy, "id": "p"}), CHAIN, (capture(400),))
    assert rows == []


def test_hop_budgets_are_checked_on_the_hop(tmp_path: Path) -> None:
    budgets = [
        {"hop": "first", "threshold": {"value": 200, "unit": "ns"}},
        {"hop": "second", "threshold": {"value": 200, "unit": "ns"}},
    ]
    rows = comply(contracts(tmp_path, contract(hop_budgets=budgets)), CHAIN, (capture(400),))
    idle = [
        (r.get("hop"), r["verdict"], r["statistic_ns"]) for r in rows if r["condition"] == "idle"
    ]
    assert idle == [(None, "pass", 400), ("first", "fail", 300), ("second", "pass", 100)]


def test_items_without_a_boundary_are_counted_not_guessed(tmp_path: Path) -> None:
    view = capture(400, 500)
    broken = {"item": 9, "branch": "main", "hops": [], "missing": ["c"]}
    found = one(
        tmp_path, contract(), CaptureView(**{**view.__dict__, "rows": [*view.rows, broken]})
    )
    assert (found["n"], found["missing"]) == (2, 1)


def test_an_unaligned_hop_is_not_a_measurement() -> None:
    span = find_span(CHAIN, "a", "b")
    data = row(1, 300, 100)
    data["hops"][0]["unaligned"] = True
    assert module.measured(data, span) is None


def test_spans(tmp_path: Path) -> None:
    fork = {
        "boundaries": [{"id": b} for b in "abcd"],
        "hops": [
            {"from": "a", "to": "b"},
            {"from": "b", "to": "c", "branch": "left"},
            {"from": "b", "to": "d", "branch": "right"},
        ],
    }
    assert find_span(fork, "a", "d").branch == "right"
    assert find_span(fork, "a", "b").branch == "left"  # shared: counted on one branch only
    assert find_span(fork, "a", "b", "right").branch == "right"
    assert list(module.hop_ids(fork)) == ["a-b", "b-c", "b-d"]
    for args in (("c", "d"), ("b", "a"), ("a", "x"), ("a", "c", "right")):
        with pytest.raises(ContractError, match="no path from"):
            find_span(fork, *args)
    with pytest.raises(ContractError, match="no hop 'third'"):
        budgets = [{"hop": "third", "threshold": {"value": 1, "unit": "ns"}}]
        comply(contracts(tmp_path, contract(hop_budgets=budgets)), CHAIN, ())


def test_the_declared_end_to_end_pair_is_used() -> None:
    chain = {**CHAIN, "end_to_end": {"from": "a", "to": "c"}}
    assert find_span(chain, "a", "c").whole
    partial = find_span(chain, "b", "c")
    assert not partial.whole
    assert module.measured(row(1, 300, 100), partial) == (100, Fraction(0))


def test_compliance_file_and_printed_lines(tmp_path: Path) -> None:
    item = contract(hop_budgets=[{"hop": "first", "threshold": {"value": 9, "unit": "ns"}}])
    source = contracts(tmp_path, item)
    rows = comply(source, CHAIN, (capture(400), capture(1, condition=None)))
    text = write_compliance(source, rows, tmp_path).read_text(encoding="utf-8")
    assert '"version":"3"' in text
    printed = lines(rows)
    assert printed[0] == (
        "pass          k under idle: n 1, max 400 ns, margin 600 ns, violations 0, "
        "worst excess 0 ns"
    )
    assert printed[1].startswith("fail          k/first under idle")
    assert "(none declared)" in printed[-1]
