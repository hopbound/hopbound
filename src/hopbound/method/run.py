# SPDX-License-Identifier: Apache-2.0
# Copyright 2026 Lei Zhou
"""``run <manifest>``: every arm and repetition through the fixture and the instrument, then one
record.

Per arm and repetition: ``reset`` (a fresh target), ``start``, ``load`` as declared, ``inject``
when the arm names a cause, ``apply`` when a control is asked for, ``capture``, then the control
and the cause reverted and ``stop``, whatever happened. ``status`` is read right before and right
after the window (outside it): from its load entries comes the evidence that each aggressor
really ran, from its ``parts`` the target's own counters over the window, and from ``running``
that there was a target to measure: one that is down before the window is refused, one that is
down after it fails the capture.

After the captures, every contract of the profile is checked (``compliance.json``, and the
record's ``compliance``). A capture whose calibration verdict is ``fail`` stops the run: its rows
say ``failed check`` and no record is written. The record embeds the manifest as written and the
port declaration whole, names every capture and ledger by path and checksum, and carries the
identity hashes and the manifest's provenance tags. When a probe is finalised at ``stop``,
``stop`` runs inside the capture, after the window and before the copy, and is not repeated.
``run`` profiles only; ``loop`` attributes, controls and verifies.
"""

from __future__ import annotations

import datetime
import time
from collections.abc import Callable, Mapping, Sequence
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

from hopbound.fixture.pairing import with_live_pairs
from hopbound.fixture.runner import (
    ActionResult,
    Fixture,
    FixtureError,
    revertible,
    says_running,
)
from hopbound.instrument.capture import (
    Options,
    Seams,
    Target,
    capture,
    finalized_by_stop,
    read_environment,
)
from hopbound.instrument.comply import CaptureView, comply, view, write_compliance
from hopbound.instrument.decode import sha256_file, write_outputs
from hopbound.instrument.files import HopboundFileError, check, dump_json, load
from hopbound.method.identity import instrument_identity, profile_identity
from hopbound.method.plan import Plan, PlanError, arm_loads, load_port

RUN_REASON = "run only profiles; loop attributes, controls and verifies"
CONFORMANCE_LEVEL = "Reported"
RUN_CLASS = "unassigned"  # no run class is defined for this campaign's runs
NO_CAUSE = "none"
POSITIVITY_SHARE = 0.5  # an aggressor counts as running at half its nominal CPU use or more


@dataclass
class RunOptions:
    """Seams for tests (defaults read the host), and whether an uncommitted profile may run."""

    seams: Seams = field(default_factory=Seams)
    environment: Callable[[], dict[str, Any]] = read_environment
    created: str | None = None
    uncommitted: bool = False


@dataclass(frozen=True)
class Context:
    """Everything the captures of one run share."""

    plan: Plan
    fixture: Fixture
    target: Target
    options: RunOptions
    port: Mapping[str, Any]
    describe: Mapping[str, Any]
    environment: Mapping[str, Any]
    identity: Mapping[str, Any]
    out: Path


@dataclass(frozen=True)
class Place:
    """Which capture this is: its repetition, its loop, and the control applied to it."""

    repetition: int
    loop: int | None = None
    control: str | None = None


@dataclass(frozen=True)
class Taken:
    """One capture: its record entry, its view for compliance, and its bundle."""

    entry: dict[str, Any]
    view: CaptureView
    bundle: Mapping[str, Any]


class CalibrationFailed(HopboundFileError):
    """A capture whose calibration verdict is ``fail``; carries its view for compliance."""

    def __init__(self, message: str, failed: CaptureView) -> None:
        super().__init__(message)
        self.failed = failed


def _ok(result: ActionResult) -> ActionResult:
    if not result.ok:
        raise FixtureError(f"{result.verb} {' '.join(result.args)} failed: {result.data}")
    return result


def _coverage(chain: Mapping[str, Any], port: Mapping[str, Any]) -> list[dict[str, Any]]:
    from_chain = [
        {
            "source": "chain",
            "boundary": b["id"],
            "observed": b["observed"],
            **({"reason": b["reason"]} if "reason" in b else {}),
        }
        for b in chain["boundaries"]
    ]
    return [*from_chain, *({"source": "port", **c} for c in port["coverage"])]


