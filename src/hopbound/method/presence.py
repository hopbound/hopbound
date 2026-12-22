# SPDX-License-Identifier: Apache-2.0
# Copyright 2026 Lei Zhou
"""``hopbound presence <profile>``: does the target offer what the profile says it offers?

``presence.yaml`` lists checks: the fixture actions to run, and what must then be seen by the
probes. From ``start`` to ``stop`` is one capture, whose window covers the steps between the two;
``repeat: N`` runs the whole sequence N times, each from ``reset``. Checks with the same steps and
timeout are judged on the same run of them. Every ``expect`` item (see ``judge``) must hold in every
cycle, and a check also fails when an action fails, the time is up, the calibration verdict is
``fail``, a probe that one of its ``expect`` items names lost something inside the window
(``instrument loss``: never held against the target), or the target still runs after ``stop``. What
any probe lost is a line of the capture's report.

The result is ``presence.json`` alone, tagged ``virtual``: per check its status and date, what was
seen, and each capture by path and checksum. No ledger is made and no record written. It names, by
checksum, the host capability document and the port declaration. A check that fails stays ``fail``:
only the author can rule it ``blocked-external``, afterwards.
"""

from __future__ import annotations

import datetime
from collections.abc import Mapping, Sequence
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

from hopbound.fixture.pairing import with_live_pairs
from hopbound.fixture.runner import ActionResult, Fixture, FixtureError, revertible, says_running
from hopbound.instrument.capture import Options, Seams, Target, capture, reference_reader
from hopbound.instrument.decode import decode, sha256_file
from hopbound.instrument.files import HopboundFileError, check, dump_json, load
from hopbound.instrument.host import read_host, write_host
from hopbound.instrument.producer import producer_lines
from hopbound.method.identity import instrument_identity, profile_identity
from hopbound.method.judge import Action, Verdict, View, judge
from hopbound.method.plan import CAMPAIGN_TAG, PlanError, load_port

MIN_WINDOW_S = 0.001  # the steps set the window's length; capture needs one above zero
NS_PER_S = 1_000_000_000
START, STOP = "start", "stop"
RESULT = "presence.json"


@dataclass
class PresenceOptions:
    """Seams for tests (defaults read the host), and whether an uncommitted profile may run."""

    seams: Seams = field(default_factory=Seams)
    uncommitted: bool = False


@dataclass(frozen=True)
class Script:
    """A check's steps, in the form they are run."""

    start: Mapping[str, Any]
    inside: tuple[Mapping[str, Any], ...]
    stop: Mapping[str, Any]
    repeat: int


@dataclass(frozen=True)
class Context:
    """Everything the checks of one run share."""

    fixture: Fixture
    probes: Mapping[str, Any]
    chain: Mapping[str, Any]
    options: PresenceOptions
    out: Path


@dataclass(frozen=True)
class Cycle:
    """One run from ``start`` to ``stop``: its entry in the result, what a judge needs, why it fails
    whatever a check expects, and what each probe lost in the window."""

    entry: dict[str, Any] | None
    view: View | None
    reasons: tuple[str, ...]
    lost: Mapping[str, int] = field(default_factory=dict)


def script_of(presence_check: Mapping[str, Any], fixture: Fixture, where: str) -> Script:
    """Refuse steps that cannot run as one capture per ``start``."""
    where = f"{where}: check {presence_check['id']}"
    steps = list(presence_check["steps"])
    repeat = int(steps.pop()["repeat"]) if "repeat" in steps[-1] else 1
    if any("repeat" in s for s in steps):
        raise PlanError(f"{where}: repeat is only allowed as the last step")
    verbs = [s.get("action") for s in steps]
    ends = (verbs[0], verbs[-1]) if verbs else (None, None)
    if ends != (START, STOP) or verbs.count(START) != 1 or verbs.count(STOP) != 1:
        raise PlanError(
            f"{where}: the steps must begin with start, end with stop, and hold no other"
        )
    missing = sorted({str(v) for v in verbs if v is not None and not fixture.offers(v)})
    if missing:
        raise PlanError(f"{where}: the fixture does not offer {', '.join(missing)}")
    declared = {f"{i['point']} {i['kind']}": i for i in fixture.spec.get("injections", [])}
    done: list[str] = []
    for step in steps:
        if step.get("action") not in ("inject", "revert"):
            continue
        cause = " ".join(step.get("args", ())[:2])
        injection = declared.get(cause)
        if injection is None:
            raise PlanError(f"{where}: the fixture declares no injection '{cause}'")
        if step["action"] == "revert":
            if not revertible(injection):
                raise PlanError(f"{where}: '{cause}' is declared not revertible")
            continue
        if injection.get("once_per_run") and cause in done:
            raise PlanError(f"{where}: '{cause}' is allowed once per run")
        done.append(cause)
    ids = [_id(s) for s in steps if "action" in s]
    for item in presence_check["expect"]:
        if "after" in item and ids.count(item["after"]["step"]) != 1:
            raise PlanError(f"{where}: {item['kind']}: no single step '{item['after']['step']}'")
    return Script(steps[0], tuple(steps[1:-1]), steps[-1], repeat)


