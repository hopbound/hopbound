# SPDX-License-Identifier: Apache-2.0
# Copyright 2026 Lei Zhou
"""Clock mapping: identity, paired-event, unaligned.

Paired-event: from N >= 3 exchanges ``(t_ref_send, t_other, t_ref_recv)``, the midpoint
``(send + recv) / 2`` is fitted by least squares as ``mid = t_other * slope + offset``
(``slope = 1 + drift``). The fit is exact (rational arithmetic); a mapped time is rounded once to
the nearest ns (ties to even). ``error_ns`` = half the largest round trip + the largest absolute
fit residual + 0.5 ns for that rounding. Inside the span of its pairs this bounds the true error
(the true relation is linear; the difference of two lines peaks at the span's ends, where it is
bounded by residual + half round trip). A mapping is never used outside that span.
"""

from __future__ import annotations

import math
from collections.abc import Sequence
from dataclasses import dataclass
from fractions import Fraction
from typing import Any

MIN_PAIRS = 3
HALF = Fraction(1, 2)
PPM = 1_000_000


class ClockError(Exception):
    """A mapping that cannot be made or used."""


@dataclass(frozen=True)
class Pair:
    """One paired-event exchange: reference send, other-clock stamp, reference receive."""

    t_ref_send: int
    t_other: int
    t_ref_recv: int


@dataclass(frozen=True)
class ClockMap:
    """How one clock maps to the reference clock."""

    ref: str
    other: str
    method: str  # identity | paired-event | unaligned
    slope: Fraction = Fraction(1)
    offset: Fraction = Fraction(0)
    error: Fraction = Fraction(0)
    span: tuple[int, int] | None = None  # t_other range of the pairs
    ref_span: tuple[int, int] | None = None  # reference-clock range of the pairs
    n: int = 0

    @property
    def aligned(self) -> bool:
        """True for identity and paired-event mappings."""
        return self.method != "unaligned"

    def exact(self, t_other: int) -> Fraction:
        """The fitted reference time, before rounding."""
        return self.slope * t_other + self.offset

    def map(self, t_other: int) -> int:
        """Reference time of an other-clock stamp, rounded once (ties to even)."""
        if self.method == "identity":
            return t_other
        if self.method != "paired-event":
            raise ClockError(f"{self.other} is unaligned to {self.ref}")
        if self.span is None or not self.span[0] <= t_other <= self.span[1]:
            raise ClockError(
                f"{self.other} time {t_other} is outside the span of its pairs {self.span}"
            )
        return round(self.exact(t_other))

    def entry(self) -> dict[str, Any]:
        """The ``clocks.json`` entry; ``error_ns`` rounded up, never down."""
        window = (
            {"start_ns": self.ref_span[0], "end_ns": self.ref_span[1]}
            if self.ref_span is not None
            else None
        )
        return {
            "pair": [self.ref, self.other],
            "method": self.method,
            "offset_ns": float(self.offset),
            "drift_ppm": float((self.slope - 1) * PPM),
            "error_ns": ceil_float(self.error),
            "window": window,
            "n": self.n,
        }


def ceil_float(value: Fraction) -> float:
    """The smallest float not below ``value`` (a bound stays a bound)."""
    approx = float(value)
    return approx if Fraction(approx) >= value else math.nextafter(approx, math.inf)


def identity(ref: str, other: str | None = None) -> ClockMap:
    """A clock read on the reference clock itself."""
    return ClockMap(ref, other or ref, "identity")


def unaligned(ref: str, other: str) -> ClockMap:
    """No mapping: intervals are reported only within that clock."""
    return ClockMap(ref, other, "unaligned")


def fit(pairs: Sequence[Pair], ref: str, other: str) -> ClockMap:
    """Least-squares paired-event fit; refused with fewer than three pairs or one distinct stamp."""
    if len(pairs) < MIN_PAIRS:
        raise ClockError(f"{other}: {len(pairs)} pairs; at least {MIN_PAIRS} needed")
    if any(p.t_ref_recv < p.t_ref_send for p in pairs):
        raise ClockError(f"{other}: a pair receives before it sends")
    xs = [Fraction(p.t_other) for p in pairs]
    ys = [Fraction(p.t_ref_send + p.t_ref_recv, 2) for p in pairs]
    n = len(pairs)
    x_mean = sum(xs, Fraction(0)) / n
    y_mean = sum(ys, Fraction(0)) / n
    sxx = sum(((x - x_mean) ** 2 for x in xs), Fraction(0))
    if sxx == 0:
        raise ClockError(f"{other}: all pairs share one stamp; no slope")
    sxy = sum(((x - x_mean) * (y - y_mean) for x, y in zip(xs, ys, strict=True)), Fraction(0))
    slope = sxy / sxx
    offset = y_mean - slope * x_mean
    residual = max(abs(y - (slope * x + offset)) for x, y in zip(xs, ys, strict=True))
    half_round_trip = Fraction(max(p.t_ref_recv - p.t_ref_send for p in pairs), 2)
    return ClockMap(
        ref,
        other,
        "paired-event",
        slope,
        offset,
        half_round_trip + residual + HALF,
        (min(p.t_other for p in pairs), max(p.t_other for p in pairs)),
        (min(p.t_ref_send for p in pairs), max(p.t_ref_recv for p in pairs)),
        n,
    )


def agree(pre: ClockMap, post: ClockMap, at_ref: int) -> bool:
    """Pre and post fits agree when their predictions at the window midpoint differ by at most
    the sum of both errors. The midpoint is given on the reference clock and taken to the other
    clock through the pre fit."""
    if pre.slope == 0:
        return False
    at_other = (at_ref - pre.offset) / pre.slope
    gap = abs(pre.slope * at_other + pre.offset - (post.slope * at_other + post.offset))
    return gap <= pre.error + post.error


@dataclass(frozen=True)
class Calibrated:
    """The clock-pairing outcome for one clock: both phase fits, agreement and the mapping used."""

    pre: ClockMap
    post: ClockMap
    agree: bool
    used: ClockMap


def calibrate(
    pre_pairs: Sequence[Pair], post_pairs: Sequence[Pair], ref: str, other: str, mid_ref: int
) -> Calibrated:
    """Fit each phase; when they agree use the joint fit over both phases, else ``unaligned``."""
    try:
        pre = fit(pre_pairs, ref, other)
        post = fit(post_pairs, ref, other)
    except ClockError:
        none = unaligned(ref, other)
        return Calibrated(none, none, False, none)
    together = agree(pre, post, mid_ref)
    used = fit([*pre_pairs, *post_pairs], ref, other) if together else unaligned(ref, other)
    return Calibrated(pre, post, together, used)
