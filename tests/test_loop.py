# SPDX-License-Identifier: Apache-2.0
# Copyright 2026 Lei Zhou
"""The loop's logic on fabricated captures with known answers, and planted wrong attributions.

``take`` is replaced: a scenario says how long each hop takes per arm and repetition. The
profile, manifest, contract, compliance, attribution, verdict and record are the real ones.
"""

from __future__ import annotations

from collections.abc import Callable, Mapping
from fractions import Fraction
from pathlib import Path
from typing import Any

import pytest
import yaml

from hopbound.cli import main
from hopbound.fixture.runner import FixtureError
from hopbound.instrument.comply import CaptureView
from hopbound.instrument.files import load
from hopbound.method import loop as module
from hopbound.method.loop import HopSeries, check_plan, loop, rank, selftest, shift_row
from hopbound.method.plan import Plan, PlanError, load_plan
from hopbound.method.run import CalibrationFailed, Context, Place, RunOptions, Taken
from instrument_support import env
from test_method import DESCRIBE, OK, PORT, SHEBANG

HOPS = ("pipe", "stage", "tail")
BOUNDARIES = ("a", "b", "c", "d")
SHA = "0" * 64
Times = tuple[int, int, int]
Scenario = Callable[[str, int], Times]
BASE: Times = (100, 200, 50)


def nanos(value: int) -> dict[str, Any]:
    return {"value": value, "unit": "ns"}


def profile(
    root: Path, control_hop: str = "stage", components: Mapping[str, str] | None = None
) -> Path:
    """``components``: hop to component; the control is then declared for ``worker``."""
    owner = components or {}
    key = {"component": "worker"} if components else {"hop": control_hop}
    path = root / "profile"
    (path / "scripts").mkdir(parents=True)
    for verb, body in (("describe", DESCRIBE), ("status", OK)):
        (path / "scripts" / verb).write_text(SHEBANG + body, encoding="utf-8")
        (path / "scripts" / verb).chmod(0o755)
    probe = {"domain": "h", "source": "jsonl", "args": {"file": "f.jsonl"}}
    files: dict[str, dict[str, Any]] = {
        "fixture": {
            "schema": "hopbound/fixture/v0",
            "actions": {v: {"script": f"scripts/{v}"} for v in ("describe", "status")},
            "injections": [{"point": "stage", "kind": "slow"}],
            "controls": [{"id": "restore", **key}],
        },
        "probes": {
            "schema": "hopbound/probes/v0",
            "target": {"name": "fake", "version": "0"},
            "reference_clock": "host-mono",
            "domains": [{"id": "h", "kind": "host", "clock": "host-mono", "binding": "exec"}],
            "probes": [{"id": "p", **probe}],
        },
        "chain": {
            "schema": "hopbound/chain/v0",
            "path": {"id": "fake"},
            "boundaries": [{"id": b, "probe": "p", "observed": True} for b in BOUNDARIES],
            "hops": [
                {"id": h, "from": a, "to": b, "branch": "main", "visibility": "boundary"}
                | ({"component": owner[h]} if h in owner else {})
                for h, a, b in zip(HOPS, BOUNDARIES, BOUNDARIES[1:], strict=False)
            ],
            "correlation": {"strategy": "in-band", "field": "id"},
        },
        "contracts": {
            "schema": "hopbound/contract/v0",
            "contracts": [
                {
                    "id": "k",
                    "spans": ["a", "d"],
                    "definition": "reaction_time",
                    "status": "assumed",
                    "source": "test",
                    "objective": {"statistic": "max", "threshold": {"value": 500, "unit": "ns"}},
                    "conditions": [
                        {"id": "idle", "aggressors": []},
                        {"id": "busy", "aggressors": [{"id": "cpu", "level": "high"}]},
                    ],
                }
            ],
        },
        "port": PORT,
    }
    for name, data in files.items():
        (path / f"{name}.yaml").write_text(yaml.safe_dump(data), encoding="utf-8")
    return path


def manifest(root: Path, prof: Path, **changes: Any) -> Path:
    data: dict[str, Any] = {
        "schema": "hopbound/manifest/v0",
        "target": {"profile": str(prof)},
        "chain": str(prof / "chain.yaml"),
        "provenance": ["virtual", "self-test"],
        "arms": [
            {"id": "control", "condition": "idle", "cause": "none"},
            {"id": "candidate", "condition": "idle", "cause": "stage slow"},
        ],
        "repetitions": 3,
        "decision": {"noise_rule": "range", "pass": [{"contract": "k"}]},
        "selftest": {"expected_hop": "stage", "count": 4},
    }
    data.update(changes)
    path = root / "manifest.yaml"
    path.write_text(yaml.safe_dump(data), encoding="utf-8")
    return path


