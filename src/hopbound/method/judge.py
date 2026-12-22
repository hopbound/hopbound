# SPDX-License-Identifier: Apache-2.0
# Copyright 2026 Lei Zhou
"""Judging the ``expect`` items of a presence check on the decoded events of one capture.

Times are compared on the profile's reference clock. An event on another clock is mapped, and the
mapping's error is allowed for when asked whether it came after its step. An event on a clock that
is not aligned cannot be compared, so an item that needs its time fails and says why. What a time
means depends on the event's timing class:

* ``event`` and ``mapped``: ``t``.
* ``sampled``: the event lies in (``t_lo``, ``t``]. One whose bracket straddles the moment the next
  step was sent counts as in time.
* ``upper-bound``: the event is no later than the read ``t``. Only the read is compared: an item met
  by it does not show that the event followed the action.
* ``order``: no time is claimed, so such an event never meets an item that compares times.

A clock whose mapping is off by more than a quarter of the shortest time an item must tell apart
(between two steps, or the time it allows) judges nothing: the item fails and names the clock.

Silence counts only at a probe whose source is shown alive all through the window. A region of a
display counts only in a grab that can be read.

A judge uses what the actions returned (which steps were sent, and when) and what the probes saw. It
never takes a profile's declaration as evidence.
"""

from __future__ import annotations

from collections.abc import Callable, Mapping, Sequence
from dataclasses import dataclass, field
from itertools import pairwise
from types import MappingProxyType
from typing import Any

from hopbound.instrument.clocks import ClockError, ClockMap
from hopbound.instrument.decode import Decoded
from hopbound.instrument.events import Event

SAMPLED, ORDER = "sampled", "order"
UNKNOWN, ON = "unknown", "on"
OBSCURED = "display obscured or unreadable"
UP = "up"
NS_PER_S, NS_PER_MS = 1_000_000_000, 1_000_000
FINER = 4  # a clock's error may be at most this fraction of the shortest time to tell apart


@dataclass(frozen=True)
class Action:
    """One fixture action of a check: when it ran, on the reference clock, and what it returned."""

    verb: str
    args: tuple[str, ...]
    id: str
    start: int
    end: int
    ok: bool
    data: Mapping[str, Any] = field(default_factory=dict)


@dataclass(frozen=True)
class Step:
    """One step a ``stimulate`` action says it sent."""

    signal: str
    value: int
    t: int


@dataclass(frozen=True)
class Placed:
    """An event on the reference clock: its time, the lower end of its bracket (``sampled``) and
    the error of its clock's mapping. ``t`` is None when its time cannot be compared."""

    probe: str
    event: Event
    t: int | None
    lo: int | None = None
    error: int = 0

    def as_json(self) -> dict[str, Any]:
        """The reference written into the result."""
        e = self.event
        return {
            "probe": self.probe,
            "boundary": e.boundary,
            "src": e.src,
            "t": e.t,
            "clock": e.clock,
        }


@dataclass(frozen=True)
class View:
    """What one capture offers a judge."""

    actions: Sequence[Action]
    decoded: Decoded
    window_end: int

    def events(self, probe: str) -> list[Placed]:
        """The probe's events, those with a time first and in time order."""
        placed = [self.place(probe, e) for e in self.decoded.by_probe.get(probe, ())]
        timed = sorted((p for p in placed if p.t is not None), key=lambda p: p.t or 0)
        return [*timed, *(p for p in placed if p.t is None)]

    def place(self, probe: str, event: Event) -> Placed:
        """An event on the reference clock, as far as its time can be compared."""
        clock_map = self.decoded.maps.get(event.clock)
        timing = event.attrs.get("timing")
        if timing == ORDER or clock_map is None or not clock_map.aligned:
            return Placed(probe, event, None)
        lo = event.attrs.get("t_lo") if timing == SAMPLED else None
        t = _mapped(clock_map, event.t)
        error = int(clock_map.error) + 1 if clock_map.error else 0
        return Placed(probe, event, t, None if lo is None else _mapped(clock_map, lo), error)

    def why_untimed(self, probe: str) -> str:
        """Added to a reason when some of the probe's events have no time to compare."""
        untimed = [p.event for p in self.events(probe) if p.t is None]
        if not untimed:
            return ""
        orders = sum(e.attrs.get("timing") == ORDER for e in untimed)
        unaligned = sorted({e.clock for e in untimed if e.attrs.get("timing") != ORDER})
        parts = [f"{orders} event(s) of class order"] if orders else []
        parts += [f"clock {c} not aligned there" for c in unaligned]
        return f"; not comparable in time: {', '.join(parts)}"


