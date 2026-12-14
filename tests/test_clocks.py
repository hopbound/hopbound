# SPDX-License-Identifier: Apache-2.0
# Copyright 2026 Lei Zhou
"""Clock mapping: identity, paired-event fit and its stated error, refusals, rounding."""

from __future__ import annotations

import math
from fractions import Fraction

import pytest
from hypothesis import given, settings
from hypothesis import strategies as st

from hopbound.instrument.clocks import ClockError, Pair, calibrate, fit, identity, unaligned
from hopbound.instrument.decode import read_pairs
from instrument_support import DATA, KNOWN


def test_identity_maps_to_itself_with_no_error() -> None:
    clock = identity("host-mono")
    assert clock.map(2**62 + 7) == 2**62 + 7
    assert clock.entry() == {
        "pair": ["host-mono", "host-mono"],
        "method": "identity",
        "offset_ns": 0.0,
        "drift_ppm": 0.0,
        "error_ns": 0.0,
        "window": None,
        "n": 0,
    }


def test_unaligned_refuses_to_map() -> None:
    with pytest.raises(ClockError, match="unaligned"):
        unaligned("host-mono", "gt").map(5)


def test_fewer_than_three_pairs_refused() -> None:
    with pytest.raises(ClockError, match="2 pairs; at least 3"):
        fit([Pair(0, 0, 2), Pair(10, 10, 12)], "host-mono", "gt")


def test_one_distinct_stamp_refused() -> None:
    with pytest.raises(ClockError, match="no slope"):
        fit([Pair(0, 5, 2), Pair(10, 5, 12), Pair(20, 5, 22)], "host-mono", "gt")


def test_known_offset_and_drift_recovered_exactly_without_delay() -> None:
    # true: ref = other * (1 + 100 ppm) + 5_000_000; zero round trip, so the fit is exact
    pairs = [Pair(5_000_000, 0, 5_000_000), Pair(15_001_000, 10_000_000, 15_001_000)]
    pairs.append(Pair(25_002_000, 20_000_000, 25_002_000))
    clock = fit(pairs, "host-mono", "gt")
    entry = clock.entry()
    assert entry["offset_ns"] == 5_000_000.0
    assert entry["drift_ppm"] == pytest.approx(100.0, abs=1e-9)
    assert clock.slope == Fraction(10001, 10000)
    assert entry["error_ns"] == 0.5  # no round trip, no residual: only the rounding
    assert clock.map(10_000_000) == 15_001_000
    assert entry["window"] == {"start_ns": 5_000_000, "end_ns": 25_002_000}
    assert entry["n"] == 3


def test_known_offset_and_drift_recovered_within_error_with_delays() -> None:
    # true: ref = other + 1_000_000; round trips 4, 2 and 6 ns, asymmetric
    pairs = [Pair(999_999, 0, 1_000_003), Pair(1_000_999, 1000, 1_001_001)]
    pairs.append(Pair(1_001_995, 2000, 1_002_001))
    clock = fit(pairs, "host-mono", "gt")
    for other in range(0, 2001, 250):
        assert abs(clock.map(other) - (other + 1_000_000)) <= clock.error
    # half the largest round trip 3, plus the largest residual, plus 0.5
    assert clock.error >= Fraction(7, 2)


def test_mapping_never_used_outside_its_span() -> None:
    clock = fit(read_pairs(DATA / "pairs-gt.jsonl")["pre"], "host-mono", "gt")
    assert clock.map(2000) == 1_002_000
    with pytest.raises(ClockError, match="outside the span"):
        clock.map(2001)


def test_pre_post_agree_uses_joint_fit() -> None:
    phases = read_pairs(DATA / "pairs-gt.jsonl")
    cal = calibrate(phases["pre"], phases["post"], "host-mono", "gt", 1_050_000)
    assert cal.agree is True
    assert cal.used.method == "paired-event"
    assert cal.used.n == 6
    assert cal.used.span == (0, 102_000)
    assert cal.used.map(50_000) == 1_050_000
    assert cal.used.error == Fraction(3, 2)  # half round trip 1, residual 0, rounding 0.5


def test_pre_post_disagree_is_unaligned() -> None:
    pre = [Pair(999, 0, 1001), Pair(1999, 1000, 2001), Pair(2999, 2000, 3001)]
    post = [Pair(1_100_999, 100_000, 1_101_001), Pair(1_101_999, 101_000, 1_102_001)]
    post.append(Pair(1_102_999, 102_000, 1_103_001))
    cal = calibrate(pre, post, "host-mono", "gt", 50_000)
    assert cal.agree is False
    assert cal.used.method == "unaligned"


def test_half_nanosecond_rounds_once_to_nearest_even() -> None:
    clock = fit(read_pairs(KNOWN / "half-ns-pairs.jsonl")["pre"], "host-mono", "gt")
    assert clock.slope == 1
    assert clock.offset == Fraction(1, 2)  # every true value is a half nanosecond
    assert clock.map(20) == 20  # 20.5 -> 20 (ties to even)
    assert clock.map(21) == 22  # 21.5 -> 22
    assert clock.map(25) == 26  # 25.5 -> 26
    # half the largest round trip (1/2) + largest residual (0) + the rounding (1/2)
    assert clock.error == 1
    assert clock.entry()["error_ns"] == 1.0


def _true(other: int, drift_ppb: int, offset: int) -> Fraction:
    return other * (1 + Fraction(drift_ppb, 10**9)) + offset


@st.composite
def exchanges(draw: st.DrawFn) -> tuple[list[Pair], int, int, list[int]]:
    offset = draw(st.integers(-10 * 10**9, 10 * 10**9))
    drift_ppb = draw(st.integers(-200_000, 200_000))
    start = draw(st.integers(0, 10**12))
    gaps = draw(st.lists(st.integers(1, 10**9), min_size=2, max_size=199))
    max_delay = draw(st.integers(0, 10**6))
    others = [start]
    for gap in gaps:
        others.append(others[-1] + gap)
    pairs = []
    for other in others:
        true = _true(other, drift_ppb, offset)
        before = draw(st.integers(0, max_delay))
        after = draw(st.integers(0, max_delay))
        pairs.append(Pair(math.floor(true) - before, other, math.ceil(true) + after))
    queries = draw(st.lists(st.integers(others[0], others[-1]), max_size=20))
    return pairs, drift_ppb, offset, [*others, *queries]


@settings(max_examples=500, deadline=None)
@given(exchanges())
def test_stated_error_bounds_true_error(case: tuple[list[Pair], int, int, list[int]]) -> None:
    pairs, drift_ppb, offset, points = case
    assert 3 <= len(pairs) <= 200
    clock = fit(pairs, "ref", "other")
    stated = Fraction(clock.entry()["error_ns"])
    assert stated >= clock.error
    for other in points:
        error = abs(clock.map(other) - _true(other, drift_ppb, offset))
        assert error <= clock.error


def test_error_bound_with_two_hundred_pairs_at_the_limits() -> None:
    offset, drift_ppb = -10 * 10**9, 200_000
    pairs = []
    for i in range(200):
        other = 10**11 + i * 7_919_001
        true = _true(other, drift_ppb, offset)
        before, after = (10**6, 0) if i % 3 else (0, 10**6)
        pairs.append(Pair(math.floor(true) - before, other, math.ceil(true) + after))
    clock = fit(pairs, "ref", "other")
    for other in [p.t_other for p in pairs] + [10**11 + 3, 10**11 + 199 * 7_919_001 - 1]:
        assert abs(clock.map(other) - _true(other, drift_ppb, offset)) <= clock.error
