# SPDX-License-Identifier: Apache-2.0
# Copyright 2026 Lei Zhou
"""A target that stopped running is not measured: refused before the window, a failed check after
it. The data themselves are good every time, so only ``status`` tells the cases apart."""

from __future__ import annotations

import json
from pathlib import Path
from typing import Any

import pytest

from hopbound.cli import main
from hopbound.fixture.conform import conform_profile
from hopbound.fixture.runner import Fixture
from hopbound.instrument.capture import CaptureRefused
from hopbound.instrument.files import load
from hopbound.method.loop import loop, selftest
from hopbound.method.plan import load_plan
from hopbound.method.run import CalibrationFailed, run
from test_method import SHEBANG, fake_options, fake_profile, manifest

STOPPED = "the target was not running at the end of the window"
STATUS = (
    "import json, os\n"
    "log = os.path.join(os.environ['HOPBOUND_RUN_DIR'], 'status-calls')\n"
    "with open(log, 'a') as f:\n"
    "    f.write('x')\n"
    "answers = json.load(open('answers.json'))\n"
    "said = answers[min(os.path.getsize(log), len(answers)) - 1]\n"
    "print(json.dumps({'status': 'ok', **said}))\n"
)
UP, DOWN, SILENT = {"running": True}, {"running": False}, dict[str, Any]()
IDLE = {"condition": "idle", "cause": "none"}


def answering(root: Path, *answers: dict[str, Any]) -> Path:
    """The fake profile (no loads, no causes) whose ``status`` gives these answers in turn."""
    profile = fake_profile(root)
    (profile / "scripts" / "status").write_text(SHEBANG + STATUS, encoding="utf-8")
    (profile / "answers.json").write_text(json.dumps(answers), encoding="utf-8")
    return profile


def one_arm(root: Path, profile: Path) -> Path:
    arms = [{"id": "R0", "condition": "idle"}]
    return manifest(root, profile, arms=arms, loads=[], repetitions=1)


def two_arms(root: Path, profile: Path) -> Path:
    arms = [{"id": "control", **IDLE}, {"id": "candidate", **IDLE}]
    test = {"expected_hop": "b-in-b-out", "count": 1}
    return manifest(root, profile, arms=arms, loads=[], repetitions=3, selftest=test)


def verdicts(out: Path) -> dict[str, str]:
    rows = json.loads((out / "compliance.json").read_text(encoding="utf-8"))["compliance"]
    return {r["condition"]: r["verdict"] for r in rows}


@pytest.mark.parametrize("answers", [(UP, UP), (SILENT, SILENT), (UP, SILENT)])
def test_a_running_target_or_one_that_does_not_say_is_measured(
    tmp_path: Path, answers: tuple[dict[str, Any], ...]
) -> None:
    out = tmp_path / "out"
    profile = answering(tmp_path, *answers)
    record = run(load_plan(one_arm(tmp_path, profile)), out, fake_options())
    assert record["captures"][0]["calibration"] == {"verdict": "ok", "reasons": []}
    assert verdicts(out)["idle"] == "pass"
    assert (out / "R0-r1/target/status-calls").read_text(encoding="utf-8") == "xx"


def test_down_before_the_window_refuses_it(tmp_path: Path) -> None:
    out = tmp_path / "out"
    plan = load_plan(one_arm(tmp_path, answering(tmp_path, DOWN)))
    with pytest.raises(CaptureRefused, match="the target is not running; window not opened"):
        run(plan, out, fake_options())
    assert not (out / "R0-r1" / "bundle").exists()
    assert not (out / "record.json").exists()


def test_down_after_the_window_is_a_failed_check(tmp_path: Path) -> None:
    out = tmp_path / "out"
    plan = load_plan(one_arm(tmp_path, answering(tmp_path, UP, DOWN)))
    with pytest.raises(CalibrationFailed, match=STOPPED):
        run(plan, out, fake_options())
    calibration = load(out / "R0-r1/bundle/bundle.json", expect="bundle").data["calibration"]
    assert (calibration["verdict"], calibration["reasons"]) == ("fail", [STOPPED])
    assert verdicts(out)["idle"] == "failed check"
    assert not (out / "R0-r1" / "ledger.jsonl").exists()
    assert not (out / "record.json").exists()


def test_a_loop_on_a_target_that_went_down_ends_without_a_verdict(tmp_path: Path) -> None:
    plan = load_plan(two_arms(tmp_path, answering(tmp_path, UP, DOWN)))
    (tmp_path / "out").mkdir()
    with pytest.raises(CalibrationFailed, match=STOPPED):
        loop(plan, tmp_path / "out", fake_options())
    assert verdicts(tmp_path / "out") == {"idle": "failed check", "busy": "incomplete"}
    assert not (tmp_path / "out" / "record.json").exists()


def test_a_self_test_records_the_loop_as_no_verdict_and_not_met(tmp_path: Path) -> None:
    plan = load_plan(two_arms(tmp_path, answering(tmp_path, UP, DOWN)))
    (entry,) = selftest(plan, tmp_path / "out", fake_options())["selftest"]["loops"]
    assert (entry["outcome"], entry["attributed"], entry["met"]) == ("no verdict", None, False)
    assert STOPPED in entry["reason"]
    assert {r["condition"]: r["verdict"] for r in entry["compliance"]}["idle"] == "failed check"