def _mapped(clock_map: ClockMap, t: int) -> int | None:
    try:
        return clock_map.map(t)
    except ClockError:
        return None


@dataclass(frozen=True)
class Verdict:
    """The outcome of one ``expect`` item on one capture."""

    passed: bool
    reason: str | None = None
    evidence: tuple[str, ...] = ()
    events: tuple[Placed, ...] = ()


def _fail(reason: str, evidence: Sequence[str] = (), events: Sequence[Placed] = ()) -> Verdict:
    return Verdict(False, reason, tuple(evidence), tuple(events))


def steps_of(action: Action) -> list[Step] | None:
    """The steps a ``stimulate`` action reports as sent, or None when it reports none it can."""
    reported = action.data.get("steps")
    if not isinstance(reported, list) or not reported:
        return None
    steps = []
    for one in reported:
        signal, value, t = (
            (one.get("signal"), one.get("value"), one.get("t_ns"))
            if isinstance(one, dict)
            else (None, None, None)
        )
        if not isinstance(signal, str) or type(value) is not int or type(t) is not int:
            return None
        steps.append(Step(signal, value, t))
    return steps


def _too_coarse(probe: str, shortest: int, view: View) -> str | None:
    """Why the probe's clock is mapped too roughly to tell ``shortest`` ns apart, if it is."""
    clock = view.decoded.clocks.get(probe, "")
    clock_map = view.decoded.maps.get(clock)
    if clock_map is None or not clock_map.aligned or clock_map.error * FINER <= shortest:
        return None
    return f"clock {clock}: error {float(clock_map.error) / NS_PER_MS:g} ms too large"


def _status_reports(item: Mapping[str, Any], view: View) -> Verdict:
    asked = [a for a in view.actions if a.verb == "status"]
    if not asked:
        return _fail("no status action ran")
    evidence = [
        f"status: {', '.join(f'{name} {a.data.get(name)}' for name in item['up'])}" for a in asked
    ]
    down = sorted({n for a in asked for n in item["up"] if a.data.get(n) != UP})
    if down:
        return _fail(f"not up: {', '.join(down)}", evidence)
    return Verdict(True, None, tuple(evidence))


def _wanted_steps(
    signals: Mapping[str, str] | None, view: View
) -> list[tuple[Step, str, int]] | str:
    """(step, the name its signal has at the probe, when the next step was sent), or why there is
    nothing to look for."""
    none = "stimulate reported no steps to look for"
    sent: list[Step] = []
    for action in (a for a in view.actions if a.verb == "stimulate"):
        steps = steps_of(action)
        if steps is None:
            return none
        sent += steps
    if not sent:
        return none
    unsent = sorted(set(signals or ()) - {s.signal for s in sent})
    if unsent:
        return f"no step sent {', '.join(unsent)}"
    ends = [*(s.t for s in sent[1:]), view.window_end]
    names = signals if signals is not None else {s.signal: s.signal for s in sent}
    return [(s, names[s.signal], e) for s, e in zip(sent, ends, strict=True) if s.signal in names]


