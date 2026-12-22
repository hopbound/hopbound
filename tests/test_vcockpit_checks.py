# SPDX-License-Identifier: Apache-2.0
# Copyright 2026 Lei Zhou
"""The vCockpit profile's presence checks, judged on the files of a cockpit played here in the
collectors' formats: each check passes on a cockpit that behaves and fails on one that does not. It
shows that the probes' decode tables, the patterns and the checks fit together, and says nothing of
the real cockpit."""

from __future__ import annotations

import hashlib
import json
from collections.abc import Mapping, Sequence
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

import pytest
import yaml
from vcockpit_support import PROFILE

from hopbound.instrument.decode import Decoded, decode, uncorrelated
from hopbound.instrument.ledger import build
from hopbound.method.judge import Action, View, judge

MS = 1_000_000
S = 1000 * MS
REAL = 1_700_000_000 * S  # realtime at raw 0
GUEST = 400 * S  # the guest's clock is this far behind
END = 30 * S
BITS = {"turn_left": 0, "turn_right": 1, "parking_brake": 2, "fluid_low": 3}
SHOWN = {"turn-left": 0, "turn-right": 1, "brake": 5}


def declared(name: str) -> dict[str, Any]:
    data: dict[str, Any] = yaml.safe_load((PROFILE / name).read_text(encoding="utf-8"))
    return data


CHECKS = {c["id"]: c for c in declared("presence.yaml")["checks"]}


