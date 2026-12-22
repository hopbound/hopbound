# SPDX-License-Identifier: Apache-2.0
# Copyright 2026 Lei Zhou
"""Every ``expect`` kind on fake events: what passes, what fails, and the reason given."""

from __future__ import annotations

from collections.abc import Mapping, Sequence
from dataclasses import replace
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
    """One capture of probe ``p``, its window from 0 to 4 s."""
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
        clocks={"p": events[0].clock if events else "ref"},
    )
    return View((sent, *actions), decoded, 4 * S)


def opened_with(opening: Event, seen: View) -> View:
    """The same capture, its probe's last event before the window being ``opening``."""
    return replace(seen, decoded=replace(seen.decoded, opening={"p": opening}))


def roughly(error_ns: int, seen: View) -> View:
    """The same capture, the guest's clock mapped with this error."""
    maps = {**seen.decoded.maps, "guest": replace(GUEST, error=Fraction(error_ns))}
    return replace(seen, decoded=replace(seen.decoded, maps=maps))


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


def test_a_signal_no_step_sent_fails_by_name() -> None:
    signals = {"turn": "turn", "sped": "speed", "brakes": "brake"}
    assert failed(judge({**ITEM, "signals": signals}, view(SEEN))) == "no step sent brakes, sped"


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


def test_the_mapping_s_error_is_allowed_for_and_no_more() -> None:
    """The guest's clock is mapped with an error of 1 us: an event that seems up to that much
    earlier than its step may have followed it."""

    def seen(early_ns: int) -> list[Event]:
        first = Event("b", 0, 6 * S - early_ns, "guest", "p.log:1", dict(SEEN[0].attrs))
        return [first, *(ev(e.t / S + 5, clock="guest", **e.attrs) for e in SEEN[1:])]

    assert judge(ITEM, view(seen(1000))).passed
    assert failed(judge(ITEM, view(seen(1002)))) == "step turn=1 not seen at b"