def _steps_seen(item: Mapping[str, Any], view: View) -> Verdict:
    wanted = _wanted_steps(item.get("signals"), view)
    if isinstance(wanted, str):
        return _fail(wanted)
    probe = item["probe"]
    coarse = _too_coarse(probe, min(limit - step.t for step, _, limit in wanted), view)
    if coarse is not None:
        return _fail(coarse)
    events = [p for p in view.events(probe) if p.event.boundary == item["boundary"]]
    timed = [p for p in events if p.t is not None]
    evidence: list[str] = []
    used: list[Placed] = []
    last = -1
    for step, name, limit in wanted:
        said = f"{step.signal}={step.value}"
        matching = [
            (i, p, p.t)
            for i, p in enumerate(timed)
            if p.t is not None
            and (p.event.attrs.get("signal"), p.event.attrs.get("value")) == (name, step.value)
            and p.t + p.error >= step.t
        ]
        ahead = [(i, p, t) for i, p, t in matching if i > last]
        if not ahead:
            what = "seen out of order" if matching else "not seen"
            return _fail(
                f"step {said} {what} at {item['boundary']}{view.why_untimed(probe)}", evidence, used
            )
        last, found, t = ahead[0]
        straddles = found.lo is not None and found.lo < limit
        if t >= limit and not straddles:
            return _fail(
                f"step {said} seen at {item['boundary']} only after the next step was sent",
                evidence,
                [*used, found],
            )
        evidence.append(f"{said} at {found.event.src}")
        used.append(found)
    return Verdict(True, None, tuple(evidence), tuple(used))


def _moment(after: Mapping[str, Any], view: View) -> tuple[int, int] | str:
    """The start and end of the action (or the moment of the step) an item counts from."""
    action = next((a for a in view.actions if a.id == after["step"]), None)
    if action is None:
        return f"step {after['step']} did not run"
    if "signal" not in after:
        return action.start, action.end
    for step in steps_of(action) or ():
        if (step.signal, step.value) == (after["signal"], after["value"]):
            return step.t, step.t
    return f"{after['step']} did not send {after['signal']}={after['value']}"


def _matches(event: Event, item: Mapping[str, Any]) -> bool:
    pattern = item.get("pattern")
    named = pattern is None or pattern in event.attrs.get("match", ())
    return named and all(event.attrs.get(k) == v for k, v in item.get("attrs", {}).items())


def _said(event: Event) -> str:
    return f"{event.src}: {event.attrs.get('line', dict(event.attrs))}"


def _what(item: Mapping[str, Any]) -> str:
    parts = [str(item["pattern"])] if "pattern" in item else []
    return " ".join([*parts, *(f"{k}={v}" for k, v in sorted(item.get("attrs", {}).items()))])


def _match_within(item: Mapping[str, Any], view: View) -> Verdict:
    moment = _moment(item["after"], view)
    if isinstance(moment, str):
        return _fail(moment)
    start, limit = moment[0], moment[1] + round(item["within_s"] * NS_PER_S)
    coarse = _too_coarse(item["probe"], round(item["within_s"] * NS_PER_S), view)
    if coarse is not None:
        return _fail(coarse)
    matching = [p for p in view.events(item["probe"]) if _matches(p.event, item)]
    for one in matching:
        if one.t is not None and start <= one.t + one.error and one.t <= limit:
            return Verdict(True, None, (_said(one.event),), (one,))
    seen = [_said(p.event) for p in matching]
    return _fail(
        f"no {_what(item)} at {item['probe']} within {item['within_s']:g} s of "
        f"{item['after']['step']}{view.why_untimed(item['probe'])}",
        [f"outside that time: {s}" for s in seen],
        matching,
    )


def _not_judged(item: Mapping[str, Any], view: View) -> str | None:
    """Why the display's file cannot answer for the item's region, if it cannot."""
    unusable = view.decoded.unusable.get(item["probe"])
    if unusable is None and item["region"] not in view.decoded.regions.get(item["probe"], ()):
        return f"region {item['region']} not calibrated: not judged"
    return unusable


@dataclass(frozen=True)
class _Grab:
    """A grab in which something of interest to an item changed: when it was made, and what it says
    of the item's region, or None when it cannot be read."""

    t: int
    reading: str | None
    placed: Placed


def _reading(event: Event, region: str) -> str | None:
    """A region's state in a grab. Unless the region that is lit whenever the display can be read is
    on, the grab shows something else, or nothing."""
    regions, lit = event.attrs.get("regions", {}), event.attrs.get("lit_region")
    if lit not in (None, region) and regions.get(lit) != ON:
        return None
    state = regions.get(region, UNKNOWN)
    return None if state == UNKNOWN else str(state)