@pytest.mark.parametrize(
    ("answers", "code", "said"),
    [((UP, UP), 0, "calibration: degraded"), ((DOWN,), 1, "not running"), ((UP, DOWN), 0, STOPPED)],
)
def test_the_capture_verb_asks_too(
    tmp_path: Path,
    capsys: pytest.CaptureFixture[str],
    answers: tuple[dict[str, Any], ...],
    code: int,
    said: str,
) -> None:
    """Here the window is the host's own clock, so the recorded edges lie outside it: silent."""
    profile, run_dir = answering(tmp_path, *answers), tmp_path / "target"
    fixture = Fixture.load(profile)
    assert fixture is not None
    assert fixture.run("start", (), run_dir).ok
    where = ["--out", str(tmp_path / "b"), "--run-dir", str(run_dir)]
    assert main(["capture", str(profile), "--for", "0.01", *where]) == code
    printed = capsys.readouterr()
    assert said in printed.out + printed.err
    if answers == (UP, DOWN):
        assert "calibration: fail" in printed.out
        assert main(["ledger", str(tmp_path / "b")]) == 1  # no ledger from it


def test_conform_asks_too(tmp_path: Path) -> None:
    fixture = Fixture.load(answering(tmp_path, DOWN))
    assert fixture is not None
    results = {r.item: r for r in conform_profile(fixture, tmp_path / "run")}
    assert "the target is not running" in results["checksums-verify"].detail["error"]


# ``running`` that is there but neither true nor false: a faulty fixture, never "does not say"


UNUSABLE = ["false", "true", 0, 1, None, []]


@pytest.mark.parametrize("value", UNUSABLE, ids=repr)
def test_an_unusable_answer_before_the_window_refuses_it(tmp_path: Path, value: Any) -> None:
    plan = load_plan(one_arm(tmp_path, answering(tmp_path, {"running": value})))
    said = f"reports running: {json.dumps(value)}, neither true nor false; window not opened"
    with pytest.raises(CaptureRefused) as refused:
        run(plan, tmp_path / "out", fake_options())
    assert said in str(refused.value)
    assert not (tmp_path / "out" / "R0-r1" / "bundle").exists()


@pytest.mark.parametrize("value", UNUSABLE, ids=repr)
def test_an_unusable_answer_after_the_window_is_a_failed_check(tmp_path: Path, value: Any) -> None:
    out = tmp_path / "out"
    plan = load_plan(one_arm(tmp_path, answering(tmp_path, UP, {"running": value})))
    with pytest.raises(CalibrationFailed, match="neither true nor false"):
        run(plan, out, fake_options())
    calibration = load(out / "R0-r1/bundle/bundle.json", expect="bundle").data["calibration"]
    assert calibration["verdict"] == "fail"
    assert verdicts(out)["idle"] == "failed check"


# ``hopbound capture`` undoes what it did, whatever fails after the window


CALLS = (
    "import json, os, sys\n"
    "call = ' '.join([os.path.basename(sys.argv[0]), *sys.argv[1:]])\n"
    "with open(os.path.join(os.environ['HOPBOUND_RUN_DIR'], 'calls.txt'), 'a') as f:\n"
    "    f.write(call + '\\n')\n"
    "failing = call in json.load(open('failing.json'))\n"
    "print(json.dumps({'status': 'error' if failing else 'ok', 'call': call}))\n"
)


@pytest.mark.parametrize(
    ("after", "failing", "first"),
    [
        ({"status": "error"}, [], "hopbound capture: status : {"),
        ({"status": "error"}, ["stop"], "hopbound capture: status : {"),
        (UP, ["load cpu idle"], "hopbound capture: load cpu idle: {"),
    ],
)
def test_the_capture_verb_winds_down_whatever_fails_after_the_window(
    tmp_path: Path,
    capsys: pytest.CaptureFixture[str],
    after: dict[str, Any],
    failing: list[str],
    first: str,
) -> None:
    profile, run_dir = answering(tmp_path, UP, after), tmp_path / "target"
    fixture = Fixture.load(profile)
    assert fixture is not None
    assert fixture.run("start", (), run_dir).ok
    for verb in ("load", "stop"):
        (profile / "scripts" / verb).write_text(SHEBANG + CALLS, encoding="utf-8")
    (profile / "failing.json").write_text(json.dumps(failing), encoding="utf-8")
    probes = (profile / "probes.yaml").read_text(encoding="utf-8")
    probes = probes.replace("source: edges,", "source: edges, finalized_by: stop,")
    (profile / "probes.yaml").write_text(probes, encoding="utf-8")
    where = ["--out", str(tmp_path / "b"), "--run-dir", str(run_dir)]
    loads = ["--load", "cpu:high", "--load", "mem:high"]
    assert main(["capture", str(profile), "--for", "0.01", *where, *loads]) == 1
    calls = (run_dir / "calls.txt").read_text(encoding="utf-8").splitlines()
    assert calls == ["load cpu high", "load mem high", "load cpu idle", "load mem idle", "stop"]
    said = capsys.readouterr().err.splitlines()
    assert said[-1].startswith(first)
    for step in failing:  # a failure of the undoing itself is never silent
        assert any(x.startswith("hopbound capture: after the window: ") and step in x for x in said)
