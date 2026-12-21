# SPDX-License-Identifier: Apache-2.0
# Copyright 2026 Lei Zhou
"""Policy check on recorded event files: pass, fail, incomplete; detection and reaction apart."""

from __future__ import annotations

from fractions import Fraction
from pathlib import Path
from typing import Any

import pytest

from hopbound.instrument.adapters import Event
from hopbound.instrument.clocks import ClockMap
from hopbound.instrument.comply import ContractError
from hopbound.instrument.files import load
from hopbound.method.policy import check_policy

DATA = Path(__file__).parent / "data" / "policy"
POLICY = {
    "fault": "b-fault",
    "detected": "b-detected",
    "reaction": "b-reaction",
    "ftti": {"value": 100, "unit": "us"},
}


def events(name: str) -> list[Event]:
    return [Event(**line) for line in load(DATA / f"{name}.jsonl", expect="events").lines]


def judged(name: str, **changes: Any) -> dict[str, Any]:
    policy = {k: v for k, v in {**POLICY, **changes}.items() if v is not None}
    return check_policy({"id": "p", "policy": policy}, events(name), {}, "host-mono")


def test_pass_reports_both_parts() -> None:
    found = judged("pass")
    assert found["verdict"] == "pass"
    assert found["ftti_ns"] == 100_000
    assert [(o["detection_ns"], o["reaction_ns"], o["total_ns"]) for o in found["occurrences"]] == [
        (30_000, 60_000, 90_000),
        (40_000, 60_000, 100_000),  # exactly the interval
    ]


def test_one_late_occurrence_fails() -> None:
    found = judged("fail")
    assert found["verdict"] == "fail"
    assert [o["within"] for o in found["occurrences"]] == [True, False]
    assert found["reasons"] == ["fault at 1000000 ns: 100001 ns, over the interval"]


def test_a_fault_without_a_reaction_fails() -> None:
    found = judged("no-reaction")
    assert (found["verdict"], found["reasons"]) == (
        "fail",
        ["fault at 1000000 ns: no reaction after it"],
    )


def test_no_fault_is_incomplete() -> None:
    found = judged("no-fault")
    assert (found["verdict"], found["reasons"]) == ("incomplete", ["no fault occurred"])


def test_without_a_detection_boundary_only_the_total_is_reported() -> None:
    (first, _) = judged("pass", detected=None)["occurrences"]
    assert first["total_ns"] == 90_000
    assert "detection_ns" not in first


def test_clocks_are_mapped_or_refused() -> None:
    late = [Event(e.boundary, e.item, e.t, "other", e.src) for e in events("pass")]
    contract = {"id": "p", "policy": POLICY}
    with pytest.raises(ContractError, match="is on clock other, not aligned"):
        check_policy(contract, late, {}, "host-mono")
    shifted = ClockMap("host-mono", "other", "paired-event", error=Fraction(7, 2), span=(0, 10**9))
    found = check_policy(contract, late, {"other": shifted}, "host-mono")
    assert found["occurrences"][0]["error_ns"] == 7
    assert found["verdict"] == "incomplete"  # the second takes exactly the interval, +/- 7 ns
    with pytest.raises(ContractError, match="no policy"):
        check_policy({"id": "p"}, [], {}, "host-mono")


# the clock error, each side of the boundary: 100_000 ns allowed, 7 ns stated (3.5 at each end)


def with_error(*totals: int | None, error: Fraction = Fraction(7, 2)) -> dict[str, Any]:
    """Faults 1 ms apart, each followed by its reaction (or, when None, by nothing)."""
    found: list[Event] = []
    for k, total in enumerate(totals):
        t = 1_000_000 * (k + 1)
        found.append(Event("b-fault", k, t, "other", "x"))
        if total is not None:
            found.append(Event("b-reaction", k, t + total, "other", "x"))
    clock = ClockMap("host-mono", "other", "paired-event", error=error, span=(0, 10**9))
    policy = {k: v for k, v in POLICY.items() if k != "detected"}
    return check_policy({"id": "p", "policy": policy}, found, {"other": clock}, "host-mono")


@pytest.mark.parametrize(
    ("total", "verdict"),
    [
        (99_993, "pass"),  # total + error exactly fits
        (99_994, "incomplete"),
        (100_000, "incomplete"),
        (100_007, "incomplete"),  # total - error still fits
        (100_008, "fail"),
    ],
)
def test_the_error_decides_only_what_it_cannot_change(total: int, verdict: str) -> None:
    found = with_error(total)
    (occurrence,) = found["occurrences"]
    assert (found["verdict"], occurrence["verdict"]) == (verdict, verdict)
    assert occurrence["within"] is (verdict == "pass")
    why = {"pass": [], "incomplete": ["within measurement error"], "fail": ["over the interval"]}
    said = [f"fault at 1000000 ns: {total} ns, {reason}" for reason in why[verdict]]
    assert found["reasons"] == said


def test_a_fraction_of_a_nanosecond_of_error_is_not_rounded_away() -> None:
    assert with_error(99_999, error=Fraction(1, 2))["verdict"] == "pass"
    assert with_error(99_999, error=Fraction(501, 1000))["verdict"] == "incomplete"
    assert with_error(100_001, error=Fraction(1, 4))["verdict"] == "fail"
    assert with_error(100_001, error=Fraction(1, 2))["verdict"] == "incomplete"


@pytest.mark.parametrize(
    ("totals", "verdict"),
    [
        ((99_000, 100_000), "incomplete"),
        ((100_000, 100_008), "fail"),
        ((100_008, 100_000, 99_000), "fail"),
        ((100_000, None), "fail"),  # no reaction after the last fault
    ],
)
def test_one_failure_fails_else_one_undecided_leaves_it_open(
    totals: tuple[int | None, ...], verdict: str
) -> None:
    assert with_error(*totals)["verdict"] == verdict
