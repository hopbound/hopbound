# SPDX-License-Identifier: Apache-2.0
# Copyright 2026 Lei Zhou
"""Round trips are judged by the effect the cause has, not by the setting read back."""

from __future__ import annotations

from pathlib import Path

import pytest
import yaml

from hopbound.fixture.conform import FIXTURE_ITEMS, ItemResult, Session, run_items
from hopbound.fixture.runner import Fixture
from test_run_arms import acting_profile

ITEMS = tuple(i for i in FIXTURE_ITEMS if i[0].endswith("round-trip"))


def round_trips(profile: Path, run_dir: Path) -> list[ItemResult]:
    fixture = Fixture.load(profile)
    assert fixture is not None
    waited: list[float] = []
    results = run_items(Session(fixture, run_dir, sleep=waited.append), ITEMS, "fixture")
    assert set(waited) <= {2.0}
    return results


def test_an_observed_effect_passes_and_the_state_is_recorded(tmp_path: Path) -> None:
    inject, apply = round_trips(acting_profile(tmp_path), tmp_path / "run")
    assert (inject.result, apply.result) == ("pass", "pass")
    (trip,) = inject.detail["round_trips"]
    assert (trip["during"]["moved"], trip["after"]["moved"]) == (1, 0)
    assert (trip["during"]["state"]["quota"], trip["after"]["state"]["quota"]) == (True, False)


def test_a_setting_that_reads_back_without_effect_fails(tmp_path: Path) -> None:
    """The planted fake: its state changes and is restored exactly, its counter never moves."""
    inject, apply = round_trips(acting_profile(tmp_path, "read-back-only"), tmp_path / "run")
    (trip,) = inject.detail["round_trips"]
    assert (trip["during"]["state"]["quota"], trip["after"]["state"]["quota"]) == (True, False)
    assert (inject.result, apply.result) == ("fail", "fail")


@pytest.mark.parametrize("effect", [None, {"part": "stage", "counter": "nothing"}])
def test_an_effect_that_cannot_be_observed_fails(
    tmp_path: Path, effect: dict[str, str] | None
) -> None:
    profile = acting_profile(tmp_path)
    fixture = yaml.safe_load((profile / "fixture.yaml").read_text(encoding="utf-8"))
    fixture["injections"][0].pop("effect")
    if effect is not None:
        fixture["injections"][0]["effect"] = effect
    (profile / "fixture.yaml").write_text(yaml.safe_dump(fixture), encoding="utf-8")
    assert [r.result for r in round_trips(profile, tmp_path / "run")] == ["fail", "fail"]


@pytest.mark.parametrize(("at_least", "result"), [(1, "pass"), (2, "fail")])
def test_the_counter_must_move_by_what_the_profile_declares(
    tmp_path: Path, at_least: int, result: str
) -> None:
    """The fake's counter moves by one per probe."""
    profile = acting_profile(tmp_path)
    fixture = yaml.safe_load((profile / "fixture.yaml").read_text(encoding="utf-8"))
    fixture["injections"][0]["effect"]["at_least"] = at_least
    (profile / "fixture.yaml").write_text(yaml.safe_dump(fixture), encoding="utf-8")
    assert [r.result for r in round_trips(profile, tmp_path / "run")] == [result, result]


def test_a_control_is_judged_with_the_cause_at_its_component(tmp_path: Path) -> None:
    profile = acting_profile(tmp_path)
    fixture = yaml.safe_load((profile / "fixture.yaml").read_text(encoding="utf-8"))
    effect = fixture["injections"][0]["effect"]
    fixture["injections"].append({"point": "sink", "kind": "slow", "effect": effect})
    fixture["controls"] = [{"id": "one", "component": "sink"}, {"id": "two", "component": "stage"}]
    (profile / "fixture.yaml").write_text(yaml.safe_dump(fixture), encoding="utf-8")
    trips = round_trips(profile, tmp_path / "run")[1].detail["round_trips"]
    assert [t["with_injection"] for t in trips] == [["sink", "slow"], ["stage", "slow"]]
