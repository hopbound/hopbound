# SPDX-License-Identifier: Apache-2.0
# Copyright 2026 Lei Zhou
"""Clock mapping: identity, paired-event fit and its stated error, the agreement rule, refusals,
rounding, and the ``clocks.json`` record of a mapping.

Readings follow the truncation model: a clock of resolution ``r`` reads ``floor(t / r) * r``.
"""

from __future__ import annotations

import math
from fractions import Fraction

import pytest
from hypothesis import assume, given, settings
from hypothesis import strategies as st

from hopbound.instrument.clocks import (
    ClockError,
    Pair,
    agree,
    calibrate,
    ceil_float,
    fit,
    identity,
    unaligned,
)
from hopbound.instrument.decode import read_pairs
from instrument_support import DATA, KNOWN


def _floor(value: Fraction, step: int) -> int:
    return math.floor(value / step) * step


def test_identity_maps_to_itself_with_no_error() -> None:
    clock = identity("host-mono", res_ref=1)
    assert clock.map(2**62 + 7) == 2**62 + 7
    assert clock.entry() == {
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
    }


def test_unaligned_refuses_to_map_and_records_no_mapping() -> None:
    clock = unaligned("host-mono", "gt")
    with pytest.raises(ClockError, match="unaligned"):
        clock.map(5)
    entry = clock.entry()
    assert entry["method"] == "unaligned"
    assert [entry[k] for k in ("t_other0", "t_ref0", "slope", "drift_ppm", "error_ns")] == [
        None
    ] * 5


def test_fewer_than_three_pairs_refused_as_too_few_pairs() -> None:
    with pytest.raises(ClockError, match="too few pairs"):
        fit([Pair(0, 0, 2), Pair(10, 10, 12)], "host-mono", "gt")


def test_one_distinct_stamp_refused() -> None:
    with pytest.raises(ClockError, match="no slope"):
        fit([Pair(0, 5, 2), Pair(10, 5, 12), Pair(20, 5, 22)], "host-mono", "gt")


def test_exact_fit_without_delay_or_resolution() -> None:
    # true: ref = other * (1 + 100 ppm) + 5_000_000; zero round trip, so the fit is exact
    pairs = [Pair(5_000_000, 0, 5_000_000), Pair(15_001_000, 10_000_000, 15_001_000)]
    pairs.append(Pair(25_002_000, 20_000_000, 25_002_000))
    clock = fit(pairs, "host-mono", "gt")
    assert clock.slope == Fraction(10001, 10000)
    assert clock.error == Fraction(1, 2)  # ceil(0) + the rounding
    assert clock.map(10_000_000) == 15_001_000
    entry = clock.entry()
    assert entry["t_other0"] == 10_000_000  # centre of the span on the other clock
    assert entry["t_ref0"] == 15_001_000
    assert entry["slope"] == "10001/10000"
    assert entry["drift_ppm"] == pytest.approx(100.0, abs=1e-9)
    assert entry["error_ns"] == 0.5
    assert entry["window"] == {"start_ns": 5_000_000, "end_ns": 25_002_000}
    assert entry["n"] == 3


def test_error_formula_with_round_trip_residual_and_resolution() -> None:
    # ref = other + 1_000_000; round trips 4, 2 and 6 ns; resolutions ref 3, other 7
    pairs = [Pair(999_999, 0, 1_000_003), Pair(1_000_999, 1000, 1_001_001)]
    pairs.append(Pair(1_001_995, 2000, 1_002_001))
    clock = fit(pairs, "host-mono", "gt", res_ref=3, res_other=7)
    mids = [Fraction(p.t_ref_send + p.t_ref_recv, 2) for p in pairs]
    residual = max(abs(m - clock.exact(p.t_other)) for m, p in zip(mids, pairs, strict=True))
    expected = math.ceil(3 + residual + 7 * clock.slope + 3) + Fraction(1, 2)
    assert clock.error == expected
    assert clock.entry()["resolution_ns"] == {"ref": 3, "other": 7}