@dataclass
class Played:
    """A cockpit as it was at each millisecond asked for."""

    steps: Sequence[tuple[int, str, int]] = ()  # when, signal, raw value
    deaf: str = ""  # a signal the guest never takes over
    silent: tuple[int, int] = (END, END)  # the ECU sends nothing between these
    fault: tuple[int, int, str] = (END, 0, "")  # when, mask, the monitor's line
    band: bool | None = True  # None: no region was calibrated for it
    notes: list[tuple[int, str, str]] = field(default_factory=list)  # when, log, line
    monitor: tuple[int, int] = (0, END)  # the monitor runs between these
    cover: tuple[int, int, str] = (
        END,
        END,
        "",
    )  # another window or a dark one, what a region reads
    exchange_ms: int = 40  # how long one exchange with the guest's clock takes

    def value(self, signal: str, t: int) -> int:
        return next((v for at, s, v in reversed(self.steps) if s == signal and at <= t), 0)

    def vehicle(self, t: int) -> int:
        """The vehicle word 5 ms after the bus."""
        late = t - 5 * MS
        bits = sum(self.value(s, late) << b for s, b in BITS.items() if s != self.deaf)
        lost = self.silent[0] + 500 * MS <= t < self.silent[1]
        return bits | (0 if lost else 31 << 5) | self.value("speed", late) << 16 | t // S << 32

    def commanded(self, t: int) -> int:
        """The commanded word 20 ms after the vehicle word."""
        word = self.vehicle(t - 20 * MS)
        brake = int(bool(word & 0b1100))
        return word & 0b11 | brake << 5 | t // (10 * MS) << 32

    def can(self) -> list[str]:
        lines = [(0, "# collector=x clock_source=CLOCK_REALTIME anchor_clock=CLOCK_MONOTONIC_RAW")]
        discipline = "adj=0 freq=0 offset=0 tick=10000 constant=2 status=8192"
        for t in range(0, END + 1, 100 * MS):
            lines.append(
                (t, f"# anchor raw={t} real={REAL + t + 500} raw2={t + 1000} {discipline}")
            )
        numbers = {"speed": 1, "turn_left": 2, "turn_right": 3, "parking_brake": 4, "fluid_low": 5}
        for n, (t, signal, value) in enumerate(self.steps):
            data = bytes([1, numbers[signal], *value.to_bytes(2, "little"), n])
            lines.append((t + 10_000, self._frame(t + 10_000, "300", data)))
        for t in range(3 * MS, END, 100 * MS):
            if self.silent[0] <= t < self.silent[1]:
                continue
            lamps = self.value("turn_left", t) | self.value("turn_right", t) << 1
            brake = self.value("parking_brake", t) | self.value("fluid_low", t) << 1
            speed = self.value("speed", t).to_bytes(2, "little")
            for can_id, data in (("100", speed), ("110", bytes([lamps])), ("120", bytes([brake]))):
                lines.append((t, self._frame(t, can_id, data)))
        return [text for _, text in sorted(lines, key=lambda x: x[0])] + ["# stop drops=0"]

    @staticmethod
    def _frame(t: int, can_id: str, data: bytes) -> str:
        sec, ns = divmod(REAL + t, S)
        return f"({sec}.{ns // 1000:06d}) vcan0 {can_id}#{data.hex().upper()} drops=0"

    def state(self) -> list[str]:
        lines = []
        for t in range(10 * S, END + 10 * S, 10 * MS):
            at, words = t - 10 * S, []
            for word in (self.commanded(at), self.vehicle(at)):
                words.append(f"0x{word:016x}")
            faults = self.fault[1] if at >= self.fault[0] + 200 * MS else 0
            lines.append(
                f"t_mono_ns={at + GUEST} t_real_ns=1 commanded={words[0]} vehicle={words[1]} "
                f"faults=0x{faults:016x} late=0"
            )
        return lines

    def log(self, name: str) -> list[str]:
        at, mask, line = self.fault
        said = [*self.notes, (1, "qnx", "boot"), (1, "vecu", "vecu: start thread priority=5")]
        for n, t in enumerate(range(4 * S, END, 5 * S), 1):
            if self.monitor[0] <= t < self.monitor[1]:
                counts = f"cycles {50 * n}, skipped 0, overruns 0, longest 24.1 ms"
                faults = int(self.fault[1] != 0 and t > at)
                said.append((t, "qnx", f"telltale-monitor: {counts}, faults {faults}"))
        if at < END:
            notice = f"vecu: cockpit fault notice mask=0x{mask:04x} monitor_seq=1 t=5"
            said += [(at + 300 * MS, "qnx", line), (at + 400 * MS, "vecu", notice)]
        if self.silent[0] < END:
            said.append((self.silent[0] + S, "qnx", "vehicle-receiver: stale mask=0x1f t=9"))
        header = {"collector": "x", "clock_source": "CLOCK_MONOTONIC_RAW"}
        mine = sorted((t, text) for t, log, text in said if log == name)
        return [json.dumps(x) for x in (header, *({"t": t, "line": text} for t, text in mine))]

    def display(self) -> list[str]:
        header = {"clock_source": "CLOCK_MONOTONIC_RAW", "period_ns": 200 * MS}
        lines = [json.dumps({**header, "regions_confirmed": True})]
        for t in range(0, END, 200 * MS):
            word = self.commanded(t - 50 * MS)
            regions = {name: "on" if word >> bit & 1 else "off" for name, bit in SHOWN.items()}
            regions["qnx-zone"] = "on"
            if self.band is not None:
                shown = self.band and t >= self.fault[0] + 500 * MS
                regions["red-band"] = "on" if shown else "off"
            if self.cover[0] <= t < self.cover[1]:
                regions = dict.fromkeys(regions, self.cover[2])
            grab = {"t0": t, "t1": t + 60 * MS, "frame_sha256": "0" * 64, "regions": regions}
            lines.append(json.dumps(grab))
        return lines

    def decoded(self, out: Path) -> tuple[dict[str, Any], Decoded]:
        """Write the files, bundle them and decode the bundle."""
        pairs = [
            json.dumps(
                {
                    "phase": phase,
                    "t_ref_send": t,
                    "t_other": t + GUEST + self.exchange_ms * MS // 2,
                    "t_ref_recv": t + self.exchange_ms * MS,
                }
            )
            for phase, start in (("pre", -10 * S), ("post", END + S))
            for t in range(start, start + 5 * 50 * MS, 50 * MS)
        ]
        files = {
            "p-can": self.can(),
            "p-state": self.state(),
            "p-qnx-log": self.log("qnx"),
            "p-vecu-log": self.log("vecu"),
            "p-display": self.display(),
            "p-qnx-clock": pairs,
        }
        raw = []
        for probe, lines in files.items():
            (out / probe).write_text("\n".join(lines) + "\n", encoding="utf-8")
            sha256 = hashlib.sha256((out / probe).read_bytes()).hexdigest()
            raw.append({"probe": probe, "path": probe, "sha256": sha256})
        bundle = {
            "probes": declared("probes.yaml"),
            "chain": declared("chain.yaml"),
            "raw": raw,
            "window": {"start_ns": 0, "end_ns": END},
            "calibration": {"floor": {"getres_ns": 1}},
        }
        return bundle, decode(out, bundle)