def check_names(
    presence_check: Mapping[str, Any],
    probes: Mapping[str, Any],
    chain: Mapping[str, Any],
    where: str,
) -> None:
    """Refuse an ``expect`` item that names a probe, a pattern or a boundary the profile does not
    have: nothing would ever be seen there, which is no answer."""
    patterns = {p["id"]: p.get("args", {}).get("patterns", {}) for p in probes["probes"]}
    served = {(b["probe"], b["id"]) for b in chain["boundaries"]}
    for item in presence_check["expect"]:
        said = f"{where}: check {presence_check['id']}: {item['kind']}"
        if "probe" not in item:
            continue
        probe = item["probe"]
        if probe not in patterns:
            raise PlanError(f"{said}: the profile has no probe '{probe}'")
        for one in (item, item.get("alive", {})):
            if "pattern" in one and one["pattern"] not in patterns[probe]:
                raise PlanError(f"{said}: probe {probe} declares no pattern '{one['pattern']}'")
        if "boundary" in item and (probe, item["boundary"]) not in served:
            raise PlanError(f"{said}: probe {probe} serves no boundary '{item['boundary']}'")


def _id(step: Mapping[str, Any]) -> str:
    return str(step.get("id", step["action"]))


class _Run:
    """One cycle under way: its actions, timed on the reference clock, and its time limit."""

    def __init__(self, ctx: Context, run_dir: Path, deadline: int) -> None:
        seams = ctx.options.seams
        self.ctx, self.run_dir, self.deadline = ctx, run_dir, deadline
        self.clock = seams.clock or reference_reader(ctx.probes["reference_clock"])
        self.sleep = seams.sleep
        self.actions: list[Action] = []
        self.reasons: list[str] = []
        self.stopped = False

    def act(self, verb: str, *args: str) -> ActionResult:
        """An action that is no step of the check (reset, status around the window, pair)."""
        return self.ctx.fixture.run(verb, args, self.run_dir)

    def step(self, step: Mapping[str, Any]) -> bool:
        """Run one step and note it; False when it failed, with the reason kept."""
        verb, args = str(step["action"]), tuple(str(a) for a in step.get("args", ()))
        begun = self.clock()
        data: Mapping[str, Any] = {}
        try:
            result = self.act(verb, *args)
            ok, data = result.ok, result.data
            why = str(data.get("error", f"exit {result.returncode}"))
        except FixtureError as exc:
            ok, why = False, str(exc)
        self.actions.append(Action(verb, args, _id(step), begun, self.clock(), ok, data))
        if not ok:
            self.reasons.append(f"{' '.join((verb, *args))} failed: {why}")
        return ok

    def inside(self, steps: Sequence[Mapping[str, Any]]) -> list[dict[str, Any]]:
        """The steps between ``start`` and ``stop``. The first that fails ends them: what was
        captured until then is kept as evidence."""
        first = len(self.actions)
        for step in steps:
            left = (self.deadline - self.clock()) / NS_PER_S
            if left <= 0:
                self.reasons.append("time is up")
                break
            if "wait_s" in step:
                self.sleep(min(float(step["wait_s"]), left))
            elif not self.step(step):
                break
        return [_bundled(a) for a in self.actions[first:]]

    def stop(self, step: Mapping[str, Any]) -> list[dict[str, Any]]:
        """``stop``, once."""
        if self.stopped:
            return []
        self.stopped = True
        self.step(step)
        return [_bundled(self.actions[-1])]

    def running(self) -> bool | str | None:
        """What ``status`` says of the target."""
        if not self.ctx.fixture.offers("status"):
            return None
        return says_running(self.act("status").data)


