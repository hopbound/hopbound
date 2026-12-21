# SPDX-License-Identifier: Apache-2.0
# Copyright 2026 Lei Zhou
"""Arms with a cause, a control and aggressors: order of actions, undoing them, the evidence that
an aggressor ran, contract resolution, and compliance written by ``run`` and by ``comply``."""

from __future__ import annotations

import itertools
import json
from pathlib import Path
from typing import Any

import pytest
import yaml

from hopbound.cli import main
from hopbound.fixture.runner import FixtureError
from hopbound.instrument.files import HopboundFileError, load
from hopbound.method.plan import PlanError, load_plan
from hopbound.method.run import CalibrationFailed, Place, Reading, positivity, prepare, run, take
from instrument_support import env
from test_method import SHEBANG, fake_options, fake_profile, manifest

LOG = (
    "import json, os, sys, time\n"
    "run = os.environ['HOPBOUND_RUN_DIR']\n"
    "verb = os.path.basename(sys.argv[0])\n"
    "with open(os.path.join(run, 'calls.txt'), 'a') as f:\n"
    "    f.write(' '.join([verb, *sys.argv[1:]]) + '\\n')\n"
    "mode = open('mode').read()\n"
    "failing = verb == 'revert' and 'revert-fails' in mode\n"
    "print(json.dumps({'status': 'error' if failing else 'ok'}))\n"
)
# usage grows far above any floor (or not at all), the counter moves while a cause is injected
STATUS = (
    "import json, os, time\n"
    "log = os.path.join(os.environ['HOPBOUND_RUN_DIR'], 'calls.txt')\n"
    "calls = open(log).read().split('\\n') if os.path.exists(log) else []\n"
    "mode = open('mode').read()\n"
    "count = lambda verb: sum(c.startswith(verb) for c in calls)\n"
    "with open(log, 'a') as f:\n"
    "    f.write('status\\n')\n"
    "used = 0 if 'silent' in mode else 1000 * time.monotonic_ns()\n"
    "loads = [{'unit': 'u1', 'kind': 'cpu', 'level': 'high', 'cpu_usage_ns': used}]\n"
    "cause = calls.count('inject stage slow') > calls.count('revert stage slow')\n"
    "held = calls.count('apply restore') > calls.count('revert restore')\n"
    "works = cause and not held and 'read-back-only' not in mode\n"
    "moved = count('status') if works else 7\n"
    "print(json.dumps({'status': 'ok', 'state': {'quota': cause and not held, 'loads': loads},\n"
    "                  'parts': {'stage': {'throttled': moved}}}))\n"
)
DESCRIBE = (
    "import json\n"
    "print(json.dumps({'status': 'ok', 'target': {'name': 'fake', 'version': '0'},"
    " 'integration_level': 'cooperative', 'environment': {'online_cpus': 4}}))\n"
)
EFFECT = {"part": "stage", "counter": "throttled"}


def acting_profile(root: Path, mode: str = "", per_cpu: float = 0.5) -> Path:
    """The fake profile with loads, a cause and a control whose scripts log their calls."""
    profile = fake_profile(root)
    fixture = yaml.safe_load((profile / "fixture.yaml").read_text(encoding="utf-8"))
    scripts = {v: LOG for v in ("load", "inject", "apply", "revert", "stop")}
    for verb, body in {**scripts, "status": STATUS, "describe": DESCRIBE}.items():
        path = profile / "scripts" / verb
        path.write_text(SHEBANG + body, encoding="utf-8")
        path.chmod(0o755)
        fixture["actions"][verb] = {"script": f"scripts/{verb}"}
    fixture["loads"] = [
        {"id": "cpu", "levels": ["idle", "high"], "nominal": {"high": {"per_cpu": per_cpu}}}
    ]
    fixture["injections"] = [{"point": "stage", "kind": "slow", "effect": EFFECT}]
    fixture["controls"] = [{"id": "restore", "hop": "b-in-b-out"}]
    (profile / "fixture.yaml").write_text(yaml.safe_dump(fixture), encoding="utf-8")
    (profile / "mode").write_text(mode, encoding="utf-8")
    return profile


ARM = {"id": "R1", "condition": "busy", "cause": "stage slow", "load": {"cpu": "high"}}


def take_one(tmp_path: Path, profile: Path, control: str | None = None) -> dict[str, Any]:
    plan = load_plan(manifest(tmp_path, profile, arms=[ARM], repetitions=1))
    ctx = prepare(plan, tmp_path / "out", fake_options())
    return take(ctx, ARM, Place(1, control=control), "x").entry