def scenario(name: str, start: int) -> list[tuple[int, str, int]]:
    t, steps = start, []
    for line in (PROFILE / "scenarios" / f"{name}.txt").read_text(encoding="utf-8").splitlines():
        if not line.startswith("#"):
            delay, signal, value = line.split()
            t += round(float(delay) * S)
            steps.append((t, signal, int(value) * (100 if signal == "speed" else 1)))
    return steps


SEND = Action("stimulate", ("a2-a3",), "send", S, 22 * S, True)
STEPS = scenario("a2-a3", 2 * S)
FAULTS: Mapping[str, tuple[int, int, str]] = {
    "A7a": (5 * S, 0x4000, "telltale-monitor: FAULT gauge not updating seq=7 t=9"),
    "A7b": (5 * S, 0x0020, "telltale-monitor: FAULT brake commanded=off displayed=on t=9"),
}


def verdicts(played: Played, check: str, actions: Sequence[Action], out: Path) -> list[str]:
    """Why each expected thing failed; empty when the check passes."""
    _, decoded = played.decoded(out)
    assert decoded.refused == {}
    assert {p: c.lost for p, c in decoded.counts.items()} == dict.fromkeys(decoded.counts, 0)
    view = View(tuple(actions), decoded, END)
    found = [judge(item, view) for item in CHECKS[check]["expect"]]
    return [str(v.reason) for v in found if not v.passed]


def sent(steps: Sequence[tuple[int, str, int]]) -> Action:
    said = [{"signal": s, "value": v, "t_ns": t} for t, s, v in steps]
    return Action(SEND.verb, SEND.args, SEND.id, SEND.start, SEND.end, True, {"steps": said})


@pytest.mark.parametrize("check", ["A2", "A3"])
def test_signals_that_go_through(tmp_path: Path, check: str) -> None:
    assert verdicts(Played(STEPS), check, [sent(STEPS)], tmp_path) == []


def test_signals_that_do_not(tmp_path: Path) -> None:
    deaf = Played(STEPS, deaf="turn_right")
    (reason,) = verdicts(deaf, "A2", [sent(STEPS)], tmp_path)
    assert "turn_right=1 not seen at b2" in reason
    reasons = verdicts(deaf, "A3", [sent(STEPS)], tmp_path)
    assert "turn_right=1 not seen at b3" in reasons[0]
    assert "turn right never seen on the host display" in reasons[1]
    noisy = Played(STEPS, notes=[(9 * S, "qnx", FAULTS["A7b"][2])])
    (reason,) = verdicts(noisy, "A3", [sent(STEPS)], tmp_path)
    assert "monitor-fault" in reason


@pytest.mark.parametrize(
    ("monitor", "missing"),
    [
        ((END, END), "no monitor-quiet in the window"),  # it never ran
        ((0, 15 * S), "no monitor-quiet for 16.000 s, 7.5 s allowed"),  # it ended
        ((10 * S, END), "no monitor-quiet for 14.000 s, 7.5 s allowed"),  # it came late
    ],
)
def test_a_monitor_that_does_not_run_is_not_a_quiet_one(
    tmp_path: Path, monitor: tuple[int, int], missing: str
) -> None:
    reasons = verdicts(Played(STEPS, monitor=monitor), "A3", [sent(STEPS)], tmp_path)
    assert reasons == [f"p-qnx-log: not shown alive: {missing}"]


def test_a_monitor_that_found_its_fault_before_the_window_is_not_quiet(tmp_path: Path) -> None:
    """It stops checking at its first fault; only its count still tells."""
    played = Played(STEPS)
    played.fault = (-1, 0x20, FAULTS["A7b"][2])
    bundle, _ = played.decoded(tmp_path)
    decoded = decode(tmp_path, {**bundle, "window": {"start_ns": S, "end_ns": END}})
    assert not any("monitor-fault" in e.attrs["match"] for e in decoded.by_probe["p-qnx-log"])
    quiet = CHECKS["A3"]["expect"][-1]
    assert judge(quiet, View((), decoded, END)).reason == (
        "p-qnx-log: not shown alive: no monitor-quiet in the window"
    )


