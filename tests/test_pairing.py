# SPDX-License-Identifier: Apache-2.0
# Copyright 2026 Lei Zhou
"""Live clock pairing and the order after the window; the reference clock; timing at arm time."""

from __future__ import annotations

import copy
import json
import time
from collections.abc import Mapping
from pathlib import Path
from typing import Any

import pytest
import yaml

from hopbound.cli import main
from hopbound.fixture.conform import INSTRUMENT_ITEMS, Session, run_items
from hopbound.fixture.pairing import with_live_pairs
from hopbound.fixture.runner import ActionResult, Fixture, FixtureError
from hopbound.instrument.capture import (
    CaptureRefused,
    Options,
    PairingFailed,
    Seams,
    Target,
    capture,
    pair_source,
    read_floor,
    reference_reader,
)
from hopbound.instrument.clocks import Pair
from instrument_support import fake_seams, ticking_clock
from test_method import SHEBANG, fake_profile

PROBES: dict[str, Any] = {
    "schema": "hopbound/probes/v0",
    "target": {"name": "fake", "version": "0"},
    "reference_clock": "host-raw",
    "clocks": {"guest": {"resolution_ns": 1}},
    "domains": [{"id": "guest", "kind": "guest", "clock": "guest", "binding": "ssh"}],
    "probes": [{"id": "p-pairs", "domain": "guest", "source": "pairs"}],
}
PAIRS = {"pre": 1_000_000, "post": 2_000_000}


def guest_pairs(phase: str) -> list[Pair]:
    """Three exchanges of 100 ns with a guest whose clock is 500 ns behind."""
    base = PAIRS[phase]
    return [Pair(base + n * 1000, base + n * 1000 - 450, base + n * 1000 + 100) for n in range(3)]


def run_capture(out: Path, pairs: Any, **hooks: Any) -> dict[str, Any]:
    seams = fake_seams(clock=ticking_clock(1_500_000, 1000))
    seams.pairs = pairs
    return capture(Target(PROBES, None, None), 1e-6, out, Options(seams=seams, **hooks))


def test_pairs_after_the_window_come_before_the_after_hook(tmp_path: Path) -> None:
    order: list[str] = []

    def pairs(_probe: Any, _path: Any, phase: str) -> list[Pair]:
        order.append(f"pair {phase}")
        return guest_pairs(phase)

    def after() -> list[dict[str, Any]]:
        order.append("after")
        return []

    def running() -> bool:
        order.append("running")
        return True

    bundle = run_capture(tmp_path / "b", pairs, after=after, running=running)
    assert order == ["pair pre", "running", "running", "pair post", "after"]
    (mapping,) = bundle["calibration"]["mappings"]
    assert (mapping["agree"], mapping["reason"]) == (True, None)
    assert bundle["calibration"]["verdict"] == "ok"


def test_a_failing_pairing_leaves_the_clock_unaligned_with_the_reason(tmp_path: Path) -> None:
    ran: list[str] = []

    def pairs(_probe: Any, _path: Any, phase: str) -> list[Pair]:
        if phase == "post":
            raise PairingFailed("the guest did not answer")
        return guest_pairs(phase)

    def after() -> list[dict[str, Any]]:
        ran.append("after")
        return []

    calibration = run_capture(tmp_path / "b", pairs, after=after)["calibration"]
    assert ran == ["after"]
    assert calibration["verdict"] == "degraded"
    assert calibration["reasons"] == [
        "clock guest: too few pairs (post: the guest did not answer); unaligned"
    ]


def test_an_error_while_pairing_after_the_window_still_runs_the_after_hook(tmp_path: Path) -> None:
    ran: list[str] = []

    def pairs(_probe: Any, _path: Any, phase: str) -> list[Pair]:
        if phase == "post":
            raise OSError("broken")
        return guest_pairs(phase)

    def after() -> list[dict[str, Any]]:
        ran.append("after")
        return []

    with pytest.raises(OSError, match="broken"):
        run_capture(tmp_path / "b", pairs, after=after)
    assert ran == ["after"]


# The reference clock


def test_the_window_is_marked_on_the_declared_reference_clock(tmp_path: Path) -> None:
    probes = copy.deepcopy(PROBES)
    probes["probes"][0]["domain"] = "host"
    probes["domains"] = [{"id": "host", "kind": "host", "clock": "host-raw", "binding": "x"}]
    before = time.clock_gettime_ns(time.CLOCK_MONOTONIC_RAW)
    seams = fake_seams()
    seams.clock, seams.floor = None, read_floor
    bundle = capture(Target(probes, None, None), 0.001, tmp_path / "b", Options(seams=seams))
    after = time.clock_gettime_ns(time.CLOCK_MONOTONIC_RAW)
    assert before <= bundle["window"]["start_ns"] < bundle["window"]["end_ns"] <= after
    assert bundle["window"]["clock"] == bundle["calibration"]["floor"]["clock"] == "host-raw"