def calls(tmp_path: Path) -> list[str]:
    text = (tmp_path / "out" / "x" / "target" / "calls.txt").read_text(encoding="utf-8")
    return text.splitlines()


def test_cause_and_control_are_applied_and_undone_in_reverse(tmp_path: Path) -> None:
    entry = take_one(tmp_path, acting_profile(tmp_path), control="restore")
    assert calls(tmp_path) == [
        "load cpu high",
        "inject stage slow",
        "apply restore",
        "status",
        "status",
        "revert restore",
        "revert stage slow",
        "stop",
    ]
    assert (entry["cause"], entry["control"], entry["condition"]) == (
        "stage slow",
        "restore",
        "busy",
    )


def test_undone_and_stopped_when_the_capture_fails(tmp_path: Path) -> None:
    profile = acting_profile(tmp_path)
    plan = load_plan(manifest(tmp_path, profile, arms=[ARM], repetitions=1))
    options = fake_options()

    def broken() -> dict[str, Any]:
        raise HopboundFileError("no environment")

    ctx = prepare(plan, tmp_path / "out", options)
    options.seams.environment = broken
    with pytest.raises(HopboundFileError, match="no environment"):
        take(ctx, ARM, Place(1), "x")
    assert calls(tmp_path)[-2:] == ["revert stage slow", "stop"]


def test_stop_runs_even_when_a_revert_fails(tmp_path: Path) -> None:
    with pytest.raises(FixtureError, match="revert stage slow failed"):
        take_one(tmp_path, acting_profile(tmp_path, "revert-fails"))
    assert calls(tmp_path)[-2:] == ["revert stage slow", "stop"]


@pytest.mark.parametrize(
    ("per_cpu", "holds"),
    [(0.5, True), (1.0, True), (1.01, False)],  # floors 1.0, 2.0 and 2.02 CPUs, on 4 CPUs
)
def test_positivity_holds_at_half_the_nominal(tmp_path: Path, per_cpu: float, holds: bool) -> None:
    """A load that used 2 CPU-seconds in one second."""
    plan = load_plan(manifest(tmp_path, acting_profile(tmp_path, per_cpu=per_cpu)))
    ctx = prepare(plan, tmp_path / "out", fake_options())

    def reading(at_ns: int, used: int, unit: str = "u1") -> Reading:
        entry = {"unit": unit, "kind": "cpu", "level": "high", "cpu_usage_ns": used}
        return Reading(at_ns, {"state": {"loads": [entry]}})

    before, after = reading(10**9, 5), reading(2 * 10**9, 2 * 10**9 + 5)
    (found,) = positivity(ctx, {"cpu": "high"}, before, after)
    assert (found["rate"], found["floor"]) == (2.0, pytest.approx(per_cpu * 2))
    assert found["holds"] is holds
    assert ("reason" in found) is not holds
    # a load that was restarted in between is another scope: no evidence over the window
    for other in (reading(2 * 10**9, 10**12, unit="u2"), Reading(2 * 10**9, {})):
        (found,) = positivity(ctx, {"cpu": "high"}, before, other)
        assert found["holds"] is False
        assert "on both sides of the window" in found["reason"]


def test_no_nominal_is_no_evidence(tmp_path: Path) -> None:
    profile = acting_profile(tmp_path)
    fixture = yaml.safe_load((profile / "fixture.yaml").read_text(encoding="utf-8"))
    del fixture["loads"][0]["nominal"]
    (profile / "fixture.yaml").write_text(yaml.safe_dump(fixture), encoding="utf-8")
    (found,) = take_one(tmp_path, profile)["positivity"]
    assert found == {
        "load": "cpu",
        "level": "high",
        "holds": False,
        "reason": "no nominal CPU use declared",
    }


def test_a_silent_aggressor_makes_the_row_incomplete(tmp_path: Path) -> None:
    """The load's scope is there, but uses no CPU over the window."""
    profile = acting_profile(tmp_path, "silent")
    out = tmp_path / "out"
    record = run(
        load_plan(manifest(tmp_path, profile, arms=[ARM], repetitions=1)), out, fake_options()
    )
    (busy,) = [r for r in record["compliance"] if r["condition"] == "busy"]
    assert busy["verdict"] == "incomplete"
    assert busy["reasons"] == ["aggressor silent: cpu high in R1 r1 (0.000 CPU used, floor 1.000)"]


def test_the_targets_own_counters_are_recorded(tmp_path: Path) -> None:
    assert take_one(tmp_path, acting_profile(tmp_path))["parts"] == {"stage": {"throttled": 1}}


# compliance written by run, and recomputed by comply


