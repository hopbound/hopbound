# SPDX-License-Identifier: Apache-2.0
# Copyright 2026 Lei Zhou
"""The presence runner on a fake target: one capture per start, what fails a check, the result."""

from __future__ import annotations

import json
from pathlib import Path
from typing import Any

import pytest
import yaml
from test_method import SHEBANG, fake_profile, manifest

from hopbound.cli import main
from hopbound.fixture.conform import FIXTURE_ITEMS, Session, run_items
from hopbound.fixture.runner import Fixture, FixtureError
from hopbound.instrument.files import HopboundFileError, load
from hopbound.method.plan import PlanError, load_plan
from hopbound.method.presence import presence
from hopbound.method.run import RunOptions, run

# Every verb: note the call, then act. `up` holds the fake target's state.
COMMON = (
    "import json, os, sys, time\n"
    "run = os.environ['HOPBOUND_RUN_DIR']\n"
    "verb = os.path.basename(sys.argv[0])\n"
    "with open(os.path.join(run, 'calls.txt'), 'a') as f:\n"
    "    f.write(' '.join([verb, *sys.argv[1:]]) + '\\n')\n"
    "up = os.path.join(run, 'up')\n"
    "now = lambda: time.clock_gettime_ns(time.CLOCK_MONOTONIC)\n"
    "def edge(name, n):\n"
    "    with open(os.path.join(run, name), 'a') as f:\n"
    "        f.write(json.dumps({'edge': n, 't': now(), 'clock': 'host-mono'}) + '\\n')\n"
    "def note(probe, line):\n"
    "    with open(os.path.join(run, probe + '.jsonl'), 'a') as f:\n"
    "        f.write(json.dumps({'t': now(), 'line': line}) + '\\n')\n"
    "def header(probe):\n"
    "    with open(os.path.join(run, probe + '.jsonl'), 'w') as f:\n"
    "        f.write(json.dumps({'clock_source': 'CLOCK_MONOTONIC'}) + '\\n')\n"
    "def say(**data):\n"
    "    print(json.dumps({'status': 'ok', **data}))\n"
)
BODIES = {
    "describe": (
        "say(target={'name': 'fake', 'version': '0'}, integration_level='cooperative',"
        " verbs=['start'], environment={'binaries': {'prog': '/nonexistent'}})\n"
    ),
    "reset": "say()\n",
    "start": "header('p-log'); header('p-other')\n"
    "edge('in.jsonl', 0); edge('out.jsonl', 0); open(up, 'w').close(); say()\n",
    "stop": "os.path.exists(up) and os.remove(up); say()\n",
    "status": "there = os.path.exists(up); say(running=there, one='up' if there else 'down')\n",
    "stimulate": "note('p-log', 'fine'); note('p-other', 'fine')\n"
    "edge('in.jsonl', 1); edge('out.jsonl', 1); say(steps=[], sent=1)\n",
    "inject": "say()\n",
    "revert": "say()\n",
}
LOG_PROBES = [
    {
        "id": name,
        "domain": "timer",
        "source": "stamped-lines",
        "finalized_by": "stop",
        "args": {
            "file": f"{name}.jsonl",
            "clock_source": "CLOCK_MONOTONIC",
            "patterns": {"x": "x marks", "fine": "fine"},
        },
    }
    for name in ("p-log", "p-other")
]
QUIET = {
    "kind": "no_match",
    "probe": "p-log",
    "pattern": "x",
    "alive": {"pattern": "fine", "every_s": 90},
}
A1: dict[str, Any] = {
    "id": "A1",
    "capability": "lifecycle",
    "steps": [
        {"action": "start"},
        {"action": "stimulate"},
        {"action": "status"},
        {"action": "stop"},
        {"repeat": 2},
    ],
    "expect": [{"kind": "status_reports", "up": ["one"]}],
    "timeout_s": 100,
}
INJECTIONS = [
    {"point": "ecu", "kind": "stop"},
    {"point": "gauge", "kind": "stop", "revertible": False, "once_per_run": True},
]