def _grabs(item: Mapping[str, Any], view: View) -> list[_Grab]:
    """The grabs of the window in which the item's region or the lit one changed, after the state
    the window opened with. A grab is timed itself, also the first one, whose change is not."""
    probe, region = item["probe"], item["region"]
    opening = view.decoded.opening.get(probe)
    placed_first = [] if opening is None else [view.place(probe, opening)]
    found = []
    for placed in [*placed_first, *view.events(probe)]:
        event = placed.event
        clock_map = view.decoded.maps.get(event.clock)
        t = _mapped(clock_map, event.t) if clock_map is not None else None
        if t is None or (
            event is not opening
            and event.attrs.get("region") not in (region, event.attrs.get("lit_region"))
        ):
            continue
        found.append(_Grab(t, _reading(event, region), placed))
    return sorted(found, key=lambda g: g.t)


def _display_shows(item: Mapping[str, Any], view: View) -> Verdict:
    not_judged = _not_judged(item, view)
    if not_judged is not None:
        return _fail(not_judged)
    region, state = item["region"], item["state"]
    moment = _moment(item["after"], view)
    if isinstance(moment, str):
        return _fail(moment)
    start, limit = moment[0], moment[1] + round(item["within_s"] * NS_PER_S)
    coarse = _too_coarse(item["probe"], round(item["within_s"] * NS_PER_S), view)
    if coarse is not None:
        return _fail(coarse)
    grabs = _grabs(item, view)
    before = [g for g in grabs if g.t < start]
    known = next((g.reading for g in reversed(before) if g.reading is not None), None)
    unreadable = bool(before) and before[-1].reading is None  # as the action began
    during: list[Placed] = []
    for grab in (g for g in grabs if start <= g.t <= limit):
        during.append(grab.placed)
        if grab.reading is None:
            unreadable = True
            continue
        if grab.reading == state and known != state and grab.placed.t is not None:
            return Verdict(True, None, tuple(_said(p.event) for p in during), tuple(during))
        known = grab.reading
    reason = f"region {region} not {state} within {item['within_s']:g} s of {item['after']['step']}"
    untimed = "" if grabs else view.why_untimed(item["probe"])
    if unreadable:
        reason = f"{OBSCURED}: {reason}"
    elif untimed:
        reason += untimed
    elif state == ON and all(g.reading != ON for g in grabs):
        reason = f"{region.replace('-', ' ')} never seen on the host display"
    return _fail(reason, [_said(p.event) for p in during], during)


def _not_alive(item: Mapping[str, Any], view: View) -> str | None:
    """What is missing of the lines that show a probe's source alive all through the window."""
    pattern, every_s = item["alive"]["pattern"], item["alive"]["every_s"]
    seen = [
        p.t
        for p in view.events(item["probe"])
        if p.t is not None and pattern in p.event.attrs.get("match", ())
    ]
    if not seen:
        return f"no {pattern} in the window{view.why_untimed(item['probe'])}"
    longest = max(b - a for a, b in pairwise([view.decoded.opened, *seen, view.window_end]))
    if longest <= round(every_s * NS_PER_S):
        return None
    return f"no {pattern} for {longest / NS_PER_S:.3f} s, {every_s:g} s allowed"


def _no_match(item: Mapping[str, Any], view: View) -> Verdict:
    """Nothing matching, at a probe whose source is shown alive: silence alone says nothing."""
    probe = item["probe"]
    events = view.events(probe)
    found = [p for p in events if _matches(p.event, item)]
    if found:
        lines = [_said(p.event) for p in found]
        return _fail(f"{_what(item)} at {probe}: {len(found)} time(s)", lines, found)
    coarse = _too_coarse(probe, round(item["alive"]["every_s"] * NS_PER_S), view)
    if coarse is not None:
        return _fail(coarse)
    missing = _not_alive(item, view)
    if missing is not None:
        return _fail(f"{probe}: not shown alive: {missing}")
    return Verdict(True, None, (f"{len(events)} event(s) at {probe}, none matching",))


JUDGES: Mapping[str, Callable[[Mapping[str, Any], View], Verdict]] = MappingProxyType(
    {
        "status_reports": _status_reports,
        "steps_seen": _steps_seen,
        "match_within": _match_within,
        "display_shows": _display_shows,
        "no_match": _no_match,
    }
)


def judge(item: Mapping[str, Any], view: View) -> Verdict:
    """The verdict of one ``expect`` item."""
    return JUDGES[item["kind"]](item, view)