def test_run_and_comply_write_the_same_compliance(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    profile = acting_profile(tmp_path)
    arms = [{"id": "R0", "condition": "idle"}, ARM]
    path, out = manifest(tmp_path, profile, arms=arms), tmp_path / "out"
    record = run(load_plan(path), out, fake_options())
    assert [(r["condition"], r["verdict"], r["n"]) for r in record["compliance"]] == [
        ("idle", "pass", 2),
        ("busy", "pass", 2),
    ]
    written = (out / "compliance.json").read_bytes()
    (out / "compliance.json").unlink()
    assert main(["comply", str(out)]) == 0
    assert (out / "compliance.json").read_bytes() == written
    assert "note:" not in capsys.readouterr().out
    # another contract file, after the data: checked, and said so
    other = tmp_path / "other.yaml"
    text = (profile / "contracts.yaml").read_text(encoding="utf-8")
    other.write_text(text.replace("value: 1000", "value: 200"), encoding="utf-8")
    assert main(["comply", str(out / "record.json"), "--contracts", str(other)]) == 0
    printed = capsys.readouterr().out
    assert "note: these contracts were not part of the profile" in printed
    assert printed.count("fail          fake-budget") == 2


def test_comply_refuses_a_changed_ledger(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    profile = acting_profile(tmp_path)
    out = tmp_path / "out"
    run(load_plan(manifest(tmp_path, profile, repetitions=1)), out, fake_options())
    ledger = out / "R0-r1" / "ledger.jsonl"
    ledger.write_text(ledger.read_text(encoding="utf-8").replace("300", "30"), encoding="utf-8")
    assert main(["comply", str(out)]) == 1
    assert "checksum of R0-r1/ledger.jsonl does not verify" in capsys.readouterr().err
    ledger.unlink()
    assert main(["comply", str(out)]) == 1
    assert "ledger.jsonl missing" in capsys.readouterr().err


def test_a_failed_calibration_writes_failed_check_rows_and_no_record(tmp_path: Path) -> None:
    options = fake_options()
    envs = itertools.cycle([env(), env(kernel="other")])
    options.seams.environment = lambda: next(envs)
    arms = [{"id": "R0", "condition": "idle"}]
    plan = load_plan(manifest(tmp_path, fake_profile(tmp_path), arms=arms))
    with pytest.raises(CalibrationFailed, match="calibration verdict fail"):
        run(plan, tmp_path / "out", options)
    rows = json.loads((tmp_path / "out" / "compliance.json").read_text(encoding="utf-8"))
    assert [(r["condition"], r["verdict"]) for r in rows["compliance"]] == [
        ("idle", "failed check"),
        ("busy", "incomplete"),
    ]
    assert not (tmp_path / "out" / "record.json").exists()


# refusals before any action


def test_unresolved_and_retired_contracts_are_refused(tmp_path: Path) -> None:
    profile = fake_profile(tmp_path)
    unknown = manifest(tmp_path, profile, decision={"pass": [{"contract": "nobody"}]})
    with pytest.raises(HopboundFileError, match="no contract 'nobody'"):
        load_plan(unknown)
    data = load(profile / "contracts.yaml").data
    data["contracts"][0]["status"] = "retired"
    (profile / "contracts.yaml").write_text(yaml.safe_dump(data), encoding="utf-8")
    with pytest.raises(HopboundFileError, match="contract 'fake-budget' is retired"):
        load_plan(manifest(tmp_path, profile))
    (profile / "contracts.yaml").unlink()
    with pytest.raises(HopboundFileError, match=r"contracts\.yaml: cannot read"):
        load_plan(manifest(tmp_path, profile))


@pytest.mark.parametrize(
    "arm",
    [
        {"id": "R0", "condition": "idle", "load": {"cpu": "high"}},
        {"id": "R0", "condition": "busy"},
        {"id": "R0", "condition": "busy", "load": {"cpu": "idle"}},
    ],
)
def test_an_arm_must_run_its_conditions_aggressors(tmp_path: Path, arm: dict[str, Any]) -> None:
    with pytest.raises(PlanError, match="declares condition"):
        load_plan(manifest(tmp_path, fake_profile(tmp_path), arms=[arm]))


def test_an_undeclared_cause_is_refused(tmp_path: Path) -> None:
    arms = [{"id": "R0", "cause": "stage slow"}]
    plan = load_plan(manifest(tmp_path, fake_profile(tmp_path), arms=arms))
    with pytest.raises(PlanError, match="the fixture declares no 'stage slow'"):
        prepare(plan, tmp_path / "out", fake_options())
