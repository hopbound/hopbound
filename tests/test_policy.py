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
    assert found["verdict"] == "pass"
    with pytest.raises(ContractError, match="no policy"):
        check_policy({"id": "p"}, [], {}, "host-mono")