def test_resolution_of_the_other_clock_is_in_the_bound() -> None:
    # an other clock of 1 us resolution, pairs taken just after a tick, 2 ns
    # round trips; an event late in a tick is read at the tick
    pairs = [Pair(k * 10**6 - 1, k * 10**6, k * 10**6 + 1) for k in range(1, 4)]
    clock = fit(pairs, "ref", "coarse", res_ref=1, res_other=1000)
    true_event = 2 * 10**6 + 999
    reading = _floor(Fraction(true_event), 1000)
    assert abs(clock.map(reading) - true_event) == 999
    assert clock.error >= 999


def test_entry_records_the_offset_at_the_span_centre_exactly() -> None:
    # a realtime-like other clock (epoch near 1.7e18 ns): the record names the span's centre
    # and its mapped reference time as integers and the slope as an exact rational
    pairs = [
        Pair(1_000 + i * 10**9, 1_700_000_000_000_000_123 + i * 10**9, 1_002 + i * 10**9)
        for i in range(3)
    ]
    clock = fit(pairs, "ref", "rt")
    entry = clock.entry()
    assert entry["t_other0"] == 1_700_000_001_000_000_123
    assert type(entry["t_ref0"]) is int
    assert entry["t_ref0"] == clock.map(entry["t_other0"]) == 1_000_001_001
    assert entry["slope"] == "1/1"
    assert "offset_ns" not in entry


def test_mapping_never_used_outside_its_span() -> None:
    clock = fit(read_pairs(DATA / "pairs-gt.jsonl")["pre"], "host-mono", "gt")
    assert clock.map(2000) == 1_002_000
    with pytest.raises(ClockError, match="outside the span"):
        clock.map(2001)


def test_half_nanosecond_rounds_once_to_nearest_even() -> None:
    clock = fit(read_pairs(KNOWN / "half-ns-pairs.jsonl")["pre"], "host-mono", "gt")
    assert clock.slope == 1
    assert clock.offset == Fraction(1, 2)  # every true value is a half nanosecond
    assert clock.map(20) == 20  # 20.5 -> 20 (ties to even)
    assert clock.map(21) == 22  # 21.5 -> 22
    assert clock.map(25) == 26  # 25.5 -> 26
    # ceil(half the largest round trip 1/2 + residual 0) = 1, plus the rounding 1/2
    assert clock.error == Fraction(3, 2)
    assert clock.entry()["error_ns"] == 1.5


# Agreement of the pre and post phases


def _phase(base: int, step: int, shift: int = 0) -> list[Pair]:
    return [
        Pair(base + i * step + shift - 1, base + i * step, base + i * step + shift + 1)
        for i in range(3)
    ]


def test_pre_post_agree_uses_joint_fit() -> None:
    phases = read_pairs(DATA / "pairs-gt.jsonl")
    cal = calibrate(phases["pre"], phases["post"], "host-mono", "gt", res_ref=1, res_other=1)
    assert cal.agree is True
    assert cal.reason is None
    assert cal.used.method == "paired-event"
    assert cal.used.n == 6
    assert cal.used.span == (0, 102_000)
    assert cal.used.map(50_000) == 1_050_000
    assert cal.used.error == Fraction(7, 2)  # ceil(1 + 0 + 1 + 1) + 1/2


def test_agreement_linear_clock_with_asymmetric_round_trips_agrees() -> None:
    # an exactly linear clock (50 ppm), phases of 3 pairs over 1 ms, 10 s
    # apart, round trips of 10 us made asymmetric; one line passes through every interval
    drift, offset = Fraction(50, 10**6), 123_456_789

    def pair(other: int, before: int, after: int) -> Pair:
        true = other * (1 + drift) + offset
        return Pair(math.floor(true) - before, other, math.ceil(true) + after)

    def phase(base: int) -> list[Pair]:
        return [
            pair(base, 10_000, 0),
            pair(base + 500_000, 5_000, 5_000),
            pair(base + 1_000_000, 0, 10_000),
        ]

    cal = calibrate(phase(10**9), phase(11 * 10**9), "ref", "o")
    assert cal.agree is True
    assert cal.used.method == "paired-event"