def prepare(plan: Plan, out: Path, options: RunOptions) -> Context:
    """Read every file the run needs and refuse what cannot run, before any action on the
    target except ``describe``."""
    port = load_port(plan.port_path)
    probes = load(plan.profile / "probes.yaml", expect="probes").data
    chain = load(plan.chain, expect="chain").data
    fixture = Fixture.load(plan.profile)
    if fixture is None:
        raise PlanError(f"{plan.profile}: no fixture.yaml; run needs the fixture")
    comply(plan.contracts, chain, (), plan.branch_of)  # refuses a span the chain does not have
    injections = {(i["point"], i["kind"]): i for i in fixture.spec.get("injections", [])}
    for arm in plan.effective["arms"]:
        cause = arm.get("cause", NO_CAUSE)
        if cause == NO_CAUSE:
            continue
        declared = injections.get(tuple(cause.split()[:2]))
        if declared is None:
            raise PlanError(f"{plan.path}: arm {arm['id']}: the fixture declares no '{cause}'")
        if not revertible(declared):
            raise PlanError(
                f"{plan.path}: arm {arm['id']}: '{cause}' is declared not revertible, and a run "
                "reverts every cause"
            )
    identity = {
        "manifest_sha256": sha256_file(plan.path),
        "chain_sha256": sha256_file(plan.chain),
        **profile_identity(plan.profile, options.uncommitted),
        "instrument": instrument_identity(),
    }
    describe = (
        fixture.run("describe", (), out / "describe").data if fixture.offers("describe") else {}
    )
    environment = {"host": options.environment(), "describe": describe}
    target = Target(probes, chain, None)
    return Context(plan, fixture, target, options, port, describe, environment, identity, out)


@dataclass(frozen=True)
class Reading:
    """``status`` read at one moment."""

    at_ns: int
    data: Mapping[str, Any]

    def usage(self, load_id: str, level: str) -> dict[str, int]:
        """CPU use by unit of the scopes that run this load at this level."""
        state = self.data.get("state")
        loads = state.get("loads", []) if isinstance(state, dict) else []
        return {
            entry["unit"]: int(entry["cpu_usage_ns"])
            for entry in loads
            if isinstance(entry, dict)
            and (entry.get("kind"), entry.get("level")) == (load_id, level)
        }

    def counters(self) -> dict[str, dict[str, int]]:
        """The target's own counters, by part."""
        parts = self.data.get("parts")
        return parts if isinstance(parts, dict) else {}


def _nominal(ctx: Context, load_id: str, level: str) -> float | None:
    for declared in ctx.fixture.spec.get("loads", []):
        if declared["id"] == load_id and level in declared.get("nominal", {}):
            nominal = declared["nominal"][level]
            if not isinstance(nominal, dict):
                return float(nominal)
            cpus = ctx.describe.get("environment", {}).get("online_cpus")
            return float(nominal["per_cpu"]) * cpus if isinstance(cpus, int) else None
    return None


def positivity(
    ctx: Context, active: Mapping[str, str], before: Reading, after: Reading
) -> list[dict[str, Any]]:
    """For each aggressor of the arm: the CPU use of its scopes over the window, and whether it
    reaches the floor (half the declared nominal). Anything not shown does not hold."""
    evidence = []
    for load_id, level in sorted(active.items()):
        entry: dict[str, Any] = {"load": load_id, "level": level, "holds": False}
        evidence.append(entry)
        nominal = _nominal(ctx, load_id, level)
        first, last = before.usage(load_id, level), after.usage(load_id, level)
        if nominal is None:
            entry["reason"] = "no nominal CPU use declared"
            continue
        if not first or set(first) != set(last):
            entry["reason"] = "status does not report the load on both sides of the window"
            continue
        used = sum(last[unit] - first[unit] for unit in first)
        elapsed = after.at_ns - before.at_ns
        rate = used / elapsed if elapsed > 0 else 0.0
        floor = POSITIVITY_SHARE * nominal
        entry.update(
            {
                "cpu_usage_ns": used,
                "elapsed_ns": elapsed,
                "rate": rate,
                "nominal": nominal,
                "floor": floor,
                "holds": rate >= floor,
            }
        )
        if rate < floor:
            entry["reason"] = f"{rate:.3f} CPU used, floor {floor:.3f}"
    return evidence