@pytest.mark.parametrize("reads", ["unknown", "off"])  # another window, or a dark one
def test_a_covered_window_is_not_a_telltale_that_fails(tmp_path: Path, reads: str) -> None:
    """Covered from the first grab, before the window opens: no region ever changes."""
    bundle, _ = Played(STEPS, cover=(0, END, reads)).decoded(tmp_path)
    decoded = decode(tmp_path, {**bundle, "window": {"start_ns": S, "end_ns": END}})
    assert decoded.by_probe["p-display"] == ()
    view = View((sent(STEPS),), decoded, END)
    shown = [i for i in CHECKS["A3"]["expect"] if i["kind"] == "display_shows"]
    reasons = [str(judge(item, view).reason) for item in shown]
    assert len(reasons) == 6
    assert all(r.startswith("display obscured or unreadable: region") for r in reasons)


def test_a_display_that_goes_dark_does_not_show_a_telltale_going_off(tmp_path: Path) -> None:
    off = next(t for t, signal, value in STEPS if (signal, value) == ("parking_brake", 0))
    dark = Played(STEPS, cover=(off, END, "off"))
    (reason,) = verdicts(dark, "A3", [sent(STEPS)], tmp_path)
    assert reason.startswith("display obscured or unreadable: region brake not off within")


def test_a_guest_clock_read_too_slowly_judges_nothing(tmp_path: Path) -> None:
    """The steps are 1.5 s apart, and an exchange takes 5 s."""
    slow = Played(STEPS, exchange_ms=5000)
    (reason,) = verdicts(slow, "A2", [sent(STEPS)], tmp_path)
    assert reason.startswith("clock qnx-mono: error 25") and reason.endswith(" ms too large")


def ecu(silent: tuple[int, int]) -> list[Action]:
    stop = Action("inject", ("vecu", "stop"), "silence", silent[0] - S, silent[0], True)
    back = Action("revert", ("vecu", "stop"), "return", 11 * S, 12 * S, True)
    return [stop, back]


def test_a_silent_ecu_and_its_return(tmp_path: Path) -> None:
    silent = (5 * S, 12 * S)
    assert verdicts(Played(silent=silent), "A6c", ecu(silent), tmp_path) == []
    for_good = verdicts(Played(silent=(5 * S, END)), "A6c", ecu(silent), tmp_path)
    assert len(for_good) == 1
    assert "no signal=valid value=31 at p-state within 5 s of return" in for_good[0]


@pytest.mark.parametrize("check", ["A7a", "A7b"])
def test_a_gauge_fault(tmp_path: Path, check: str) -> None:
    kind = CHECKS[check]["steps"][2]["args"]
    fault = [Action("inject", tuple(kind), "fault", 4 * S, 5 * S, True)]
    assert verdicts(Played(fault=FAULTS[check]), check, fault, tmp_path) == []
    unshown = verdicts(Played(fault=FAULTS[check], band=False), check, fault, tmp_path)
    assert unshown == ["red band never seen on the host display"]
    unknown = verdicts(Played(fault=FAULTS[check], band=None), check, fault, tmp_path)
    assert unknown == ["region red-band not calibrated: not judged"]
    assert len(verdicts(Played(), check, fault, tmp_path)) == 3
    other = FAULTS["A7b" if check == "A7a" else "A7a"]
    assert len(verdicts(Played(fault=other), check, fault, tmp_path)) == 2


def test_a_region_that_never_changes_in_the_window_is_still_calibrated(tmp_path: Path) -> None:
    """Its only event is the first grab's, before the window."""
    bundle, _ = Played(fault=FAULTS["A7a"], band=False).decoded(tmp_path)
    decoded = decode(tmp_path, {**bundle, "window": {"start_ns": S, "end_ns": END}})
    assert not [e for e in decoded.by_probe["p-display"] if e.attrs["region"] == "red-band"]
    fault = Action("inject", ("gauge", "stop"), "fault", 4 * S, 5 * S, True)
    shown = CHECKS["A7a"]["expect"][0]
    assert judge(shown, View((fault,), decoded, END)).reason == (
        "red band never seen on the host display"
    )


def test_the_bundle_makes_no_ledger_but_decodes_the_same_twice(tmp_path: Path) -> None:
    bundle, first = Played(STEPS).decoded(tmp_path)
    assert "not yet correlated" in str(uncorrelated(bundle))
    assert first == decode(tmp_path, bundle)
    observed = {b["id"] for b in bundle["chain"]["boundaries"] if b["observed"]}
    assert observed <= {e.boundary for e in first.events}
    build(first.events, bundle["chain"], first.maps, first.reference)  # conform renders it
