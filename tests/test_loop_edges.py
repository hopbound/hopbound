# SPDX-License-Identifier: Apache-2.0
# Copyright 2026 Lei Zhou
"""The loop where an arm, a revert or a declaration is not what the plain case has.

Known answers: a side effect outside the contract's span, a control that empties the pipeline, a
revert that fails, a tie, a missing boot id, and what a self-test's record says it is.
"""

from __future__ import annotations

import json
from collections.abc import Callable, Mapping, Sequence
from dataclasses import replace
from pathlib import Path
from typing import Any

import pytest
import yaml

from hopbound.fixture.runner import FixtureError
from hopbound.method import loop as module
from hopbound.method.loop import LoopRefused, loop, selftest
from hopbound.method.plan import load_plan
from hopbound.method.run import Context, Place, RunOptions, Taken
from instrument_support import env
from test_loop import BASE, SLOW_STAGE, Times, fake_take, manifest, profile, steady
from test_run_arms import acting_profile, calls, take_one

Rows = Sequence[Mapping[str, Any]]


def edit(path: Path, change: Callable[[dict[str, Any]], None]) -> None:
    """Change one of the profile's YAML files in place."""
    data = yaml.safe_load(path.read_text(encoding="utf-8"))
    change(data)
    path.write_text(yaml.safe_dump(data), encoding="utf-8")


def span_without_the_tail(data: dict[str, Any]) -> None:
    data["contracts"][0]["spans"] = ["a", "c"]


def with_rows(inner: Any, arm_id: str | None, change: Callable[[Rows], Rows]) -> Any:
    """The same captures, with the ledger rows of one arm (or of all) changed."""

    def take(ctx: Context, arm: Mapping[str, Any], place: Place, where: str) -> Taken:
        one: Taken = inner(ctx, arm, place, where)
        if arm_id not in (None, arm["id"]):
            return one
        return replace(one, view=replace(one.view, rows=change(one.view.rows)))

    return take


def run_loop(tmp_path: Path, prof: Path, monkeypatch: pytest.MonkeyPatch, take: Any) -> Any:
    monkeypatch.setattr(module, "take", take)
    return loop(load_plan(manifest(tmp_path, prof)), tmp_path, RunOptions(environment=env))