def _moved(before: Reading, after: Reading) -> dict[str, dict[str, int]]:
    first, last = before.counters(), after.counters()
    return {
        part: {k: last[part][k] - v for k, v in counters.items() if k in last[part]}
        for part, counters in first.items()
        if part in last
    }


class _Stage:
    """The target during one capture: what was done to it, and undoing it exactly once."""

    def __init__(self, ctx: Context, run_dir: Path) -> None:
        self.ctx, self.run_dir = ctx, run_dir
        self.undo: list[tuple[str, ...]] = []
        self.wound_down = False

    def act(self, verb: str, *args: str) -> ActionResult:
        """Run one action; an action that fails stops the capture."""
        return _ok(self.ctx.fixture.run(verb, args, self.run_dir))

    def read(self) -> Reading:
        """``status`` now; empty for a fixture that does not offer it."""
        data = self.act("status").data if self.ctx.fixture.offers("status") else {}
        return Reading(time.monotonic_ns(), data)

    def set_up(self, active: Mapping[str, str], cause: str, control: str | None) -> None:
        """Start the target and bring it into the arm's state."""
        self.act("start")
        for aggressor, level in sorted(active.items()):
            self.act("load", aggressor, level)
        if cause != NO_CAUSE:
            self.undo.append(tuple(cause.split()[:2]))
            self.act("inject", *cause.split())
        if control is not None:
            self.undo.append((control,))
            self.act("apply", control)

    def wind_down(self) -> list[dict[str, Any]]:
        """Revert the control, then the cause, then stop. Every one is attempted even when one
        before it fails, and is noted in ``wind-down.json`` in the target's run directory; the
        first error is raised after all of them. Returns the stop, for the bundle."""
        if self.wound_down:
            return []
        self.wound_down = True
        steps = [*(("revert", args) for args in reversed(self.undo)), ("stop", ())]
        first: FixtureError | None = None
        attempts: list[dict[str, Any]] = []
        for verb, args in steps:
            try:
                status = str(self.act(verb, *args).data["status"])
            except FixtureError as exc:
                first, status = first or exc, "failed"
            attempts.append({"verb": verb, "args": list(args), "status": status})
        self.run_dir.mkdir(parents=True, exist_ok=True)
        (self.run_dir / "wind-down.json").write_text(
            dump_json({"attempts": attempts}), encoding="utf-8"
        )
        if first is not None:
            said = ", ".join(
                f"{' '.join([a['verb'], *a['args']])}: {a['status']}" for a in attempts
            )
            raise FixtureError(f"{first}; attempted: {said}") from first
        return attempts[-1:]


def take(ctx: Context, arm: Mapping[str, Any], place: Place, where: str) -> Taken:
    """One capture of one arm under ``out/where``: the target fresh, the arm's state, the window."""
    plan, target, out = ctx.plan, ctx.target, ctx.out / where
    arms = {a["id"]: a for a in plan.effective["arms"]}
    issued = arm_loads(arm, arms)
    active = {k: level for k, level in issued.items() if level != "idle"}
    cause = str(arm.get("cause", NO_CAUSE))
    stage = _Stage(ctx, out / "target")
    readings: list[Reading] = []

    def running() -> bool | str | None:
        """Right before and right after the window; the readings also serve the evidence."""
        readings.append(stage.read())
        return says_running(readings[-1].data)

    def after() -> list[dict[str, Any]]:
        """Probes finalised at stop need the stop before the copy."""
        return stage.wind_down() if finalized_by_stop(target.probes) else []

    stage.act("reset")
    try:
        stage.set_up(issued, cause, place.control)
        bundle = capture(
            Target(target.probes, target.chain, stage.run_dir),
            float(plan.effective["capture_s"]),
            out / "bundle",
            Options(
                after=after,
                running=running,
                seams=with_live_pairs(ctx.options.seams, ctx.fixture, target.probes, stage.act),
                tags=plan.effective["provenance"],
            ),
        )
    finally:
        stage.wind_down()
    before, last = readings
    calibration = bundle["calibration"]
    entry: dict[str, Any] = {
        "arm": arm["id"],
        "repetition": place.repetition,
        "bundle": f"{where}/bundle",
        "bundle_sha256": sha256_file(out / "bundle" / "bundle.json"),
        "calibration": {"verdict": calibration["verdict"], "reasons": calibration["reasons"]},
        **({"loop": place.loop} if place.loop is not None else {}),
        **({"condition": arm["condition"]} if "condition" in arm else {}),
        **({"cause": cause} if "cause" in arm else {}),
        **({"control": place.control} if place.control is not None else {}),
        **({"positivity": positivity(ctx, active, before, last)} if active else {}),
    }
    parts = _moved(before, last)
    if parts:
        entry["parts"] = parts
    try:
        ledger = write_outputs(out / "bundle").ledger  # refuses a failed calibration
    except HopboundFileError as exc:
        if calibration["verdict"] == "fail":
            raise CalibrationFailed(str(exc), view(ctx.out, entry)) from exc
        raise
    entry.update({"ledger": f"{where}/ledger.jsonl", "ledger_sha256": sha256_file(ledger)})
    return Taken(entry, view(ctx.out, entry), bundle)