def fake_take(scenario: Scenario, boots: Callable[[str], str] = lambda _arm: "boot") -> Any:
    def take(ctx: Context, arm: Mapping[str, Any], place: Place, where: str) -> Taken:
        times = scenario(arm["id"], place.repetition)
        hops = [
            {"from": a, "to": b, "delta_ns": t, "error_ns": 0}
            for a, b, t in zip(BOUNDARIES, BOUNDARIES[1:], times, strict=False)
        ]
        row = {
            "item": 1,
            "branch": "main",
            "hops": hops,
            "end_to_end_ns": sum(times),
            "end_to_end_error_ns": 0,
        }
        entry = {
            "arm": arm["id"],
            "repetition": place.repetition,
            "bundle": f"{where}/bundle",
            "bundle_sha256": SHA,
            "ledger": f"{where}/ledger.jsonl",
            "ledger_sha256": SHA,
            "calibration": {"verdict": "ok", "reasons": []},
            "condition": arm["condition"],
            "cause": arm["cause"],
            "parts": {"stage": {"nr_throttled": 3}},
            **({"control": place.control} if place.control else {}),
            **({"loop": place.loop} if place.loop else {}),
        }
        view = CaptureView(arm["id"], place.repetition, "idle", (), "ok", (), (), (row,))
        environment = env(boot_id=boots(arm["id"]))
        return Taken(entry, view, {"raw": [], "clocks": [], "environment": environment})

    return take


def steady(candidate: Times, verify: Times = BASE) -> Scenario:
    """Each arm at its own level, with a run-to-run range of 2 ns on every hop."""
    level = {"control": BASE, "candidate": candidate, "verify": verify}

    def scenario(arm: str, repetition: int) -> Times:
        a, b, c = level[arm]
        return (a + repetition - 1, b + repetition - 1, c + repetition - 1)

    return scenario