def test_verify_compares_every_hop_of_the_chain(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The control restores the stage but slows the tail, which the contract does not cover."""
    prof = profile(tmp_path)
    edit(prof / "contracts.yaml", span_without_the_tail)
    record = run_loop(tmp_path, prof, monkeypatch, fake_take(steady(SLOW_STAGE, (100, 200, 9050))))
    candidate, verify = record["attribution"]
    assert [h["hop"] for h in candidate["hops"]] == ["pipe", "stage"]
    assert [h["hop"] for h in verify["hops"]] == ["pipe", "stage", "tail"]
    assert record["verification"] == {
        "outcome": "rejected",
        "reason": "hop tail: shift 9000 ns beyond the noise rule (2 ns)",
    }


def fork(prof: Path) -> None:
    """A second branch, c to e, beside c to d; the contract ends at c."""

    def chain(data: dict[str, Any]) -> None:
        data["boundaries"].append({"id": "e", "probe": "p", "observed": True})
        side = {"id": "side", "from": "c", "to": "e", "branch": "other", "visibility": "boundary"}
        data["hops"].append(side)

    edit(prof / "chain.yaml", chain)
    edit(prof / "contracts.yaml", span_without_the_tail)


@pytest.mark.parametrize(("side_ns", "outcome"), [(70, "verified"), (9000, "rejected")])
def test_verify_compares_the_hops_of_the_other_branch(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, side_ns: int, outcome: str
) -> None:
    prof = profile(tmp_path)
    fork(prof)

    def forked(delay: int) -> Callable[[Rows], Rows]:
        side = {"from": "c", "to": "e", "delta_ns": delay, "error_ns": 0}
        return lambda rows: (
            *rows,
            *({**r, "branch": "other", "hops": [*r["hops"][:2], side]} for r in rows),
        )

    take = with_rows(fake_take(steady(SLOW_STAGE)), "control", forked(70))
    take = with_rows(with_rows(take, "candidate", forked(70)), "verify", forked(side_ns))
    record = run_loop(tmp_path, prof, monkeypatch, take)
    assert [h["hop"] for h in record["attribution"][1]["hops"]] == ["pipe", "stage", "tail", "side"]
    assert record["verification"]["outcome"] == outcome
    assert ("hop side: shift" in record["verification"]["reason"]) is (outcome == "rejected")


def test_a_control_that_empties_the_pipeline_is_rejected(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    take = with_rows(fake_take(steady(SLOW_STAGE)), "verify", lambda _rows: ())
    record = run_loop(tmp_path, profile(tmp_path), monkeypatch, take)
    assert record["verification"]["outcome"] == "rejected"
    assert record["verification"]["reason"].startswith("contract k: incomplete (too few items")
    assert [a["compared"] for a in record["attribution"]] == ["candidate"]  # no hop compared


def test_a_control_that_empties_one_hop_is_rejected(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The contract, which ends before the tail, passes; no item gets through the tail."""
    prof = profile(tmp_path)
    edit(prof / "contracts.yaml", span_without_the_tail)

    def cut(rows: Rows) -> Rows:
        whole = ("end_to_end_ns", "end_to_end_error_ns")
        kept = [{k: v for k, v in r.items() if k not in whole} for r in rows]
        return tuple({**r, "hops": r["hops"][:2]} for r in kept)

    take = with_rows(fake_take(steady(SLOW_STAGE)), "verify", cut)
    record = run_loop(tmp_path, prof, monkeypatch, take)
    assert record["verification"] == {
        "outcome": "rejected",
        "reason": "too few items for hop tail in verify r1: 0, needs 1",
    }


def test_a_control_arm_without_items_for_a_hop_outside_the_span_gives_no_verdict(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The contract ends before the tail; the control arm has no item through the tail."""
    prof = profile(tmp_path)
    edit(prof / "contracts.yaml", span_without_the_tail)

    def cut(rows: Rows) -> Rows:
        whole = ("end_to_end_ns", "end_to_end_error_ns")
        kept = [{k: v for k, v in r.items() if k not in whole} for r in rows]
        return tuple({**r, "hops": r["hops"][:2]} for r in kept)

    take = with_rows(fake_take(steady(SLOW_STAGE)), "control", cut)
    record = run_loop(tmp_path, prof, monkeypatch, take)
    assert record["verification"] == {
        "outcome": "no verdict",
        "reason": "too few items for hop tail in control r1: 0, needs 1",
    }


def test_every_revert_is_attempted_and_the_first_error_is_raised(tmp_path: Path) -> None:
    prof = acting_profile(tmp_path)
    script = prof / "scripts" / "revert"
    fails = "if sys.argv[1] == 'restore':\n    print('{\"status\": \"error\"}')\n    sys.exit(1)\n"
    logged, answer = script.read_text(encoding="utf-8").rsplit("print(", 1)
    script.write_text(f"{logged}{fails}print({answer}", encoding="utf-8")
    with pytest.raises(FixtureError, match="^revert restore failed") as raised:
        take_one(tmp_path, prof, control="restore")
    assert calls(tmp_path)[-3:] == ["revert restore", "revert stage slow", "stop"]
    attempts = "revert restore: failed, revert stage slow: ok, stop: ok"
    assert attempts in str(raised.value)
    noted = json.loads((tmp_path / "out/x/target/wind-down.json").read_text(encoding="utf-8"))
    assert [(a["verb"], a["args"], a["status"]) for a in noted["attempts"]] == [
        ("revert", ["restore"], "failed"),
        ("revert", ["stage", "slow"], "ok"),
        ("stop", [], "ok"),
    ]


@pytest.mark.parametrize(
    ("controls", "chosen"),
    [
        ([{"id": "by-hop", "hop": "stage"}], "by-hop"),
        ([{"id": "by-hop", "hop": "stage"}, {"id": "by-part", "component": "worker"}], "by-part"),
    ],
)
def test_a_control_is_found_by_component_then_by_hop(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, controls: list[dict[str, str]], chosen: str
) -> None:
    prof = profile(tmp_path, components={"stage": "worker"})
    edit(prof / "fixture.yaml", lambda data: data.update(controls=controls))
    record = run_loop(tmp_path, prof, monkeypatch, fake_take(steady(SLOW_STAGE)))
    assert record["controls"] == [{"id": chosen, "hop": "stage", "component": "worker"}]
    assert record["verification"]["outcome"] == "verified"


def test_a_tie_attributes_nothing(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    tied: Times = (800, 900, 60)  # pipe and stage both 700 ns slower
    record = run_loop(tmp_path, profile(tmp_path), monkeypatch, fake_take(steady(tied)))
    assert record["verification"] == {
        "outcome": "no verdict",
        "reason": "tie between hops (pipe, stage)",
    }
    assert record["attribution"][0]["attributed"] is None
    assert record["controls"] == []


@pytest.mark.parametrize("declared", [["virtual"], ["virtual", "self-test"]])
def test_a_selftest_record_says_that_it_is_one(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, declared: list[str]
) -> None:
    monkeypatch.setattr(module, "take", fake_take(steady(SLOW_STAGE)))
    plan = load_plan(manifest(tmp_path, profile(tmp_path), provenance=declared))
    record = selftest(plan, tmp_path, RunOptions(environment=env))
    assert record["provenance"]["tags"] == ["virtual", "self-test"]
    assert record["manifest"]["provenance"] == declared  # as written


def test_a_missing_boot_id_refuses_the_loop(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    inner = fake_take(steady(SLOW_STAGE))

    def take(ctx: Context, arm: Mapping[str, Any], place: Place, where: str) -> Taken:
        one: Taken = inner(ctx, arm, place, where)
        kept = {k: v for k, v in one.bundle["environment"].items() if k != "boot_id"}
        return replace(one, bundle={**one.bundle, "environment": kept})

    with pytest.raises(LoopRefused, match="boot series not proven"):
        run_loop(tmp_path, profile(tmp_path), monkeypatch, take)
    assert not (tmp_path / "record.json").exists()


def test_a_mean_is_floored_to_whole_nanoseconds(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Two items per repetition, 1 ns apart: the mean of 201 and 202 is 201, not 202."""

    def two(rows: Rows) -> Rows:
        (row,) = rows
        later = [{**h, "delta_ns": h["delta_ns"] + 1} for h in row["hops"]]
        return (row, {**row, "item": 2, "hops": later, "end_to_end_ns": row["end_to_end_ns"] + 3})

    prof = profile(tmp_path)
    edit(prof / "contracts.yaml", lambda data: data["contracts"][0]["objective"].update(MEAN))
    record = run_loop(
        tmp_path, prof, monkeypatch, with_rows(fake_take(steady(SLOW_STAGE)), None, two)
    )
    stage = next(h for h in record["attribution"][0]["hops"] if h["hop"] == "stage")
    assert stage["control_ns"] == [BASE[1], BASE[1] + 1, BASE[1] + 2]
    assert stage["other_ns"] == [900, 901, 902]


MEAN = {"statistic": "mean"}