def record_of(ctx: Context, taken: Sequence[Taken], findings: Mapping[str, Any]) -> dict[str, Any]:
    """Assemble, validate and write ``record.json``; ``findings`` are the method's results."""
    domains = {p["id"]: p["domain"] for p in ctx.target.probes["probes"]}
    raw: list[dict[str, Any]] = []
    clocks: list[dict[str, Any]] = []
    for one in taken:
        raw += [
            {
                "path": f"{one.entry['bundle']}/{r['path']}",
                "format": r["format"],
                "sha256": r["sha256"],
                "domain": domains[r["probe"]],
            }
            for r in one.bundle["raw"]
        ]
        clocks += [c for c in one.bundle["clocks"] if c not in clocks]
    effective = ctx.plan.effective
    record = {
        "schema": "hopbound/record/v0",
        "created": ctx.options.created
        or datetime.datetime.now(datetime.timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ"),
        "identity": ctx.identity,
        "manifest": ctx.plan.written,
        "port": ctx.port,
        "provenance": {"tags": list(effective["provenance"])},
        "environment": ctx.environment,
        "deployment": ctx.port["deployment"],
        "run": {"class": RUN_CLASS},
        "integration": {"level": ctx.describe.get("integration_level", "black-box")},
        "conformance": {"level": CONFORMANCE_LEVEL},
        "clocks": clocks,
        "captures": [one.entry for one in taken],
        "raw": raw,
        "loads": effective["loads"],
        "coverage": _coverage(ctx.target.chain or {}, ctx.port),
        **findings,
    }
    check(record, "record", ctx.out / "record.json")
    (ctx.out / "record.json").write_text(dump_json(record), encoding="utf-8")
    return record


def compliance_of(ctx: Context, views: Sequence[CaptureView]) -> list[dict[str, Any]]:
    """Every contract of the profile against some captures."""
    return comply(ctx.plan.contracts, ctx.target.chain or {}, views, ctx.plan.branch_of)


def run(plan: Plan, out: Path, options: RunOptions | None = None) -> dict[str, Any]:
    """Run every arm and repetition; write and return ``out/record.json``."""
    ctx = prepare(plan, out, options or RunOptions())
    taken: list[Taken] = []
    try:
        for arm in plan.effective["arms"]:
            for repetition in range(1, int(plan.effective["repetitions"]) + 1):
                taken.append(take(ctx, arm, Place(repetition), f"{arm['id']}-r{repetition}"))
    except CalibrationFailed as exc:
        rows = compliance_of(ctx, [*(t.view for t in taken), exc.failed])
        write_compliance(plan.contracts, rows, out)
        raise
    rows = compliance_of(ctx, [t.view for t in taken])
    write_compliance(plan.contracts, rows, out)
    verification = {"outcome": "no verdict", "reason": RUN_REASON}
    return record_of(ctx, taken, {"compliance": rows, "verification": verification})
