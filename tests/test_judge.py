# SPDX-License-Identifier: Apache-2.0
# Copyright 2026 Lei Zhou
"""Every ``expect`` kind on fake events: what passes, what fails, and the reason given."""

from __future__ import annotations

from collections.abc import Mapping, Sequence
from fractions import Fraction
from typing import Any

import pytest

from hopbound.instrument.clocks import ClockMap, identity, unaligned
from hopbound.instrument.decode import Decoded
from hopbound.instrument.events import Event
from hopbound.method.judge import Action, Verdict, View, judge

S = 1_000_000_000
STEPS = [("turn", 1, 1 * S), ("turn", 0, 2 * S), ("brake", 1, 3 * S)]
GUEST = ClockMap(
    "ref", "guest", "paired-event", offset=Fraction(-5 * S), error=Fraction(1000), span=(0, 90 * S)
)


def view(
    events: Sequence[Event],
    steps: Any = STEPS,
    actions: Sequence[Action] = (),
    unusable: Mapping[str, str] | None = None,
) -> View:
    """One capture of probe ``p``, its window ending at 4 s."""
    reported = [{"signal": s, "value": v, "t_ns": t} for s, v, t in steps]
    sent = Action("stimulate", ("x",), "stimulate", S, 4 * S, True, {"steps": reported})
    maps = {"ref": identity("ref"), "guest": GUEST, "lost": unaligned("ref", "lost")}
    decoded = Decoded(
        "ref",
        tuple(events),
        {},
        maps,
        {},
        unusable=unusable or {},
        by_probe={"p": tuple(events)},
        regions={"p": frozenset({"red-band"})},
    )
    return View((sent, *actions), decoded, 4 * S)


def ev(t: float, boundary: str = "b", clock: str = "ref", **attrs: Any) -> Event:
    """An event at ``t`` seconds."""
    return Event(boundary, 0, round(t * S), clock, f"p.log:{round(t * 10)}", attrs)


def step(t: float, signal: str, value: int, **more: Any) -> Event:
    return ev(t, signal=signal, value=value, **more)


SEEN = [step(1.1, "turn", 1), step(2.1, "turn", 0), step(3.1, "brake", 1)]
ITEM = {"kind": "steps_seen", "probe": "p", "boundary": "b"}


def failed(verdict: Verdict) -> str:
    assert not verdict.passed
    return verdict.reason or ""


# steps_seen


def test_steps_seen_in_order_each_before_the_next() -> None:
    verdict = judge(ITEM, view(SEEN))
    assert verdict.passed
    assert [p.as_json()["src"] for p in verdict.events] == ["p.log:11", "p.log:21", "p.log:31"]
    assert verdict.evidence[0] == "turn=1 at p.log:11"


def test_a_missing_step_fails() -> None:
    assert failed(judge(ITEM, view(SEEN[:2]))) == "step brake=1 not seen at b"
    elsewhere = [*SEEN[:2], ev(3.1, "other", signal="brake", value=1)]
    assert failed(judge(ITEM, view(elsewhere))) == "step brake=1 not seen at b"


def test_a_value_seen_only_before_its_step_was_sent_does_not_count() -> None:
    early = [step(0.5, "turn", 1), *SEEN[1:]]
    assert failed(judge(ITEM, view(early))) == "step turn=1 not seen at b"


def test_a_step_seen_only_after_the_next_was_sent_fails() -> None:
    late = [step(2.5, "turn", 1), step(2.6, "turn", 0), SEEN[2]]
    assert "turn=1 seen at b only after the next step" in failed(judge(ITEM, view(late)))
    last = [*SEEN[:2], step(4.1, "brake", 1)]  # the last step: before the window ends
    assert "brake=1 seen at b only after" in failed(judge(ITEM, view(last)))


def test_steps_out_of_order_fail() -> None:
    steps = [("turn", 1, S), ("brake", 1, S + 1)]
    seen = [
        step(1.2, "brake", 1),
        step(1.4, "turn", 1, timing="sampled", t_lo=S),
    ]
    assert failed(judge(ITEM, view(seen, steps))) == "step brake=1 seen out of order at b"


def test_a_sampled_event_that_straddles_the_next_step_counts() -> None:
    straddles = step(2.05, "turn", 1, timing="sampled", t_lo=round(1.95 * S))
    after = step(2.05, "turn", 1, timing="sampled", t_lo=round(2.01 * S))
    rest = [step(2.1, "turn", 0), SEEN[2]]
    assert judge(ITEM, view([straddles, *rest])).passed
    assert "only after" in failed(judge(ITEM, view([after, *rest])))


def test_signals_select_and_rename() -> None:
    renamed = [step(1.1, "left", 1), step(2.1, "left", 0)]
    assert judge({**ITEM, "signals": {"turn": "left"}}, view(renamed)).passed
    nothing = failed(judge({**ITEM, "signals": {"speed": "speed"}}, view(renamed)))
    assert nothing == "stimulate reported no steps to look for"


def test_events_on_a_mapped_clock_are_compared_mapped() -> None:
    guest = [ev(e.t / S + 5, clock="guest", **e.attrs) for e in SEEN]
    assert judge(ITEM, view(guest)).passed
    beyond = [ev(96, clock="guest", signal="turn", value=1), *guest[1:]]
    assert not judge(ITEM, view(beyond)).passed  # outside the span of the mapping's pairs