def profile_with(root: Path, *checks: dict[str, Any], **bodies: str) -> Path:
    """The fake profile of test_method with presence checks and stateful verbs."""
    profile = fake_profile(root)
    fixture: dict[str, Any] = {"schema": "hopbound/fixture/v0", "actions": {}}
    for verb, body in {**BODIES, **bodies}.items():
        path = profile / "scripts" / verb
        path.write_text(SHEBANG + COMMON + body, encoding="utf-8")
        path.chmod(0o755)
        fixture["actions"][verb] = {"script": f"scripts/{verb}"}
    fixture["injections"] = INJECTIONS
    (profile / "fixture.yaml").write_text(yaml.safe_dump(fixture), encoding="utf-8")
    probes = yaml.safe_load((profile / "probes.yaml").read_text(encoding="utf-8"))
    probes["probes"] += LOG_PROBES
    (profile / "probes.yaml").write_text(yaml.safe_dump(probes), encoding="utf-8")
    declared = {"schema": "hopbound/presence/v0", "checks": list(checks)}
    (profile / "presence.yaml").write_text(yaml.safe_dump(declared), encoding="utf-8")
    return profile


def calls(run_dir: Path) -> list[str]:
    return (run_dir / "target" / "calls.txt").read_text(encoding="utf-8").splitlines()


def changed(base: dict[str, Any], **fields: Any) -> dict[str, Any]:
    return {**base, **fields}


def test_a_passing_check_two_cycles_and_the_result_file(tmp_path: Path) -> None:
    out = tmp_path / "out"
    result = presence(profile_with(tmp_path, A1), out)
    (one,) = result["checks"]
    assert (one["status"], one["reasons"]) == ("pass", [])
    assert [i["cycle"] for i in one["items"]] == [1, 2]
    assert load(out / "presence.json", expect="presence-result").data == result
    assert not (out / "record.json").exists()
    assert not list(out.rglob("ledger.jsonl"))
    assert result["provenance"]["tags"] == ["virtual"]
    host = load(out / "host.json", expect="host").data
    assert [b["name"] for b in host["binaries"]][-1] == "prog"  # named by describe
    assert [c["bundle"] for c in one["captures"]] == ["A1/c1/bundle", "A1/c2/bundle"]
    for capture in one["captures"]:
        load(out / capture["bundle"] / "bundle.json", expect="bundle")
        assert [a["action"] for a in capture["actions"]] == ["start", "stimulate", "status", "stop"]
        assert all(a["start_ns"] <= a["end_ns"] for a in capture["actions"])
    assert calls(out / "A1" / "c1") == [
        *("reset", "start", "status", "stimulate", "status", "status", "stop", "status")
    ]


def test_action_times_are_on_the_window_s_clock(tmp_path: Path) -> None:
    out = tmp_path / "out"
    (one,) = presence(profile_with(tmp_path, A1), out)["checks"]
    taken = one["captures"][0]
    window = load(out / taken["bundle"] / "bundle.json", expect="bundle").data["window"]
    start, stimulate, status, stop = taken["actions"]
    assert start["end_ns"] <= window["start_ns"] <= stimulate["start_ns"]
    assert status["end_ns"] <= window["end_ns"] <= stop["start_ns"]


def test_checks_with_the_same_steps_share_one_run(tmp_path: Path) -> None:
    other = changed(A1, id="A2", expect=[QUIET])
    apart = changed(A1, id="A3", steps=A1["steps"][:-1])
    out = tmp_path / "out"
    result = presence(profile_with(tmp_path, A1, apart, other), out)
    assert [(c["id"], c["status"]) for c in result["checks"]] == [
        ("A1", "pass"),
        ("A3", "pass"),
        ("A2", "pass"),
    ]
    assert result["checks"][0]["captures"] == result["checks"][2]["captures"]
    assert sorted(p.name for p in out.iterdir() if p.is_dir()) == ["A1-A2", "A3", "describe"]


def test_one_check_alone(tmp_path: Path) -> None:
    profile = profile_with(tmp_path, A1, changed(A1, id="A2"))
    result = presence(profile, tmp_path / "out", only="A2")
    assert [c["id"] for c in result["checks"]] == ["A2"]
    with pytest.raises(PlanError, match="no check 'A9'"):
        presence(profile, tmp_path / "other", only="A9")


ERROR = "print(json.dumps({'status': 'error', 'error': 'broken'}))\n"