def test_agreement_different_drifts_meeting_at_the_midpoint_disagree() -> None:
    # pre: ref = other (1 s phase); post: 50 ppm faster, crossing the pre line at the window
    # midpoint 5.5e9. Each phase pins its own slope to a few ppb: no one line serves both.
    pre = [Pair(o - 1, o, o + 1) for o in (0, 500_000_000, 1_000_000_000)]
    post = []
    for o in (10_000_000_000, 10_500_000_000, 11_000_000_000):
        ref = 5_500_000_000 + (o - 5_500_000_000) * (10**6 + 50) // 10**6
        post.append(Pair(ref - 1, o, ref + 1))
    cal = calibrate(pre, post, "ref", "o")
    assert cal.agree is False
    assert cal.reason == "pre and post fits disagree"
    assert cal.used.method == "unaligned"


@pytest.mark.parametrize(("step", "agrees"), [(0, True), (100, True), (101, False), (1000, False)])
def test_agreement_step_between_phases_no_resolution(step: int, agrees: bool) -> None:
    # pre at other 0, 1000, 2000 and post at 100000, 101000, 102000, every pair [o-1, o+1],
    # post shifted by `step`. By hand: a line exists iff (step-2)/98000 <= (step+2)/102000,
    # i.e. step <= 100.
    cal = calibrate(_phase(0, 1000), _phase(100_000, 1000, step), "ref", "o")
    assert cal.agree is agrees


@pytest.mark.parametrize(("step", "agrees"), [(300, True), (301, False), (1000, False)])
def test_agreement_step_between_phases_with_resolution(step: int, agrees: bool) -> None:
    # as above with resolution 1 ns on both clocks: every interval widens by res_ref + res_other
    # x slope. By hand: (step-6)/98002 <= (step+6)/101998, i.e. step <= 300.
    cal = calibrate(
        _phase(0, 1000), _phase(100_000, 1000, step), "ref", "o", res_ref=1, res_other=1
    )
    assert cal.agree is agrees


def test_a_phase_with_two_pairs_gives_too_few_pairs() -> None:
    phases = read_pairs(DATA / "pairs-gt.jsonl")
    cal = calibrate(phases["pre"], phases["post"][:2], "host-mono", "gt")
    assert cal.agree is False
    assert cal.reason == "too few pairs"
    assert cal.used.method == "unaligned"


# Known offset, drift, delays and resolution


def _true(other: Fraction | int, drift_ppb: int, offset: int) -> Fraction:
    return other * (1 + Fraction(drift_ppb, 10**9)) + offset


def _pairs(
    others: list[int],
    drift_ppb: int,
    offset: int,
    delays: list[tuple[int, int]],
    res: tuple[int, int],
) -> list[Pair]:
    res_ref, res_other = res
    pairs = []
    for other, (before, after) in zip(others, delays, strict=True):
        true = _true(other, drift_ppb, offset)
        pairs.append(
            Pair(
                _floor(true - before, res_ref),
                _floor(Fraction(other), res_other),
                _floor(true + after, res_ref),
            )
        )
    return pairs


def test_known_offset_and_drift_with_delays_and_resolution() -> None:
    offset, drift_ppb, res = 5_000_000, 100_000, (3, 1000)
    others = [i * 50_000_123 for i in range(12)]
    delays = [(i * 7 % 40, i * 13 % 50) for i in range(12)]
    clock = fit(
        _pairs(others, drift_ppb, offset, delays, res), "ref", "o", res_ref=3, res_other=1000
    )
    for other in range(0, others[-1] + 1, 1_000_003):
        reading = _floor(Fraction(other), res[1])
        assert abs(clock.map(reading) - _true(other, drift_ppb, offset)) <= clock.error
    assert clock.span is not None
    span = clock.span[1] - clock.span[0]
    assert abs(clock.slope - (1 + Fraction(drift_ppb, 10**9))) <= 2 * clock.error / span


# The stated error bounds the true error


@st.composite
def exchanges(
    draw: st.DrawFn,
) -> tuple[list[int], int, int, list[tuple[int, int]], tuple[int, int], list[int]]:
    offset = draw(st.integers(-10 * 10**9, 10 * 10**9))
    drift_ppb = draw(st.integers(-200_000, 200_000))
    res = (draw(st.integers(1, 10_000)), draw(st.integers(1, 10_000)))
    start = draw(st.integers(0, 10**12))
    gaps = draw(st.lists(st.integers(1, 10**9), min_size=2, max_size=199))
    max_delay = draw(st.integers(0, 10**6))
    others = [start]
    for gap in gaps:
        others.append(others[-1] + gap)
    delays = [(draw(st.integers(0, max_delay)), draw(st.integers(0, max_delay))) for _ in others]
    queries = draw(st.lists(st.integers(others[0], others[-1]), max_size=20))
    return others, drift_ppb, offset, delays, res, [*others, *queries]