@pytest.fixture
def run_loop(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Callable[..., dict[str, Any]]:
    def go(scenario: Scenario, control_hop: str = "stage", **changes: Any) -> dict[str, Any]:
        monkeypatch.setattr(module, "take", fake_take(scenario))
        plan = load_plan(manifest(tmp_path, profile(tmp_path, control_hop), **changes))
        out = tmp_path / "out"
        out.mkdir()
        record = loop(plan, out, RunOptions(environment=env, created="2026-01-01T00:00:00Z"))
        assert load(out / "record.json", expect="record").data == record
        assert (out / "compliance.json").is_file()
        return record

    return go


SLOW_STAGE: Times = (110, 900, 60)


def test_violation_attributed_controlled_verified(run_loop: Any) -> None:
    record = run_loop(steady(SLOW_STAGE))
    assert record["verification"]["outcome"] == "verified"
    assert [(a["compared"], a["attributed"]) for a in record["attribution"]] == [
        ("candidate", "stage"),
        ("verify", "stage"),
    ]
    first = {h["hop"]: h for h in record["attribution"][0]["hops"]}
    assert first["stage"] == {
        "hop": "stage",
        "shift_ns": 700,
        "control_ns": [200, 201, 202],
        "other_ns": [900, 901, 902],
        "control_spread_ns": 2,
        "other_spread_ns": 2,
        "error_ns": 0,
        "bound_ns": 2,
        "result": "counted",
    }
    assert record["controls"] == [{"id": "restore", "hop": "stage"}]
    assert record["attribution"][0]["parts"]["candidate"] == [{"stage": {"nr_throttled": 3}}] * 3
    arms = [(c["arm"], c.get("control")) for c in record["captures"]]
    assert arms == [("control", None)] * 3 + [("candidate", None)] * 3 + [("verify", "restore")] * 3
    rows = [(r["condition"], r["arms"], r["verdict"]) for r in record["compliance"]]
    assert rows == [
        ("idle", ["control"], "pass"),
        ("idle", ["candidate"], "fail"),
        ("idle", ["verify"], "pass"),
        ("busy", [], "incomplete"),  # assumed by the contract, not run here
    ]


def test_no_violation_ends_without_attribution(run_loop: Any) -> None:
    record = run_loop(steady((100, 210, 50)))
    assert record["verification"] == {"outcome": "no verdict", "reason": "no violation"}
    assert record["attribution"] == record["controls"] == []
    assert len(record["captures"]) == 6


def test_no_declared_control_for_the_hop(run_loop: Any) -> None:
    record = run_loop(steady(SLOW_STAGE), control_hop="pipe")
    assert record["verification"] == {
        "outcome": "no verdict",
        "reason": "no declared control for the hop (stage)",
    }
    assert record["attribution"][0]["attributed"] == "stage"
    assert record["controls"] == []


def test_no_shift_beyond_the_noise_rule(run_loop: Any) -> None:
    """The candidate violates, but the control arm varies as much as the candidate shifts."""

    def scenario(arm: str, repetition: int) -> Times:
        stage = {"control": (200, 210, 390), "candidate": (380, 390, 400)}[arm]
        return (100, stage[repetition - 1], 50)

    record = run_loop(scenario)
    assert record["verification"]["reason"] == "no shift beyond the noise rule"
    assert {h["result"] for h in record["attribution"][0]["hops"]} == {"not resolvable"}


@pytest.mark.parametrize(
    ("verify", "why"),
    [
        ((100, 800, 50), "contract k: fail"),
        ((100, 230, 50), "hop stage: shift 30 ns beyond the noise rule (2 ns)"),
        ((130, 200, 50), "hop pipe: shift 30 ns beyond the noise rule (2 ns)"),
    ],
)
def test_rejected_names_the_failing_item(run_loop: Any, verify: Times, why: str) -> None:
    record = run_loop(steady(SLOW_STAGE, verify))
    assert record["verification"]["outcome"] == "rejected"
    assert why in record["verification"]["reason"]


def test_too_few_items_per_repetition_give_no_verdict(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    prof = profile(tmp_path)
    data = yaml.safe_load((prof / "contracts.yaml").read_text(encoding="utf-8"))
    data["contracts"][0]["min_items"] = 3  # met over the arm (one item per repetition)
    (prof / "contracts.yaml").write_text(yaml.safe_dump(data), encoding="utf-8")
    monkeypatch.setattr(module, "take", fake_take(steady(SLOW_STAGE)))
    record = loop(load_plan(manifest(tmp_path, prof)), tmp_path, RunOptions(environment=env))
    assert record["verification"] == {
        "outcome": "no verdict",
        "reason": "too few items for hop pipe in control r1: 1, needs 3",
    }


def test_a_reboot_between_arms_refuses_the_loop(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(module, "take", fake_take(steady(SLOW_STAGE), boots=lambda arm: arm))
    plan = load_plan(manifest(tmp_path, profile(tmp_path)))
    with pytest.raises(module.LoopRefused, match="boot_id changed between arms"):
        loop(plan, tmp_path, RunOptions(environment=env))
    assert not (tmp_path / "record.json").exists()


def test_a_failed_calibration_ends_the_loop_with_failed_check_rows(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    def take(_ctx: Context, arm: Mapping[str, Any], place: Place, _where: str) -> Taken:
        reasons = ("kernel changed",)
        failed = CaptureView(arm["id"], place.repetition, "idle", (), "fail", reasons, (), ())
        raise CalibrationFailed("calibration verdict fail", failed)

    monkeypatch.setattr(module, "take", take)
    with pytest.raises(CalibrationFailed):
        loop(
            load_plan(manifest(tmp_path, profile(tmp_path))), tmp_path, RunOptions(environment=env)
        )
    assert '"verdict":"failed check"' in (tmp_path / "compliance.json").read_text(encoding="utf-8")
    assert not (tmp_path / "record.json").exists()


def arms(**candidate: Any) -> list[dict[str, Any]]:
    control = {"id": "control", "condition": "idle", "cause": "none"}
    return [control, {"id": "candidate", "condition": "idle", "cause": "stage slow", **candidate}]


@pytest.mark.parametrize(
    ("changes", "why"),
    [
        ({"arms": arms()[:1]}, "exactly the arms"),
        ({"arms": arms(id="other")}, "exactly the arms"),
        ({"arms": [{**arms()[0], "cause": "stage slow"}, arms()[1]]}, "must have cause: none"),
        ({"arms": arms(condition="busy")}, "same condition"),
        ({"arms": [{"id": "control"}, {"id": "candidate"}]}, "same condition"),
        ({"repetitions": 2}, "at least 3 repetitions"),
        ({"decision": {"pass": [{"contract": "k"}]}}, "noise_rule must be declared"),
    ],
)
def test_manifests_a_loop_cannot_use(tmp_path: Path, changes: dict[str, Any], why: str) -> None:
    if changes.get("arms") == arms(condition="busy"):
        loads = [{"id": "cpu", "levels": ["high"]}]
        changes = {"loads": loads, "arms": arms(condition="busy", load={"cpu": "high"})}
    plan = load_plan(manifest(tmp_path, profile(tmp_path), **changes))
    with pytest.raises(PlanError, match=why):
        check_plan(plan)


def test_arms_with_different_loads_are_refused(tmp_path: Path) -> None:
    changes = {
        "loads": [{"id": "cpu", "levels": ["high"]}],
        "arms": [
            {"id": "control", "condition": "other"},
            {"id": "candidate", "condition": "other", "load": {"cpu": "high"}},
        ],
    }
    with pytest.raises(PlanError, match="same loads"):
        check_plan(load_plan(manifest(tmp_path, profile(tmp_path), **changes)))


# self-test mode


def self_test(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, take: Any, **changes: Any
) -> dict[str, Any]:
    monkeypatch.setattr(module, "take", take)
    plan: Plan = load_plan(manifest(tmp_path, profile(tmp_path), **changes))
    seen: list[str] = []
    record = selftest(plan, tmp_path, RunOptions(environment=env), seen.append)
    assert len(seen) == plan.effective["selftest"]["count"]
    assert load(tmp_path / "record.json", expect="record").data == record
    return record


def test_selftest_records_every_loop(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    record = self_test(tmp_path, monkeypatch, fake_take(steady(SLOW_STAGE)))
    assert record["verification"]["outcome"] == "verified"
    loops = record["selftest"]["loops"]
    assert [(e["loop"], e["violated"], e["attributed"], e["met"]) for e in loops] == [
        (n, True, "stage", True) for n in range(1, 5)
    ]
    assert [r["verdict"] for r in loops[0]["compliance"]] == ["pass", "fail", "pass"]
    assert [c["loop"] for c in record["captures"]] == [n for n in range(1, 5) for _ in range(9)]


def test_selftest_names_the_loops_that_miss(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Loop 2 has no violation, loop 3 breaks off; the others are met and all are recorded."""
    good, idle = fake_take(steady(SLOW_STAGE)), fake_take(steady(BASE))

    def take(ctx: Context, arm: Mapping[str, Any], place: Place, where: str) -> Taken:
        if place.loop == 3:
            raise FixtureError("start failed")
        chosen = idle if place.loop == 2 else good
        taken: Taken = chosen(ctx, arm, place, where)
        return taken

    record = self_test(tmp_path, monkeypatch, take)
    assert record["verification"]["outcome"] == "rejected"
    assert record["verification"]["reason"].endswith("not met: loop 2, 3")
    assert record["verification"]["reason"].startswith("2 of 4 loops")
    reasons = [e["reason"] for e in record["selftest"]["loops"][1:3]]
    assert reasons == ["no violation", "loop broken off: start failed"]


def test_selftest_with_another_hop_expected_is_not_met(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    wrong = {"expected_hop": "pipe", "count": 1}
    record = self_test(tmp_path, monkeypatch, fake_take(steady(SLOW_STAGE)), selftest=wrong)
    assert record["verification"]["outcome"] == "rejected"


def test_selftest_needs_its_declaration(tmp_path: Path) -> None:
    prof = profile(tmp_path)
    path = manifest(tmp_path, prof)
    data = yaml.safe_load(path.read_text(encoding="utf-8"))
    path.write_text(yaml.safe_dump({k: v for k, v in data.items() if k != "selftest"}))
    with pytest.raises(PlanError, match="no selftest declared"):
        selftest(load_plan(path), tmp_path)


@pytest.mark.parametrize(
    ("declared", "why"),
    [
        ({"expected_hop": "nowhere"}, "'nowhere' is not a hop"),
        ({"expected_component": "nobody"}, "'nobody' is on no hop"),
        ({}, "needs expected_hop or expected_component"),
        ({"expected_outcome": "no verdict", "expected_hop": "stage"}, "no hop, component or band"),
        ({"expected_hop": "stage", "band": {"low": nanos(9), "high": nanos(8)}}, "band is empty"),
    ],
)
def test_a_selftest_that_expects_nothing_checkable_is_refused(
    tmp_path: Path, declared: dict[str, Any], why: str
) -> None:
    path = manifest(tmp_path, profile(tmp_path), selftest={"count": 1, **declared})
    with pytest.raises(PlanError, match=why):
        selftest(load_plan(path), tmp_path)


@pytest.mark.parametrize(
    ("low", "high", "met"), [(700, 700, True), (701, 900, False), (1, 699, False)]
)
def test_the_shift_must_lie_in_the_band(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, low: int, high: int, met: bool
) -> None:
    """The planted shift is 700 ns; both ends of the band belong to it."""
    declared = {
        "expected_hop": "stage",
        "count": 1,
        "band": {"low": nanos(low), "high": nanos(high)},
    }
    record = self_test(tmp_path, monkeypatch, fake_take(steady(SLOW_STAGE)), selftest=declared)
    (entry,) = record["selftest"]["loops"]
    assert (entry["shift_ns"], entry["within_band"], entry["met"]) == (700, met, met)
    assert record["selftest"]["band_ns"] == [low, high]


def unresolved(arm: str, repetition: int) -> Times:
    """Violates, but the control arm varies as much as the candidate shifts."""
    stage = {"control": (200, 210, 390), "candidate": (380, 390, 400)}[arm]
    return (100, stage[repetition - 1], 50)


@pytest.mark.parametrize(
    ("scenario", "reason", "met"),
    [
        (steady((100, 210, 50)), "no violation", True),
        (unresolved, "no shift beyond the noise rule", True),
        (steady(SLOW_STAGE), "every contract passes", False),  # attributed: not a small cause
        (steady((900, 200, 50)), "no declared control", False),  # attributed, then stopped
    ],
)
def test_a_small_cause_must_end_without_attribution(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, scenario: Scenario, reason: str, met: bool
) -> None:
    declared = {"expected_outcome": "no verdict", "count": 1}
    record = self_test(tmp_path, monkeypatch, fake_take(scenario), selftest=declared)
    (entry,) = record["selftest"]["loops"]
    assert entry["reason"].startswith(reason)
    assert entry["met"] is met


def test_a_small_cause_loop_that_breaks_off_is_not_met(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """It ends with no verdict and nothing attributed, but for the wrong reason."""

    def broken(*_args: Any) -> Taken:
        raise FixtureError("start failed")

    declared = {"expected_outcome": "no verdict", "count": 1}
    record = self_test(tmp_path, monkeypatch, broken, selftest=declared)
    (entry,) = record["selftest"]["loops"]
    assert (entry["outcome"], entry["attributed"], entry["met"]) == ("no verdict", None, False)


# a transfer's wait belongs to its consumer, so the control is looked up by component


OWNERS = {"pipe": "worker", "stage": "worker", "tail": "reader"}


def test_the_control_is_the_one_declared_for_the_component(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The pipe into the worker shifts: the worker's control is applied, whatever the hop."""
    monkeypatch.setattr(module, "take", fake_take(steady((900, 200, 50))))
    plan = load_plan(manifest(tmp_path, profile(tmp_path, components=OWNERS)))
    record = loop(plan, tmp_path, RunOptions(environment=env))
    assert record["controls"] == [{"id": "restore", "hop": "pipe", "component": "worker"}]
    assert [a["component"] for a in record["attribution"]] == ["worker", "worker"]
    assert record["verification"]["outcome"] == "verified"


def test_no_declared_control_for_the_component(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(module, "take", fake_take(steady((100, 200, 900))))
    plan = load_plan(manifest(tmp_path, profile(tmp_path, components=OWNERS)))
    record = loop(plan, tmp_path, RunOptions(environment=env))
    assert record["verification"] == {
        "outcome": "no verdict",
        "reason": "no declared control for the hop (tail, component reader)",
    }


@pytest.mark.parametrize(("expected", "met"), [("worker", True), ("reader", False)])
def test_selftest_checks_the_component(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, expected: str, met: bool
) -> None:
    monkeypatch.setattr(module, "take", fake_take(steady(SLOW_STAGE)))
    declared = {"expected_component": expected, "count": 1}
    path = manifest(tmp_path, profile(tmp_path, components=OWNERS), selftest=declared)
    record = selftest(load_plan(path), tmp_path, RunOptions(environment=env))
    (entry,) = record["selftest"]["loops"]
    assert (entry["component"], entry["met"]) == ("worker", met)


def test_cli_loop_and_selftest(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    path = str(manifest(tmp_path, profile(tmp_path)))
    monkeypatch.setattr(module, "take", fake_take(steady(SLOW_STAGE)))
    assert main(["loop", path, "--out", str(tmp_path / "l")]) == 0
    out = capsys.readouterr().out
    assert "attributed: stage" in out
    assert "verification: verified" in out
    assert main(["selftest", path, "--out", str(tmp_path / "s")]) == 0
    assert "loop 4/4: met: attributed stage, shift 700 ns, verified" in capsys.readouterr().out
    monkeypatch.setattr(module, "take", fake_take(steady(BASE)))
    assert main(["loop", path, "--out", str(tmp_path / "l2")]) == 0  # no verdict is an answer
    assert main(["selftest", path, "--out", str(tmp_path / "s2")]) == 1
    assert "not met: loop 1, 2, 3, 4" in capsys.readouterr().out


# known answers for the attribution itself, and planted wrong versions that must miss them


def series(hop: str, control: tuple[int, ...], other: tuple[int, ...]) -> HopSeries:
    return HopSeries(hop, control, other, Fraction(0))


# both hops shift; the longest by far shifts less
SHARE_CASE = (
    series("long", (9000, 9010, 9020), (9100, 9110, 9120)),
    series("short", (100, 110, 120), (600, 610, 620)),
)
# the control arm varies by 500, so a shift of 300 on it means nothing; the other hop is clean
CONTROL_SPREAD_CASE = (
    series("jittery", (100, 300, 600), (590, 600, 610)),
    series("clean", (100, 110, 120), (200, 210, 220)),
)
# the candidate arm varies by 900, the control hardly: a shift of 500 is not resolvable
CANDIDATE_SPREAD_CASE = (
    series("jittery", (100, 110, 120), (200, 610, 1100)),
    series("clean", (100, 110, 120), (200, 210, 220)),
)


@pytest.mark.parametrize(
    ("case", "expected"),
    [(SHARE_CASE, "short"), (CONTROL_SPREAD_CASE, "clean"), (CANDIDATE_SPREAD_CASE, "clean")],
)
def test_known_attributions(case: tuple[HopSeries, ...], expected: str) -> None:
    assert rank([shift_row(s) for s in case]) == expected


def test_planted_ranking_by_share_is_caught(run_loop: Any, monkeypatch: pytest.MonkeyPatch) -> None:
    """The pipe takes most of the time in both arms; only the stage shifted."""

    def by_share(rows: list[dict[str, Any]]) -> str:
        return str(max(rows, key=lambda r: r["other_ns"][1])["hop"])

    assert by_share([shift_row(s) for s in SHARE_CASE]) == "long"
    monkeypatch.setattr(module, "rank", by_share)
    long_pipe = {"control": (300, 50, 50), "candidate": (300, 250, 50)}
    record = run_loop(lambda arm, _n: long_pipe[arm])
    assert record["attribution"][0]["attributed"] == "pipe"  # the right rule says stage


@pytest.mark.parametrize(
    ("planted", "case"),
    [
        (lambda s: s.error, CONTROL_SPREAD_CASE),  # ignores every run-to-run range
        (lambda s: max(s.other) - min(s.other), CONTROL_SPREAD_CASE),  # ignores the control's
        (lambda s: max(s.control) - min(s.control), CANDIDATE_SPREAD_CASE),  # control's only
    ],
)
def test_planted_noise_rules_are_caught(
    monkeypatch: pytest.MonkeyPatch, planted: Any, case: tuple[HopSeries, ...]
) -> None:
    monkeypatch.setattr(module, "noise_bound", planted)
    assert rank([shift_row(s) for s in case]) == "jittery"  # not the known answer


def test_the_stated_error_widens_the_noise_rule() -> None:
    for error, result in ((Fraction(79), "counted"), (Fraction(80), "not resolvable")):
        row = shift_row(HopSeries("h", (100, 110, 120), (200, 210, 220), error))
        assert (row["shift_ns"], row["bound_ns"], row["result"]) == (100, 20 + error, result)