def test_each_reference_clock_reads_its_own_system_clock(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(time, "clock_gettime_ns", lambda clock_id: clock_id)
    assert reference_reader("host-mono")() == time.CLOCK_MONOTONIC
    assert reference_reader("host-raw")() == time.CLOCK_MONOTONIC_RAW
    with pytest.raises(CaptureRefused, match="reference clock 'other'"):
        reference_reader("other")


def test_an_unknown_timing_class_is_not_armed_with_the_reason(tmp_path: Path) -> None:
    probes = copy.deepcopy(PROBES)
    probes["probes"] = [
        {"id": "p-x", "domain": "guest", "source": "edges", "args": {"timing": "exact"}}
    ]
    seams = fake_seams()
    seams.arm = Seams().arm
    with pytest.raises(CaptureRefused, match=r"p-x \(timing 'exact' is not one of event, mapped"):
        capture(Target(probes, None, None), 1, tmp_path / "b", Options(seams=seams))


# Through the fixture


def pairing_profile(root: Path, body: str) -> Path:
    """The fake profile of test_method with a guest clock and a ``pair`` action."""
    profile = fake_profile(root)
    script = profile / "scripts" / "pair"
    script.write_text(SHEBANG + "import json, sys\n" + body, encoding="utf-8")
    script.chmod(0o755)
    fixture = yaml.safe_load((profile / "fixture.yaml").read_text(encoding="utf-8"))
    fixture["actions"]["pair"] = {"script": "scripts/pair"}
    (profile / "fixture.yaml").write_text(yaml.safe_dump(fixture), encoding="utf-8")
    probes = yaml.safe_load((profile / "probes.yaml").read_text(encoding="utf-8"))
    probes["clocks"] = PROBES["clocks"]
    probes["domains"] += PROBES["domains"]
    probes["probes"] += PROBES["probes"]
    (profile / "probes.yaml").write_text(yaml.safe_dump(probes), encoding="utf-8")
    return profile


GOOD = (
    "p = [{'t_ref_send': n, 't_other': n * 2, 't_ref_recv': n + 5} for n in (1, 2, 3)]\n"
    "print(json.dumps({'status': 'ok', 'pairs': p, 'clock': sys.argv[1]}))\n"
)


def live(profile: Path, run_dir: Path) -> tuple[Any, list[tuple[str, ...]]]:
    fixture = Fixture.load(profile)
    assert fixture is not None
    calls: list[tuple[str, ...]] = []

    def act(verb: str, *args: str) -> ActionResult:
        calls.append((verb, *args))
        return fixture.run(verb, args, run_dir)

    return with_live_pairs(Seams(), fixture, PROBES, act).pairs, calls


def test_the_pair_action_is_asked_for_the_probe_s_clock(tmp_path: Path) -> None:
    source, calls = live(pairing_profile(tmp_path, GOOD), tmp_path / "run")
    assert source(PROBES["probes"][0], None, "pre") == [Pair(n, n * 2, n + 5) for n in (1, 2, 3)]
    assert calls == [("pair", "guest")]


@pytest.mark.parametrize(
    ("body", "reason"),
    [
        ("print(json.dumps({'status': 'error', 'error': 'no guest'}))\n", "pair guest: no guest"),
        ("print(json.dumps({'status': 'ok'}))\n", "no pairs returned"),
        ("print(json.dumps({'status': 'ok', 'pairs': [{'t_other': 1}]}))\n", "not a pair"),
        (
            "print(json.dumps({'status': 'ok', 'pairs':"
            " [{'t_ref_send': 1, 't_other': True, 't_ref_recv': 2}]}))\n",
            "not a pair",
        ),
        ("print('no json')\n", "not one JSON object"),
    ],
)
def test_a_pair_action_that_gives_no_pairs_is_a_reason(
    tmp_path: Path, body: str, reason: str
) -> None:
    source, _ = live(pairing_profile(tmp_path, body), tmp_path / "run")
    with pytest.raises(PairingFailed, match=reason):
        source(PROBES["probes"][0], None, "post")


def test_without_the_action_or_with_an_injected_source_nothing_changes(tmp_path: Path) -> None:
    fixture = Fixture.load(fake_profile(tmp_path))
    offers = Fixture.load(pairing_profile(tmp_path / "b", GOOD))

    def act(*_args: str) -> ActionResult:
        raise FixtureError("never asked")

    def mine(_probe: Mapping[str, Any], _path: Path | None, _phase: str) -> list[Pair]:
        return []

    assert with_live_pairs(Seams(), None, PROBES, act).pairs is pair_source
    assert with_live_pairs(Seams(), fixture, PROBES, act).pairs is pair_source
    assert with_live_pairs(Seams(pairs=mine), offers, PROBES, act).pairs is mine


GUEST = (
    "import time\n"
    "read = lambda: time.clock_gettime_ns(time.CLOCK_MONOTONIC)\n"
    "p = [{'t_ref_send': read(), 't_other': read(), 't_ref_recv': read()} for _ in range(5)]\n"
    "print(json.dumps({'status': 'ok', 'pairs': p}))\n"
)


def test_cli_capture_pairs_through_the_fixture(tmp_path: Path) -> None:
    profile = pairing_profile(tmp_path, GUEST)
    fixture = Fixture.load(profile)
    assert fixture is not None
    fixture.run("start", (), tmp_path / "run")
    out = tmp_path / "bundle"
    argv = ["capture", str(profile), "--for", "0.01", "--out", str(out), "--run-dir"]
    assert main([*argv, str(tmp_path / "run")]) == 0
    (mapping,) = json.loads((out / "bundle.json").read_text(encoding="utf-8"))["calibration"][
        "mappings"
    ]
    assert (mapping["clock"], mapping["pre"]["n"], mapping["agree"]) == ("guest", 5, True)


def test_conform_calls_pair_through_its_session(tmp_path: Path) -> None:
    fixture = Fixture.load(pairing_profile(tmp_path, GUEST))
    assert fixture is not None
    session = Session(fixture, tmp_path / "run" / "target")
    checks = tuple(i for i in INSTRUMENT_ITEMS if i[0] == "checksums-verify")
    (result,) = run_items(session, checks, "instrument")
    assert result.result == "pass", result.detail
    assert [c["args"] for c in session.calls if c["verb"] == "pair"] == [["guest"], ["guest"]]