def _bundled(action: Action) -> dict[str, Any]:
    status = "ok" if action.ok else "error"
    return {"verb": action.verb, "args": list(action.args), "status": status}


def _loss_line(lost: Mapping[str, int]) -> list[str]:
    said = ", ".join(f"{probe} {count}" for probe, count in sorted(lost.items()))
    return [f"instrument loss: {said}"] if said else []


def run_cycle(ctx: Context, script: Script, where: str, deadline: int) -> Cycle:
    """``reset``, ``start``, the window with the steps inside, ``stop``."""
    base = ctx.out / where
    run = _Run(ctx, base / "target", deadline)
    seams = with_live_pairs(ctx.options.seams, ctx.fixture, ctx.probes, run.act)
    bundle: dict[str, Any] | None = None
    try:
        if ctx.fixture.offers("reset"):
            reset = run.act("reset")
            if not reset.ok:
                raise FixtureError(f"reset failed: {reset.data.get('error', reset.data)}")
        if run.step(script.start):
            bundle = capture(
                Target(ctx.probes, ctx.chain, run.run_dir),
                MIN_WINDOW_S,
                base / "bundle",
                Options(
                    during=lambda: run.inside(script.inside),
                    after=lambda: run.stop(script.stop),
                    running=run.running,
                    seams=seams,
                    tags=(CAMPAIGN_TAG,),
                ),
            )
    except (FixtureError, HopboundFileError) as exc:
        run.reasons.append(str(exc))
    finally:
        run.stop(script.stop)
    try:
        if run.running() is True:
            run.reasons.append("the target still runs after stop")
    except FixtureError as exc:
        run.reasons.append(str(exc))
    if run.clock() > deadline and "time is up" not in run.reasons:
        run.reasons.append("time is up")
    if bundle is None:
        return Cycle(None, None, tuple(run.reasons))
    return _cycle(ctx, run, where, bundle)


def _cycle(ctx: Context, run: _Run, where: str, bundle: Mapping[str, Any]) -> Cycle:
    decoded = decode(ctx.out / where / "bundle", bundle)
    calibration = bundle["calibration"]
    reasons = list(run.reasons)
    if calibration["verdict"] == "fail":
        reasons.append(f"calibration verdict fail: {'; '.join(calibration['reasons'])}")
    lost = {p: int(c["lost"]) for p, c in bundle["counts"].items() if c["lost"]}
    counts = [a.data.get("sent") for a in run.actions if a.verb == "stimulate" and a.ok]
    sent = sum(n for n in counts if isinstance(n, int))
    report = [f"{p}: {line}" for p, lines in sorted(decoded.reports.items()) for line in lines]
    entry = {
        "bundle": f"{where}/bundle",
        "bundle_sha256": sha256_file(ctx.out / where / "bundle" / "bundle.json"),
        "calibration": {"verdict": calibration["verdict"], "reasons": calibration["reasons"]},
        "actions": [
            {
                "action": a.verb,
                "args": list(a.args),
                "id": a.id,
                "start_ns": a.start,
                "end_ns": a.end,
                "ok": a.ok,
            }
            for a in run.actions
        ],
        "report": [*_loss_line(lost), *report, *producer_lines(ctx.probes, decoded, sent)],
    }
    view = View(tuple(run.actions), decoded, bundle["window"]["end_ns"])
    return Cycle(entry, view, tuple(reasons), lost)


def _today() -> str:
    return datetime.datetime.now(datetime.timezone.utc).strftime("%Y-%m-%d")


def _item(kind: str, cycle: int, verdict: Verdict) -> dict[str, Any]:
    return {
        "kind": kind,
        "cycle": cycle,
        "passed": verdict.passed,
        "reason": verdict.reason,
        "evidence": list(verdict.evidence),
        "events": [p.as_json() for p in verdict.events],
    }