@settings(max_examples=500, deadline=None)
@given(exchanges())
def test_stated_error_bounds_true_error(
    case: tuple[list[int], int, int, list[tuple[int, int]], tuple[int, int], list[int]],
) -> None:
    others, drift_ppb, offset, delays, res, points = case
    pairs = _pairs(others, drift_ppb, offset, delays, res)
    assume(len({p.t_other for p in pairs}) >= 2)
    assert 3 <= len(pairs) <= 200
    clock = fit(pairs, "ref", "other", res_ref=res[0], res_other=res[1])
    assert Fraction(clock.entry()["error_ns"]) >= clock.error
    for other in points:
        reading = _floor(Fraction(other), res[1])
        assert abs(clock.map(reading) - _true(other, drift_ppb, offset)) <= clock.error


@st.composite
def phased(
    draw: st.DrawFn,
) -> tuple[list[int], list[int], int, int, list[tuple[int, int]], tuple[int, int], list[int]]:
    offset = draw(st.integers(-10 * 10**9, 10 * 10**9))
    drift_ppb = draw(st.integers(-200_000, 200_000))
    res = (draw(st.integers(1, 10_000)), draw(st.integers(1, 10_000)))
    start = draw(st.integers(0, 10**12))
    n_pre, n_post = draw(st.integers(3, 100)), draw(st.integers(3, 100))
    step = draw(st.integers(20_001, 10**8))
    window = draw(st.integers(10**6, 10**10))
    pre = [start + i * step for i in range(n_pre)]
    post = [pre[-1] + window + i * step for i in range(n_post)]
    max_delay = draw(st.integers(0, 10**4))
    delays = [
        (draw(st.integers(0, max_delay)), draw(st.integers(0, max_delay)))
        for _ in range(n_pre + n_post)
    ]
    queries = draw(st.lists(st.integers(pre[-1], post[0]), min_size=1, max_size=20))
    return pre, post, drift_ppb, offset, delays, res, queries


@settings(max_examples=500, deadline=None)
@given(phased())
def test_phases_from_one_true_line_agree_and_bound_the_window(
    case: tuple[list[int], list[int], int, int, list[tuple[int, int]], tuple[int, int], list[int]],
) -> None:
    pre, post, drift_ppb, offset, delays, res, window_points = case
    pairs = _pairs([*pre, *post], drift_ppb, offset, delays, res)
    cal = calibrate(
        pairs[: len(pre)], pairs[len(pre) :], "ref", "o", res_ref=res[0], res_other=res[1]
    )
    assert cal.agree is True
    for other in window_points:
        reading = _floor(Fraction(other), res[1])
        assert abs(cal.used.map(reading) - _true(other, drift_ppb, offset)) <= cal.used.error


def test_two_pairs_at_one_stamp_with_disjoint_intervals_admit_no_line() -> None:
    assert agree([Pair(0, 5, 1), Pair(10, 5, 11), Pair(20, 6, 21)]) is False


def test_a_phase_that_cannot_be_fitted_gives_its_reason() -> None:
    one_stamp = [Pair(0, 5, 2), Pair(10, 5, 12), Pair(20, 5, 22)]
    cal = calibrate(one_stamp, _phase(100_000, 1000), "ref", "o")
    assert cal.used.method == "unaligned"
    assert cal.reason == "o: all pairs share one stamp; no slope"


def test_calibrate_refuses_an_unknown_argument() -> None:
    with pytest.raises(TypeError, match="res_others"):
        calibrate(_phase(0, 1000), _phase(100_000, 1000), "ref", "o", res_others=1)


def test_a_stated_error_is_never_rounded_down_on_its_way_to_a_float() -> None:
    # every stated error is a whole number plus 1/2, exact as a float up to 2**52; beyond that a
    # float would round it down, and the record must round up instead
    value = Fraction(2**53 + 1)
    assert Fraction(float(value)) < value
    assert Fraction(ceil_float(value)) >= value
    assert ceil_float(Fraction(7, 2)) == 3.5