def test_a_clock_mapped_too_roughly_judges_nothing() -> None:
    """The steps are 1 s apart: an error of a quarter of that is the most."""
    guest = [ev(e.t / S + 5, clock="guest", **e.attrs) for e in SEEN]
    assert judge(ITEM, roughly(S // 4, view(guest))).passed
    late = [ev(e.t / S + 5.95, clock="guest", **e.attrs) for e in SEEN[:1]]  # after the next step
    for events in (guest, late):
        said = failed(judge(ITEM, roughly(S // 4 + 500_000, view(events))))
        assert said == "clock guest: error 250.5 ms too large"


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


def test_the_time_an_item_allows_is_what_a_clock_must_tell_apart() -> None:
    both = replace(region(8.2, "off", "on", match=["stale", "fine"], line="x"), clock="guest")
    events = [both]
    cut = [replace(STOP, start=3 * S, end=3 * S)]
    quiet = {"kind": "no_match", "probe": "p", "pattern": "fault"}
    for item in (
        {**MATCH, "within_s": 2},
        {**SHOWS, "within_s": 2},
        {**quiet, "alive": {"pattern": "fine", "every_s": 8}},
    ):
        allowed = item.get("within_s", 8)
        assert isinstance(allowed, int)
        seen, most = view(events, actions=cut), allowed * S // 4
        assert judge(item, roughly(most, seen)).passed
        why = failed(judge(item, roughly(most + 1, seen)))
        assert why.startswith("clock guest: error") and why.endswith("too large")


# display_shows


SHOWS = {
    "kind": "display_shows",
    "probe": "p",
    "region": "red-band",
    "state": "on",
    "after": {"step": "stimulate", "signal": "brake", "value": 1},
    "within_s": 0.5,
}


def region(t: float, was: str, state: str, **more: Any) -> Event:
    return ev(t, region="red-band", was=was, state=state, regions={"red-band": state}, **more)


def lamp(t: float, state: str, lit: str, changed: str = "red-band") -> Event:
    """A grab of a display with a region, ``zone``, that is on whenever it can be read."""
    regions = {"red-band": state, "zone": lit}
    return ev(t, region=changed, state=regions[changed], regions=regions, lit_region="zone")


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
        (
            [region(3.2, "off", "unknown")],
            "display obscured or unreadable: region red-band not on within 0.5 s of stimulate",
        ),
        # seen, but as the region was before the action, or without a time of its own
        ([region(2.9, "off", "on")], "region red-band not on within 0.5 s of stimulate"),
        ([region(3.2, "off", "on", timing="order")], "region red-band not on within 0.5 s"),
        ([region(3.6, "off", "on")], "region red-band not on within 0.5 s of stimulate"),
        (
            [region(1.0, "off", "unknown"), region(3.6, "unknown", "on")],
            "display obscured or unreadable: region red-band not on within 0.5 s of stimulate",
        ),
    ],
)
def test_display_does_not_show_the_region(events: list[Event], reason: str) -> None:
    assert failed(judge(SHOWS, view(events))).startswith(reason)


OBSCURED = "display obscured or unreadable: region red-band not"


@pytest.mark.parametrize("state", ["on", "off"])
def test_a_display_covered_since_before_the_window_is_not_a_missing_telltale(state: str) -> None:
    """Nothing changes in the window: what is wrong shows only in the grab before it."""
    item = {**SHOWS, "state": state}
    for covered in (
        region(-1, "off", "unknown"),
        lamp(-1, "off", "off"),
        lamp(-1, "on", "unknown"),
    ):
        assert failed(judge(item, opened_with(covered, view([])))).startswith(OBSCURED)
    assert failed(judge(SHOWS, opened_with(lamp(-1, "off", "on"), view([])))) == (
        "red band never seen on the host display"
    )


def test_a_state_reached_only_while_the_display_is_dark_does_not_count() -> None:
    off = {**SHOWS, "state": "off"}
    shown = lamp(-1, "on", "on")
    dark = lamp(3.2, "off", "off")
    assert failed(judge(off, opened_with(shown, view([dark])))).startswith(OBSCURED)
    back = lamp(3.4, "off", "on", changed="zone")  # still off once the display can be read again
    assert judge(off, opened_with(shown, view([dark, back]))).passed
    was_on = [lamp(3.2, "on", "off", changed="zone"), lamp(3.4, "on", "on", changed="zone")]
    assert failed(judge(SHOWS, opened_with(shown, view(was_on)))).startswith(
        OBSCURED
    )  # on all along
    readable = [lamp(3.2, "off", "on")]
    assert judge(off, opened_with(shown, view(readable))).passed


def test_only_the_time_asked_about_must_be_readable() -> None:
    before = [lamp(1.0, "off", "off", changed="zone"), lamp(2.0, "off", "on", changed="zone")]
    after = [lamp(3.8, "off", "off", changed="zone")]
    opening = lamp(-1, "off", "on")
    for events in (before, after):
        assert failed(judge(SHOWS, opened_with(opening, view(events)))) == (
            "red band never seen on the host display"
        )
    assert judge(SHOWS, opened_with(opening, view([*before, lamp(3.2, "on", "on"), *after]))).passed


def test_a_display_on_a_clock_that_is_not_aligned_is_not_blamed() -> None:
    lost = [ev(3.2, clock="lost", region="red-band", state="off", regions={"red-band": "off"})]
    assert failed(judge(SHOWS, view(lost))).endswith("clock lost not aligned there")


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


QUIET = {
    "kind": "no_match",
    "probe": "p",
    "pattern": "fault",
    "alive": {"pattern": "fine", "every_s": 1.5},
}


def fine(*times: float) -> list[Event]:
    return [ev(t, match=["fine"], line="fine") for t in times]


def test_no_match() -> None:
    quiet = judge(QUIET, view([*fine(1, 2, 3), ev(3.5, line="other")]))
    assert quiet.evidence == ("4 event(s) at p, none matching",)
    loud = judge(QUIET, view([*fine(1, 2, 3), ev(1, match=["fault"], line="FAULT")]))
    assert failed(loud) == "fault at p: 1 time(s)"
    assert loud.evidence == ("p.log:10: FAULT",)


@pytest.mark.parametrize(
    ("times", "missing"),
    [
        ((), "no fine in the window"),
        ((1.6, 3), "no fine for 1.600 s, 1.5 s allowed"),  # from the window's start
        ((1, 2.4), "no fine for 1.600 s, 1.5 s allowed"),  # to its end
        ((1, 2.6, 3), "no fine for 1.600 s, 1.5 s allowed"),
    ],
)
def test_silence_counts_only_from_a_source_shown_alive(
    times: tuple[float, ...], missing: str
) -> None:
    assert failed(judge(QUIET, view(fine(*times)))) == f"p: not shown alive: {missing}"
    assert judge(QUIET, view(fine(1.5, 3))).passed


def test_a_sign_of_life_without_a_time_is_none() -> None:
    said = failed(judge(QUIET, view([ev(1, clock="lost", match=["fine"], line="fine")])))
    assert said.startswith("p: not shown alive: no fine in the window; not comparable in time")