def test_events_without_a_comparable_time_fail_and_say_why() -> None:
    lost = [ev(e.t / S, clock="lost", **e.attrs) for e in SEEN]
    assert failed(judge(ITEM, view(lost))).endswith(
        "not comparable in time: clock lost not aligned there"
    )
    order = [step(e.t / S, timing="order", **e.attrs) for e in SEEN]
    assert failed(judge(ITEM, view(order))).endswith("3 event(s) of class order")


@pytest.mark.parametrize(
    "data",
    [{}, {"steps": []}, {"steps": ["x"]}, {"steps": [{"signal": "a", "value": True, "t_ns": 1}]}],
)
def test_a_stimulate_that_reports_no_usable_steps_fails(data: dict[str, Any]) -> None:
    broken = View((Action("stimulate", (), "s", 0, 1, True, data),), view(SEEN).decoded, 4 * S)
    assert "no steps to look for" in failed(judge(ITEM, broken))


# status_reports


def test_status_reports() -> None:
    item = {"kind": "status_reports", "up": ["one", "two"]}
    up = Action("status", (), "status", 0, 1, True, {"one": "up", "two": "up"})
    down = Action("status", (), "status", 0, 1, True, {"one": "up", "two": "down"})
    assert judge(item, view([], actions=[up])).evidence == ("status: one up, two up",)
    assert failed(judge(item, view([], actions=[up, down]))) == "not up: two"
    assert failed(judge(item, view([]))) == "no status action ran"


# match_within


STOP = Action("inject", ("ecu", "stop"), "cut", 1 * S, round(1.5 * S), True)
MATCH = {
    "kind": "match_within",
    "probe": "p",
    "pattern": "stale",
    "after": {"step": "cut"},
    "within_s": 1,
}


@pytest.mark.parametrize(("t", "passes"), [(0.9, False), (1.2, True), (2.5, True), (2.6, False)])
def test_match_within(t: float, passes: bool) -> None:
    line = ev(t, timing="upper-bound", match=["stale"], line="stale mask")
    verdict = judge(MATCH, view([line], actions=[STOP]))
    assert verdict.passed is passes
    said = f"p.log:{round(t * 10)}: stale mask"
    assert verdict.evidence == ((said,) if passes else (f"outside that time: {said}",))


def test_match_within_on_decoded_fields() -> None:
    item = {**MATCH, "attrs": {"mask": "0x4000"}}
    right = ev(1.2, match=["stale"], mask="0x4000")
    wrong = ev(1.1, match=["stale"], mask="0x0020")
    assert judge(item, view([wrong, right], actions=[STOP])).events[0].event is right
    said = failed(judge(item, view([wrong], actions=[STOP])))
    assert said == "no stale mask=0x4000 at p within 1 s of cut"


def test_match_within_needs_its_step() -> None:
    assert failed(judge(MATCH, view([]))) == "step cut did not run"


# display_shows


SHOWS = {
    "kind": "display_shows",
    "probe": "p",
    "region": "red-band",
    "state": "on",
    "after": {"step": "stimulate", "signal": "brake", "value": 1},
    "within_s": 0.5,
}


def region(t: float, was: str, state: str) -> Event:
    return ev(t, region="red-band", was=was, state=state)


def test_display_shows_the_region() -> None:
    assert judge(SHOWS, view([region(3.2, "off", "on")])).passed
    turned = [region(3.2, "off", "unknown"), region(3.4, "unknown", "on")]
    assert judge(SHOWS, view(turned)).passed
    off = {**SHOWS, "state": "off"}
    assert judge(off, view([region(3.2, "on", "off")])).passed


@pytest.mark.parametrize(
    ("events", "reason"),
    [
        ([], "red band never seen on the host display"),
        ([region(3.2, "off", "unknown")], "display obscured or unreadable: region red-band"),
        ([region(3.6, "off", "on")], "region red-band not on within 0.5 s of stimulate"),
        (
            [region(1.0, "off", "unknown"), region(3.6, "unknown", "on")],
            "display obscured or unreadable: region red-band not on within 0.5 s of stimulate",
        ),
    ],
)
def test_display_does_not_show_the_region(events: list[Event], reason: str) -> None:
    assert failed(judge(SHOWS, view(events))) == reason


@pytest.mark.parametrize("state", ["on", "off"])
def test_a_region_nobody_calibrated_is_not_judged_as_absent(state: str) -> None:
    item = {**SHOWS, "region": "blue-band", "state": state}
    assert failed(judge(item, view([]))) == "region blue-band not calibrated: not judged"


def test_display_shows_names_what_makes_the_probe_unusable_and_an_unsent_step() -> None:
    unusable = view([region(3.2, "off", "on")], unusable={"p": "regions not confirmed"})
    assert failed(judge(SHOWS, unusable)) == "regions not confirmed"
    after = {"step": "stimulate", "signal": "brake", "value": 0}
    seen = view([region(3.2, "off", "on")])
    assert failed(judge({**SHOWS, "after": after}, seen)) == "stimulate did not send brake=0"


# no_match


def test_no_match() -> None:
    item = {"kind": "no_match", "probe": "p", "pattern": "fault"}
    quiet = judge(item, view([ev(1, match=[], line="fine"), ev(2, line="fine")]))
    assert quiet.evidence == ("2 event(s) at p, none matching",)
    loud = judge(item, view([ev(1, match=["fault"], line="FAULT")]))
    assert failed(loud) == "fault at p: 1 time(s)"
    assert loud.evidence == ("p.log:10: FAULT",)