@pytest.mark.parametrize(
    ("bodies", "reason"),
    [
        ({"start": ERROR}, "cycle 1: start failed: broken"),
        ({"stimulate": ERROR}, "cycle 1: stimulate failed: broken"),
        ({"stop": ERROR}, "cycle 1: stop failed: broken"),
        ({"reset": ERROR}, "cycle 1: reset failed: broken"),
        ({"stop": "say()\n"}, "cycle 1: the target still runs after stop"),
        (
            {"status": "say(running=os.path.exists(up), one='down')\n"},
            "cycle 1: status_reports: not up: one",
        ),
        (
            {"stimulate": BODIES["stimulate"].replace("say(", "os.remove(up); say(")},
            "cycle 1: calibration verdict fail: the target was not running at the end",
        ),
    ],
)
def test_what_fails_a_check_whatever_it_expects(
    tmp_path: Path, bodies: dict[str, str], reason: str
) -> None:
    out = tmp_path / "out"
    (one,) = presence(profile_with(tmp_path, A1, **bodies), out)["checks"]
    assert one["status"] == "fail"
    assert any(r.startswith(reason) for r in one["reasons"]), one["reasons"]
    ran = calls(out / "A1" / "c1")
    assert ran.count("stop") == 1  # whatever failed, the target was stopped, once


def test_loss_fails_only_the_checks_that_use_the_probe(tmp_path: Path) -> None:
    rubbish = "open(os.path.join(run, 'p-log.jsonl'), 'a').write('rubbish\\n'); "
    uses = changed(A1, id="A2", expect=[*A1["expect"], QUIET])
    other = changed(A1, id="A3", expect=[{**QUIET, "probe": "p-other"}])
    profile = profile_with(tmp_path, A1, uses, other, stimulate=rubbish + BODIES["stimulate"])
    by_id = {c["id"]: c for c in presence(profile, tmp_path / "out")["checks"]}
    assert {i: c["status"] for i, c in by_id.items()} == {"A1": "pass", "A2": "fail", "A3": "pass"}
    lost = "instrument loss: p-log 1"
    assert by_id["A2"]["reasons"] == [f"cycle 1: {lost}", f"cycle 2: {lost}"]
    for one in by_id.values():  # reported whatever the check uses
        assert all(lost in capture["report"] for capture in one["captures"])


def test_a_step_that_fails_ends_the_steps_but_keeps_the_capture(tmp_path: Path) -> None:
    out = tmp_path / "out"
    (one,) = presence(profile_with(tmp_path, A1, stimulate=ERROR), out)["checks"]
    actions = [(a["action"], a["ok"]) for a in one["captures"][0]["actions"]]
    assert actions == [("start", True), ("stimulate", False), ("stop", True)]


def test_the_time_limit(tmp_path: Path) -> None:
    waits = [{"action": "start"}, {"wait_s": 30}, {"action": "status"}, {"action": "stop"}]
    slow = changed(A1, steps=waits, timeout_s=0.5)
    (one,) = presence(profile_with(tmp_path, slow), tmp_path / "out")["checks"]
    assert "time is up" in one["reasons"]
    assert "status_reports: no status action ran" in one["reasons"]


def steps(*inside: dict[str, Any]) -> list[dict[str, Any]]:
    return [{"action": "start"}, *inside, {"action": "stop"}]


def cause(verb: str, point: str) -> dict[str, Any]:
    return {"action": verb, "args": [point, "stop"]}


AFTER = {
    "kind": "match_within",
    "probe": "p-in",
    "pattern": "x",
    "after": {"step": "inject"},
    "within_s": 1,
}


@pytest.mark.parametrize(
    ("fields", "reason"),
    [
        ({"steps": [{"action": "status"}, {"action": "stop"}]}, "must begin with start"),
        ({"steps": steps({"action": "start"})}, "hold no other"),
        ({"steps": steps({"repeat": 2})}, "repeat is only allowed as the last step"),
        ({"steps": steps(cause("inject", "nothing"))}, "no injection 'nothing stop'"),
        ({"steps": steps(cause("inject", "gauge"), cause("inject", "gauge"))}, "once per run"),
        ({"steps": steps(cause("revert", "gauge"))}, "declared not revertible"),
        ({"expect": [AFTER]}, "no single step 'inject'"),
        ({"expect": [{**QUIET, "probe": "p-lgo"}]}, "no_match: the profile has no probe 'p-lgo'"),
        ({"expect": [{**QUIET, "pattern": "y"}]}, "probe p-log declares no pattern 'y'"),
        (
            {"expect": [{**QUIET, "alive": {"pattern": "fnie", "every_s": 1}}]},
            "probe p-log declares no pattern 'fnie'",
        ),
        (
            {"expect": [{"kind": "steps_seen", "probe": "p-in", "boundary": "b-out"}]},
            "steps_seen: probe p-in serves no boundary 'b-out'",
        ),
        (
            {"steps": steps(cause("inject", "ecu"), cause("inject", "ecu")), "expect": [AFTER]},
            "no single step 'inject'",
        ),
    ],
)
def test_what_cannot_run_or_be_judged_is_refused_before_any_action(
    tmp_path: Path, fields: dict[str, Any], reason: str
) -> None:
    profile = profile_with(tmp_path, changed(A1, **fields))
    with pytest.raises(PlanError, match=reason):
        presence(profile, tmp_path / "out")
    assert not (tmp_path / "out").exists()