def judge_check(presence_check: Mapping[str, Any], cycles: Sequence[Cycle]) -> dict[str, Any]:
    """The result entry of one check over the cycles it is judged on."""
    reasons: list[str] = []
    items = []
    named = {item["probe"] for item in presence_check["expect"] if "probe" in item}
    for number, cycle in enumerate(cycles, 1):
        label = f"cycle {number}: " if len(cycles) > 1 else ""
        lost = {probe: count for probe, count in cycle.lost.items() if probe in named}
        reasons += [f"{label}{r}" for r in (*cycle.reasons, *_loss_line(lost))]
        if cycle.view is None:
            reasons.append(f"{label}no capture to judge")
            continue
        for item in presence_check["expect"]:
            verdict = judge(item, cycle.view)
            items.append(_item(item["kind"], number, verdict))
            if not verdict.passed:
                reasons.append(f"{label}{item['kind']}: {verdict.reason}")
    return {
        "id": presence_check["id"],
        "capability": presence_check["capability"],
        "status": "fail" if reasons else "pass",
        "date": _today(),
        "reasons": reasons,
        "captures": [c.entry for c in cycles if c.entry is not None],
        "items": items,
    }


def _run_checks(
    ctx: Context, checks: Sequence[tuple[Mapping[str, Any], Script]]
) -> list[dict[str, Any]]:
    """Run each distinct sequence of steps once, and judge every check that asks for it."""
    clock = ctx.options.seams.clock or reference_reader(ctx.probes["reference_clock"])
    results: dict[str, dict[str, Any]] = {}
    for first, script in checks:
        if first["id"] in results:
            continue
        same = [
            c
            for c, s in checks
            if s == script and c["timeout_s"] == first["timeout_s"] and c["id"] not in results
        ]
        where = "-".join(c["id"] for c in same)
        deadline = clock() + round(first["timeout_s"] * NS_PER_S)
        cycles = [
            run_cycle(ctx, script, f"{where}/c{n}", deadline) for n in range(1, script.repeat + 1)
        ]
        results.update({c["id"]: judge_check(c, cycles) for c in same})
    return [results[c["id"]] for c, _ in checks]


def _host_document(describe: Mapping[str, Any], out: Path) -> Path:
    """The host capability read; ``describe.environment.binaries`` says where a target keeps the
    programs a probe might attach to."""
    given = describe.get("environment", {}).get("binaries", {})
    paths = {str(k): Path(str(v)) for k, v in given.items()} if isinstance(given, dict) else {}
    return write_host(read_host(given=paths), out / "host.json")


def presence(
    profile: Path, out: Path, only: str | None = None, options: PresenceOptions | None = None
) -> dict[str, Any]:
    """Run a profile's presence checks (or one of them); write and return ``out/presence.json``."""
    options = options or PresenceOptions()
    path = profile / "presence.yaml"
    declared = load(path, expect="presence").data["checks"]
    ids = [c["id"] for c in declared]
    if len(set(ids)) != len(ids):
        raise PlanError(f"{path}: two checks have the same id")
    if only is not None and only not in ids:
        raise PlanError(f"{path}: no check '{only}' (has {', '.join(ids)})")
    fixture = Fixture.load(profile)
    if fixture is None:
        raise PlanError(f"{profile}: no fixture.yaml; presence checks need the fixture")
    probes = load(profile / "probes.yaml", expect="probes").data
    chain = load(profile / "chain.yaml", expect="chain").data
    port = profile / "port.yaml"
    load_port(port)
    wanted = [c for c in declared if only in (None, c["id"])]
    checks = [(c, script_of(c, fixture, str(path))) for c in wanted]
    for one in wanted:
        check_names(one, probes, chain, str(path))
    identity = {
        "presence_sha256": sha256_file(path),
        "probes_sha256": sha256_file(profile / "probes.yaml"),
        "chain_sha256": sha256_file(profile / "chain.yaml"),
        **profile_identity(profile, options.uncommitted),
        "instrument": instrument_identity(),
    }
    described = fixture.run("describe", (), out / "describe")
    if not described.ok:
        raise FixtureError(f"describe failed: {described.data.get('error', described.data)}")
    check(described.data, "fixture", profile / "fixture.yaml", "describe", " (describe)")
    host = _host_document(described.data, out)
    result = {
        "schema": "hopbound/presence-result/v0",
        "created": datetime.datetime.now(datetime.timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ"),
        "provenance": {"tags": [CAMPAIGN_TAG]},
        "identity": identity,
        "target": described.data["target"],
        "host": {"path": host.name, "sha256": sha256_file(host)},
        "port": {"path": port.as_posix(), "sha256": sha256_file(port)},
        "checks": _run_checks(Context(fixture, probes, chain, options, out), checks),
    }
    check(result, "presence-result", out / RESULT)
    (out / RESULT).write_text(dump_json(result), encoding="utf-8")
    return result
