# SPDX-License-Identifier: Apache-2.0
# Copyright 2026 Lei Zhou
"""Clock mapping: identity, paired-event, unaligned.

Paired-event: from N >= 3 exchanges ``(t_ref_send, t_other, t_ref_recv)``, the midpoint
``(send + recv) / 2`` is fitted by least squares as ``mid = t_other * slope + offset``
(``slope = 1 + drift``). The fit is exact (rational arithmetic); a mapped time is rounded once to
the nearest ns (ties to even).

``error_ns`` = ceil(half the largest round trip + the largest absolute fit residual +
``res_other`` x slope + ``res_ref``) + 0.5 ns for the rounding. It bounds the true error of a
mapped time inside the span of the pairs, given that the relation between the clocks is linear
over the span, that each reading lies within its clock's resolution (a clock of resolution ``r``
reads ``floor(t / r) * r``) and that each ``t_other`` was taken between its send and receive.
A mapping is never used outside its span.

Agreement of the pre and post phases: true iff one straight line ``ref = a + b * t_other``
(``b >= 0``) passes through every pair's interval ``[t_ref_send - r, t_ref_recv + r]``,
``r = res_ref + res_other * b``, over both phases together. Decided exactly: eliminating ``a``
leaves one bound on ``b`` per ordered couple of pairs.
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
TOO_FEW = "too few pairs"
DISAGREE = "pre and post fits disagree"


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
    res_ref: int = 0
    res_other: int | None = 0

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
        """The ``clocks.json`` entry: the span's centre on the other clock and its mapped
        reference time (integers), the exact slope, and ``error_ns`` rounded up, never down.
        An unaligned clock has no mapping: those fields are null."""
        window = (
            {"start_ns": self.ref_span[0], "end_ns": self.ref_span[1]}
            if self.ref_span is not None
            else None
        )
        entry: dict[str, Any] = {
            "pair": [self.ref, self.other],
            "method": self.method,
            "t_other0": None,
            "t_ref0": None,
            "slope": None,
            "drift_ppm": None,
            "error_ns": None,
            "resolution_ns": {"ref": self.res_ref, "other": self.res_other},
            "window": window,
            "n": self.n,
        }
        if self.method == "identity":
            entry.update(t_other0=0, t_ref0=0, slope="1/1", drift_ppm=0.0, error_ns=0)
        elif self.method == "paired-event" and self.span is not None:
            centre = (self.span[0] + self.span[1]) // 2
            entry.update(
                t_other0=centre,
                t_ref0=self.map(centre),
                slope=f"{self.slope.numerator}/{self.slope.denominator}",
                drift_ppm=float((self.slope - 1) * PPM),
                error_ns=ceil_float(self.error),
            )
        return entry


def ceil_float(value: Fraction) -> float:
    """The smallest float not below ``value`` (a bound stays a bound)."""
    approx = float(value)
    return approx if Fraction(approx) >= value else math.nextafter(approx, math.inf)


def identity(ref: str, other: str | None = None, *, res_ref: int = 0) -> ClockMap:
    """A clock read on the reference clock itself."""
    return ClockMap(ref, other or ref, "identity", res_ref=res_ref, res_other=res_ref)


def unaligned(ref: str, other: str, *, res_ref: int = 0, res_other: int | None = None) -> ClockMap:
    """No mapping: intervals are reported only within that clock."""
    return ClockMap(ref, other, "unaligned", res_ref=res_ref, res_other=res_other)


def fit(
    pairs: Sequence[Pair], ref: str, other: str, *, res_ref: int = 0, res_other: int = 0
) -> ClockMap:
    """Least-squares paired-event fit; refused with fewer than three pairs or one distinct stamp."""
    if len(pairs) < MIN_PAIRS:
        raise ClockError(f"{other}: {TOO_FEW} ({len(pairs)}; at least {MIN_PAIRS} needed)")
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
    bound = half_round_trip + residual + res_other * abs(slope) + res_ref
    return ClockMap(
        ref,
        other,
        "paired-event",
        slope,
        offset,
        math.ceil(bound) + HALF,
        (min(p.t_other for p in pairs), max(p.t_other for p in pairs)),
        (min(p.t_ref_send for p in pairs), max(p.t_ref_recv for p in pairs)),
        n,
        res_ref,
        res_other,
    )


def agree(pairs: Sequence[Pair], *, res_ref: int = 0, res_other: int = 0) -> bool:
    """True iff one line ``ref = a + b * t_other`` with ``b >= 0`` passes through every pair's
    interval widened by ``res_ref + res_other * b``. For a pair i giving a lower bound on ``a``
    and a pair j giving an upper bound, ``send_i - recv_j - 2 res_ref <= b (o_i - o_j +
    2 res_other)`` remains; the line exists iff the bounds on ``b`` overlap (exact)."""
    low = Fraction(0)
    high: Fraction | None = None
    for i in pairs:
        for j in pairs:
            c = i.t_ref_send - j.t_ref_recv - 2 * res_ref
            d = i.t_other - j.t_other + 2 * res_other
            if d > 0:
                low = max(low, Fraction(c, d))
            elif d < 0:
                bound = Fraction(c, d)
                high = bound if high is None else min(high, bound)
            elif c > 0:
                return False
    return high is None or low <= high


@dataclass(frozen=True)
class Calibrated:
    """The clock-pairing outcome for one clock: both phase fits, agreement, the mapping used,
    why it is unaligned, and the clock's own last pre and first post pairing stamps."""

    pre: ClockMap
    post: ClockMap
    agree: bool
    used: ClockMap
    reason: str | None = None
    bounds: tuple[int, int] | None = None


RESOLUTIONS = frozenset({"res_ref", "res_other"})


def calibrate(
    pre_pairs: Sequence[Pair],
    post_pairs: Sequence[Pair],
    ref: str,
    other: str,
    **resolution: int,
) -> Calibrated:
    """Fit each phase; when one line serves both, use the joint fit over both phases, else
    ``unaligned`` with the reason. ``resolution``: ``res_ref`` and ``res_other`` in ns (default
    0)."""
    unknown = sorted(set(resolution) - RESOLUTIONS)
    if unknown:
        raise TypeError(f"calibrate: unknown argument(s) {', '.join(unknown)}")
    res_ref, res_other = resolution.get("res_ref", 0), resolution.get("res_other", 0)
    none = unaligned(ref, other, res_ref=res_ref, res_other=res_other)
    bounds = (
        (max(p.t_other for p in pre_pairs), min(p.t_other for p in post_pairs))
        if pre_pairs and post_pairs
        else None
    )
    if len(pre_pairs) < MIN_PAIRS or len(post_pairs) < MIN_PAIRS:
        return Calibrated(none, none, False, none, TOO_FEW, bounds)
    resolution = {"res_ref": res_ref, "res_other": res_other}
    try:
        pre = fit(pre_pairs, ref, other, **resolution)
        post = fit(post_pairs, ref, other, **resolution)
    except ClockError as exc:
        return Calibrated(none, none, False, none, str(exc), bounds)
    pairs = [*pre_pairs, *post_pairs]
    if not agree(pairs, **resolution):
        return Calibrated(pre, post, False, none, DISAGREE, bounds)
    return Calibrated(pre, post, True, fit(pairs, ref, other, **resolution), None, bounds)