def test_refusals_of_the_profile(tmp_path: Path) -> None:
    twice = profile_with(tmp_path / "a", A1, A1)
    with pytest.raises(PlanError, match="same id"):
        presence(twice, tmp_path / "out")
    bare = profile_with(tmp_path / "b", A1)
    (bare / "fixture.yaml").unlink()
    with pytest.raises(PlanError, match=r"no fixture\.yaml"):
        presence(bare, tmp_path / "out")
    missing = profile_with(tmp_path / "c", A1)
    fixture = yaml.safe_load((missing / "fixture.yaml").read_text(encoding="utf-8"))
    del fixture["actions"]["stimulate"]
    (missing / "fixture.yaml").write_text(yaml.safe_dump(fixture), encoding="utf-8")
    with pytest.raises(PlanError, match="does not offer stimulate"):
        presence(missing, tmp_path / "out")
    broken = profile_with(tmp_path / "d", A1, describe=ERROR)
    with pytest.raises(FixtureError, match="describe failed: broken"):
        presence(broken, tmp_path / "out")


def test_cli_presence_exit_status_and_lines(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    good = profile_with(tmp_path / "a", A1)
    assert main(["presence", str(good), "--out", str(tmp_path / "o1")]) == 0
    said = capsys.readouterr().out
    assert "A1: PASS  lifecycle" in said
    assert "cycle 1: " in said and "(operational, not a result)" in said
    bad = profile_with(tmp_path / "b", A1, stimulate=ERROR)
    argv = ["presence", str(bad), "--check", "A1", "--runs-dir", str(tmp_path / "runs")]
    assert main(argv) == 1
    assert "A1: FAIL" in capsys.readouterr().out
    (made,) = (tmp_path / "runs").iterdir()
    assert json.loads((made / "presence.json").read_text())["checks"][0]["status"] == "fail"


# Injections that cannot be reverted


def test_conform_skips_the_round_trip_of_an_injection_that_cannot_be_reverted(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    body = "k = os.path.join(run, 'on')\n"
    profile = profile_with(
        tmp_path,
        A1,
        inject=body + "open(k, 'w').close(); say()\n",
        revert=body + "os.remove(k); say()\n",
        status=body + "n = int(open(up).read() or 0) + os.path.exists(k)\n"
        "open(up, 'w').write(str(n)); say(running=True, parts={'ecu': {'n': n}})\n",
    )
    fixture_file = profile / "fixture.yaml"
    declared = yaml.safe_load(fixture_file.read_text(encoding="utf-8"))
    declared["injections"][0]["effect"] = {"part": "ecu", "counter": "n"}
    fixture_file.write_text(yaml.safe_dump(declared), encoding="utf-8")
    items = tuple(i for i in FIXTURE_ITEMS if i[0] == "inject-revert-round-trip")

    def result() -> Any:
        fixture = Fixture.load(profile)
        assert fixture is not None
        return run_items(Session(fixture, tmp_path / "t", sleep=lambda _s: None), items, "fixture")[
            0
        ]

    line = "gauge stop: skipped round trip: declared not revertible, once per run"
    one = result()
    assert (one.result, one.detail["lines"]) == ("pass", [line])
    assert "inject gauge stop" not in (tmp_path / "t" / "calls.txt").read_text(encoding="utf-8")
    monkeypatch.setattr("hopbound.cli.conform_profile", lambda _f, _o: [one])
    main(["conform", str(profile), "--out", str(tmp_path / "o")])
    assert line in capsys.readouterr().out
    declared["injections"] = declared["injections"][1:]
    fixture_file.write_text(yaml.safe_dump(declared), encoding="utf-8")
    assert (result().result, result().detail["reason"]) == ("skip", line)


def test_run_refuses_a_cause_it_could_not_revert(tmp_path: Path) -> None:
    profile = profile_with(tmp_path, A1)
    arms = [{"id": "R0", "cause": "gauge stop"}]
    plan = load_plan(manifest(tmp_path, profile, loads=[], arms=arms))
    with pytest.raises(HopboundFileError, match="'gauge stop' is declared not revertible"):
        run(plan, tmp_path / "out", RunOptions())
