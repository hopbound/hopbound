# SPDX-License-Identifier: Apache-2.0
# Copyright 2026 Lei Zhou
"""``first-ledger``'s thermal settle: before the window, wait until every thermal zone moves less
than 1 degC over 5 s, at most 60 s; record the wait; note a verdict degraded only by thermal."""

from __future__ import annotations

import json
from collections.abc import Callable, Iterator
from pathlib import Path

import pytest

from hopbound.instrument import settle as settle_module
from hopbound.instrument.settle import Settled, describe, note, settle, thermal_only, write
from instrument_support import STUB_FILES, BundleSpec, build_bundle, env

ZONE = "thermal_zone0"


def _reader(values: list[int | None]) -> Callable[[], dict[str, int | None]]:
    readings: Iterator[int | None] = iter(values)
    return lambda: {ZONE: next(readings)}


def _sleeps() -> tuple[list[float], Callable[[float], None]]:
    slept: list[float] = []
    return slept, slept.append


def test_settles_when_every_zone_moves_less_than_one_degree_over_five_seconds() -> None:
    slept, sleep = _sleeps()
    result = settle(_reader([50_000, 47_000, 46_500]), sleep)
    assert result == Settled(10.0, True)
    assert slept == [5.0, 5.0]


def test_a_move_of_exactly_one_degree_is_not_settled() -> None:
    slept, sleep = _sleeps()
    assert settle(_reader([50_000, 49_000, 48_999]), sleep) == Settled(10.0, True)
    assert slept == [5.0, 5.0]


def test_gives_up_after_sixty_seconds() -> None:
    slept, sleep = _sleeps()
    result = settle(_reader([50_000 - 2_000 * i for i in range(20)]), sleep)
    assert result == Settled(60.0, False)
    assert sum(slept) == 60.0


def test_no_thermal_zone_means_nothing_to_wait_for() -> None:
    slept, sleep = _sleeps()
    assert settle(dict, sleep) == Settled(0.0, True)
    assert slept == []


def test_a_zone_that_cannot_be_read_is_left_out() -> None:
    slept, sleep = _sleeps()
    assert settle(_reader([None, None]), sleep) == Settled(0.0, True)


def test_describe_and_write_record_the_wait(tmp_path: Path) -> None:
    assert describe(Settled(10.0, True)) == "thermal settle: settled after 10 s"
    assert describe(Settled(60.0, False)) == "thermal settle: not settled after 60 s (limit)"
    write(Settled(60.0, False), tmp_path / "thermal-settle.json")
    data = json.loads((tmp_path / "thermal-settle.json").read_text(encoding="utf-8"))
    assert data == {"waited_s": 60.0, "settled": False, "limit_s": 60.0, "step_s": 5.0}


@pytest.mark.parametrize(
    ("verdict", "reasons", "expected"),
    [
        ("degraded", ["thermal thermal_zone0 moved more than 10 degC"], True),
        ("degraded", ["thermal thermal_zone0 moved more than 10 degC", "probe p silent"], False),
        ("ok", [], False),
        ("degraded", ["governor changed"], False),
    ],
)
def test_thermal_only(verdict: str, reasons: list[str], expected: bool) -> None:
    assert thermal_only(verdict, reasons) is expected


def test_note_for_a_bundle_degraded_only_by_thermal(tmp_path: Path) -> None:
    spec = BundleSpec(
        STUB_FILES.probes,
        STUB_FILES.chain,
        (1_000_500, 1_101_000),
        STUB_FILES.files,
        env_post=env(thermal_milli_c={ZONE: 60_000}),
    )
    build_bundle(tmp_path / "hot", spec)
    line = note(tmp_path / "hot")
    assert line is not None
    assert line.startswith("note: the verdict is degraded only by the thermal rule")
    assert "\n" not in line
    spec.env_post = None
    build_bundle(tmp_path / "cool", spec)
    assert note(tmp_path / "cool") is None


def test_main_wait_note_and_usage(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    readings = iter([50_000, 50_200])
    monkeypatch.setattr(settle_module, "read_zones", lambda: {ZONE: next(readings)})
    monkeypatch.setattr("time.sleep", lambda _s: None)
    assert settle_module.main(["wait", str(tmp_path / "settle.json")]) == 0
    assert capsys.readouterr().out == "thermal settle: settled after 5 s\n"
    assert json.loads((tmp_path / "settle.json").read_text(encoding="utf-8"))["settled"] is True
    spec = BundleSpec(
        STUB_FILES.probes,
        STUB_FILES.chain,
        (1_000_500, 1_101_000),
        STUB_FILES.files,
        env_post=env(thermal_milli_c={ZONE: 60_000}),
    )
    build_bundle(tmp_path / "hot", spec)
    assert settle_module.main(["note", str(tmp_path / "hot")]) == 0
    assert capsys.readouterr().out.startswith("note: the verdict is degraded only by the thermal")
    assert settle_module.main(["other"]) == 2
    assert "usage" in capsys.readouterr().err


def test_read_zones_gives_milli_degrees_or_none() -> None:
    for value in settle_module.read_zones().values():
        assert value is None or isinstance(value, int)
