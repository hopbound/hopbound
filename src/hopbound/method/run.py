# SPDX-License-Identifier: Apache-2.0
# Copyright 2026 Lei Zhou
"""``run <manifest>``: every arm and repetition through the fixture and the instrument, then one
record.

Per arm and repetition: ``reset`` (a fresh target), ``start``, ``load`` as declared, ``capture``,
``ledger``, and ``stop`` whatever happened. A capture whose calibration verdict is ``fail`` stops
the run: no record is written. The record embeds the manifest as written and the port declaration
whole, names every capture and ledger by path and checksum, and carries the identity hashes and
the manifest's provenance tags. When a probe is finalised at ``stop``, ``stop`` runs inside the
capture, after the window and before the copy, and is not repeated. The method steps after the
profile are not built here, so the verification is ``no verdict``.
"""

from __future__ import annotations

import datetime
from collections.abc import Callable, Mapping
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

from hopbound.fixture.runner import ActionResult, Fixture, FixtureError
from hopbound.instrument.capture import (
    Options,
    Seams,
    Target,
    capture,
    finalized_by_stop,
    read_environment,
)
from hopbound.instrument.decode import sha256_file, write_outputs
from hopbound.instrument.files import check, dump_json, load
from hopbound.method.plan import Plan, PlanError, arm_loads, load_port, profile_sha256

VERIFICATION_OUTCOME = "no verdict"
VERIFICATION_REASON = "attribution, control and verification are not built in this version"
CONFORMANCE_LEVEL = "Reported"
RUN_CLASS = "unassigned"  # no run class is defined for this campaign's runs


@dataclass
class RunOptions:
    """Seams for tests; defaults read the host."""

    seams: Seams = field(default_factory=Seams)
    environment: Callable[[], dict[str, Any]] = read_environment
    created: str | None = None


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


@dataclass(frozen=True)
class _Run:
    plan: Plan
    fixture: Fixture
    target: Target
    options: RunOptions


def _one_capture(ctx: _Run, arm: Mapping[str, Any], out: Path) -> dict[str, Any]:
    plan, fixture, target, options = ctx.plan, ctx.fixture, ctx.target, ctx.options
    run_dir = out / "target"
    arms = {a["id"]: a for a in plan.effective["arms"]}
    stopped: list[dict[str, Any]] = []

    def stop_before_copy() -> list[dict[str, Any]]:
        """Probes finalised at stop: stop inside the capture, before the raw files are copied."""
        result = _ok(fixture.run("stop", (), run_dir))
        stopped.append({"verb": "stop", "args": [], "status": str(result.data["status"])})
        return list(stopped)

    after = stop_before_copy if finalized_by_stop(target.probes) else None
    _ok(fixture.run("reset", (), run_dir))
    try:
        _ok(fixture.run("start", (), run_dir))
        for aggressor, level in sorted(arm_loads(arm, arms).items()):
            _ok(fixture.run("load", (aggressor, level), run_dir))
        bundle_dir = out / "bundle"
        capture(
            Target(target.probes, target.chain, run_dir),
            float(plan.effective["capture_s"]),
            bundle_dir,
            Options(after=after, seams=options.seams, tags=plan.effective["provenance"]),
        )
        outputs = write_outputs(bundle_dir)  # refuses a bundle whose calibration failed
    finally:
        if not stopped:
            _ok(fixture.run("stop", (), run_dir))
    bundle = load(bundle_dir / "bundle.json", expect="bundle").data
    return {"bundle": bundle, "bundle_dir": bundle_dir, "ledger": outputs.ledger}


def run(plan: Plan, out: Path, options: RunOptions | None = None) -> dict[str, Any]:
    """Run every arm and repetition; write and return ``out/record.json``."""
    options = options or RunOptions()
    port = load_port(plan.port_path)
    probes = load(plan.profile / "probes.yaml", expect="probes").data
    chain = load(plan.chain, expect="chain").data
    fixture = Fixture.load(plan.profile)
    if fixture is None:
        raise PlanError(f"{plan.profile}: no fixture.yaml; run needs the fixture")
    identity = {
        "manifest_sha256": sha256_file(plan.path),
        "chain_sha256": sha256_file(plan.chain),
        "profile_sha256": profile_sha256(plan.profile),
    }
    describe = (
        fixture.run("describe", (), out / "describe").data if fixture.offers("describe") else {}
    )
    environment = {"host": options.environment(), "describe": describe}
    target = Target(probes, chain, None)
    domains = {p["id"]: p["domain"] for p in probes["probes"]}
    ctx = _Run(plan, fixture, target, options)
    captures: list[dict[str, Any]] = []
    raw: list[dict[str, Any]] = []
    clocks: list[dict[str, Any]] = []
    for arm in plan.effective["arms"]:
        for repetition in range(1, int(plan.effective["repetitions"]) + 1):
            name = f"{arm['id']}-r{repetition}"
            done = _one_capture(ctx, arm, out / name)
            bundle = done["bundle"]
            captures.append(
                {
                    "arm": arm["id"],
                    "repetition": repetition,
                    "bundle": f"{name}/bundle",
                    "bundle_sha256": sha256_file(done["bundle_dir"] / "bundle.json"),
                    "ledger": f"{name}/ledger.jsonl",
                    "ledger_sha256": sha256_file(done["ledger"]),
                    "calibration": {
                        "verdict": bundle["calibration"]["verdict"],
                        "reasons": bundle["calibration"]["reasons"],
                    },
                }
            )
            raw += [
                {
                    "path": f"{name}/bundle/{r['path']}",
                    "format": r["format"],
                    "sha256": r["sha256"],
                    "domain": domains[r["probe"]],
                }
                for r in bundle["raw"]
            ]
            clocks += [c for c in bundle["clocks"] if c not in clocks]
    record = {
        "schema": "hopbound/record/v0",
        "created": options.created
        or datetime.datetime.now(datetime.timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ"),
        "identity": identity,
        "manifest": plan.written,
        "port": port,
        "provenance": {"tags": list(plan.effective["provenance"])},
        "environment": environment,
        "deployment": port["deployment"],
        "run": {"class": RUN_CLASS},
        "integration": {"level": describe.get("integration_level", "black-box")},
        "conformance": {"level": CONFORMANCE_LEVEL},
        "clocks": clocks,
        "captures": captures,
        "raw": raw,
        "loads": plan.effective["loads"],
        "coverage": _coverage(chain, port),
        "verification": {"outcome": VERIFICATION_OUTCOME, "reason": VERIFICATION_REASON},
    }
    check(record, "record", out / "record.json")
    (out / "record.json").write_text(dump_json(record), encoding="utf-8")
    return record
