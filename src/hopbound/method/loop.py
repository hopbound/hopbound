# SPDX-License-Identifier: Apache-2.0
# Copyright 2026 Lei Zhou
"""``loop <manifest>``: profile, attribute, control, verify, starting from a contract violation.

The manifest has two arms under one condition: ``control`` (``cause: none``) and ``candidate``
(with a cause). When the candidate fails a contract of ``decision.pass``, the hops of that
contract's span are compared between the two arms; the hop with the largest shift beyond the
noise rule is attributed, together with the component whose scheduling governs it (a transfer's
wait belongs to its consumer), the control the profile declares for that component is applied with
the cause still present (the ``verify`` arm), and every contract is checked again.

Noise rule ``range``, declared in the manifest before the data: the contract's statistic is taken
per repetition; the shift is the difference of the two arms' medians over their repetitions
(``median_low``: an observed value); it counts only when it exceeds the wider of the two arms'
run-to-run ranges (max - min) plus the hop's stated error. A smaller shift is not resolvable. At
least three repetitions per arm, all in one boot. A hop's share of the end-to-end time never
decides.

``selftest <manifest>`` repeats the loop on a planted cause and checks every loop against what the
manifest expects: ``verified`` with the known hop or component, and optionally the size of the
shift within a band; or, for a cause too small to matter, ``no verdict`` with nothing attributed.
"""

from __future__ import annotations

import statistics
from collections.abc import Callable, Mapping, Sequence
from dataclasses import dataclass, field
from fractions import Fraction
from pathlib import Path
from typing import Any

from hopbound.fixture.runner import FixtureError
from hopbound.instrument.clocks import ceil_float
from hopbound.instrument.comply import (
    CaptureView,
    find_span,
    hop_ids,
    item_floor,
    quantity_ns,
    sample,
    statistic,
    write_compliance,
)
from hopbound.instrument.files import HopboundFileError
from hopbound.instrument.ledger import branches
from hopbound.method.plan import Plan, PlanError, arm_loads
from hopbound.method.run import (
    NO_CAUSE,
    CalibrationFailed,
    Context,
    Place,
    RunOptions,
    Taken,
    compliance_of,
    prepare,
    record_of,
    take,
)

CONTROL, CANDIDATE, VERIFY = "control", "candidate", "verify"
MIN_REPETITIONS = 3
VERIFIED, REJECTED, NO_VERDICT = "verified", "rejected", "no verdict"
NO_VIOLATION, NOT_RESOLVABLE = "no violation", "no shift beyond the noise rule"

Rows = list[dict[str, Any]]


class LoopRefused(HopboundFileError):
    """The loop's arms cannot be compared."""


def check_plan(plan: Plan) -> None:
    """Refuse a manifest the loop cannot use, before any action."""
    where, effective = plan.path, plan.effective
    arms = {arm["id"]: arm for arm in effective["arms"]}
    if set(arms) != {CONTROL, CANDIDATE} or len(effective["arms"]) != len(arms):
        raise PlanError(f"{where}: a loop has exactly the arms '{CONTROL}' and '{CANDIDATE}'")
    control, candidate = arms[CONTROL], arms[CANDIDATE]
    if control.get("cause", NO_CAUSE) != NO_CAUSE:
        raise PlanError(f"{where}: arm {CONTROL} must have cause: {NO_CAUSE}")
    if "condition" not in control or control["condition"] != candidate.get("condition"):
        raise PlanError(f"{where}: both arms must declare the same condition")
    if arm_loads(control, arms) != arm_loads(candidate, arms):
        raise PlanError(f"{where}: both arms must run the same loads")
    if int(effective["repetitions"]) < MIN_REPETITIONS:
        raise PlanError(f"{where}: a loop needs at least {MIN_REPETITIONS} repetitions per arm")
    if "noise_rule" not in plan.written["decision"]:
        raise PlanError(f"{where}: decision.noise_rule must be declared before the data")


@dataclass(frozen=True)
class HopSeries:
    """One hop's statistic per repetition in two arms, and its largest stated error."""

    hop: str
    control: tuple[int, ...]
    other: tuple[int, ...]
    error: Fraction


def spread(values: Sequence[int]) -> int:
    """Run-to-run range: max - min."""
    return max(values) - min(values)


def noise_bound(series: HopSeries) -> Fraction:
    """What a shift must exceed: the wider run-to-run range of either arm plus the error."""
    return max(spread(series.control), spread(series.other)) + series.error


def shift_row(series: HopSeries) -> dict[str, Any]:
    """One hop compared between the control arm and another arm."""
    shift = statistics.median_low(series.other) - statistics.median_low(series.control)
    bound = noise_bound(series)
    return {
        "hop": series.hop,
        "shift_ns": shift,
        "control_ns": list(series.control),
        "other_ns": list(series.other),
        "control_spread_ns": spread(series.control),
        "other_spread_ns": spread(series.other),
        "error_ns": _number(series.error),
        "bound_ns": _number(bound),
        "result": "counted" if shift > bound else "not resolvable",
    }


def _number(value: Fraction) -> int | float:
    return int(value) if value.denominator == 1 else ceil_float(value)


def rank(rows: Rows) -> str | None:
    """The hop with the largest counted shift; None when no shift is beyond the noise rule."""
    counted = [r for r in rows if r["result"] == "counted"]
    return str(max(counted, key=lambda r: int(r["shift_ns"]))["hop"]) if counted else None


def hops_of(chain: Mapping[str, Any], contract: Mapping[str, Any], branch: str | None) -> list[str]:
    """The ids of the hops a contract's span covers, in chain order."""
    source, target = contract["spans"]
    span = find_span(chain, source, target, branch)
    pairs = span.hops or next(
        tuple((h.source, h.target) for h in path)
        for name, path in branches(chain)
        if name == span.branch
    )
    return [hop for hop, pair in hop_ids(chain).items() if pair in pairs]


def component_of(chain: Mapping[str, Any], hop: str | None) -> str | None:
    """The component the chain declares for a hop, if any."""
    for hop_id, declared in zip(hop_ids(chain), chain["hops"], strict=True):
        if hop_id == hop and "component" in declared:
            return str(declared["component"])
    return None


def compare(
    ctx: Context, contract_id: str, control: Sequence[CaptureView], other: Sequence[CaptureView]
) -> Rows:
    """Every hop of the contract's span, control arm against another arm."""
    chain = ctx.target.chain or {}
    contract = ctx.plan.contracts.by_id[contract_id]
    branch = ctx.plan.branch_of.get(contract_id)
    pairs, floor = hop_ids(chain), item_floor(contract)
    rows = []
    for hop in hops_of(chain, contract, branch):
        span = find_span(chain, *pairs[hop], branch)
        error = Fraction(0)
        series: list[tuple[int, ...]] = []
        for views in (control, other):
            found = [sample([one], span) for one in views]
            for one, data in zip(views, found, strict=True):
                if len(data.values) < floor:
                    raise _Stop(
                        f"too few items for hop {hop} in {one.name}: {len(data.values)}, "
                        f"needs {floor}"
                    )
            error = max(error, *(data.error for data in found))
            series.append(tuple(round(statistic(d.values, contract["objective"])) for d in found))
        rows.append(shift_row(HopSeries(hop, series[0], series[1], error)))
    return rows


class _Stop(Exception):
    """The loop ends with ``no verdict`` for the given reason."""


@dataclass
class LoopResult:
    """What one loop found."""

    taken: list[Taken] = field(default_factory=list)
    compliance: Rows = field(default_factory=list)
    attribution: Rows = field(default_factory=list)
    controls: Rows = field(default_factory=list)
    violated: bool = False
    attributed: str | None = None
    outcome: str = NO_VERDICT
    reason: str = ""


def _named(row: Mapping[str, Any]) -> str:
    name = f"contract {row['contract']}" + (f" (hop {row['hop']})" if "hop" in row else "")
    why = f" ({'; '.join(row['reasons'])})" if row["reasons"] else ""
    return f"{name}: {row['verdict']}{why}"


def _parts(taken: Sequence[Taken]) -> dict[str, Any]:
    """The target's own counters over each window, by arm: recorded beside the ranking."""
    found: dict[str, Any] = {}
    for one in taken:
        if "parts" in one.entry:
            found.setdefault(one.entry["arm"], []).append(one.entry["parts"])
    return found


class _Loop:
    """One pass through the loop."""

    def __init__(self, ctx: Context, number: int | None, prefix: str) -> None:
        self.ctx, self.number, self.prefix = ctx, number, prefix
        self.result = LoopResult()
        self.arms = {arm["id"]: arm for arm in ctx.plan.effective["arms"]}
        self.condition = self.arms[CONTROL]["condition"]
        self.tag = {"loop": number} if number is not None else {}

    def measure(self, arm: Mapping[str, Any], control: str | None = None) -> list[Taken]:
        """Every repetition of one arm, refused if the host rebooted since the first capture."""
        done = []
        for repetition in range(1, int(self.ctx.plan.effective["repetitions"]) + 1):
            place = Place(repetition, self.number, control)
            one = take(self.ctx, arm, place, f"{self.prefix}{arm['id']}-r{repetition}")
            self.result.taken.append(one)
            done.append(one)
            boots = {t.bundle["environment"].get("boot_id") for t in self.result.taken}
            if len(boots) > 1:
                raise LoopRefused("boot_id changed between arms; the arms are not comparable")
        return done

    def comply(self, taken: Sequence[Taken]) -> Rows:
        """The pass contracts' rows under the loop's condition for one arm; all rows recorded."""
        rows = compliance_of(self.ctx, [t.view for t in taken])
        here = [r for r in rows if r["condition"] == self.condition]
        self.result.compliance += here
        return [r for r in here if r["contract"] in self.ctx.plan.pass_ids]

    def not_run(self) -> Rows:
        """Rows of the contracts' other conditions, which a loop does not run."""
        return [r for r in compliance_of(self.ctx, ()) if r["condition"] != self.condition]

    def attribute(self, contract: str, arms: Mapping[str, Sequence[Taken]], against: str) -> Rows:
        """Compare one arm with the control arm and record it."""
        views = {name: [t.view for t in taken] for name, taken in arms.items()}
        rows = compare(self.ctx, contract, views[CONTROL], views[against])
        attributed = self.result.attributed if against == VERIFY else rank(rows)
        component = component_of(self.ctx.target.chain or {}, attributed)
        self.result.attribution.append(
            {
                **self.tag,
                "contract": contract,
                "compared": against,
                "noise_rule": self.ctx.plan.effective["decision"]["noise_rule"],
                "hops": rows,
                "attributed": attributed,
                **({"component": component} if component else {}),
                "parts": _parts([*arms[CONTROL], *arms[against]]),
            }
        )
        return rows

    def violated(self, taken: Mapping[str, Sequence[Taken]]) -> str:
        """The contract the candidate fails; stops the loop when there is nothing to attribute."""
        control_rows = self.comply(taken[CONTROL])
        rows = self.comply(taken[CANDIDATE])
        if all(r["verdict"] == "pass" for r in rows):
            raise _Stop(NO_VIOLATION)
        failed = [r["contract"] for r in rows if r["verdict"] == "fail"]
        if not failed:
            raise _Stop("; ".join(_named(r) for r in rows if r["verdict"] != "pass"))
        self.result.violated = True
        contract = next(c for c in self.ctx.plan.pass_ids if c in failed)
        invalid = [
            r
            for r in control_rows
            if r["contract"] == contract and r["verdict"] not in ("pass", "fail")
        ]
        if invalid:
            raise _Stop("control arm: " + "; ".join(_named(r) for r in invalid))
        return contract

    def control_for(self, hop: str) -> dict[str, str]:
        """The control the profile declares for the hop's component, or, for a hop without a
        component, for the hop itself."""
        component = component_of(self.ctx.target.chain or {}, hop)
        key, wanted = ("component", component) if component else ("hop", hop)
        for control in self.ctx.fixture.spec.get("controls", []):
            if control.get(key) == wanted:
                named = {"component": component} if component else {}
                return {"id": str(control["id"]), "hop": hop, **named}
        where = f"{hop}, component {component}" if component else hop
        raise _Stop(f"no declared control for the hop ({where})")

    def steps(self) -> None:
        """Profile, attribute, control, verify; ``result`` holds what each step found."""
        result = self.result
        taken = {name: self.measure(self.arms[name]) for name in (CONTROL, CANDIDATE)}
        contract = self.violated(taken)
        result.attributed = rank(self.attribute(contract, taken, CANDIDATE))
        if result.attributed is None:
            raise _Stop(NOT_RESOLVABLE)
        control = self.control_for(result.attributed)
        result.controls.append({**self.tag, **control})
        arm = {**self.arms[CANDIDATE], "id": VERIFY}
        taken[VERIFY] = self.measure(arm, control["id"])
        failing = [_named(r) for r in self.comply(taken[VERIFY]) if r["verdict"] != "pass"]
        failing += [
            f"hop {r['hop']}: shift {r['shift_ns']} ns beyond the noise rule ({r['bound_ns']} ns)"
            for r in self.attribute(contract, taken, VERIFY)
            if r["result"] == "counted"
        ]
        result.outcome = REJECTED if failing else VERIFIED
        result.reason = (
            "; ".join(failing)
            if failing
            else "every contract passes and no hop shifts beyond the noise rule"
        )

    def run(self) -> LoopResult:
        """All steps; a step that cannot conclude ends the loop with ``no verdict``."""
        try:
            self.steps()
        except _Stop as stop:
            self.result.outcome, self.result.reason = NO_VERDICT, str(stop)
        except CalibrationFailed as exc:
            self.result.compliance += compliance_of(self.ctx, [exc.failed])
            raise
        return self.result


def loop(plan: Plan, out: Path, options: RunOptions | None = None) -> dict[str, Any]:
    """Run the loop once; write and return ``out/record.json``."""
    check_plan(plan)
    ctx = prepare(plan, out, options or RunOptions())
    one = _Loop(ctx, None, "")
    try:
        result = one.run()
    except CalibrationFailed:
        write_compliance(plan.contracts, one.result.compliance, out)
        raise
    rows = [*result.compliance, *one.not_run()]
    write_compliance(plan.contracts, rows, out)
    findings = {
        "compliance": rows,
        "attribution": result.attribution,
        "controls": result.controls,
        "verification": {"outcome": result.outcome, "reason": result.reason},
    }
    return record_of(ctx, result.taken, findings)


@dataclass(frozen=True)
class Expectation:
    """What every loop of a self-test must find."""

    outcome: str
    hop: str | None
    component: str | None
    band: tuple[int, int] | None

    def judge(self, number: int, result: LoopResult, chain: Mapping[str, Any]) -> dict[str, Any]:
        """One loop's entry in the record, with whether it met the expectation."""
        component = component_of(chain, result.attributed)
        shift = _shift(result)
        within = (
            shift is not None and self.band is not None and (self.band[0] <= shift <= self.band[1])
        )
        if self.outcome == NO_VERDICT:
            met = result.reason in (NO_VIOLATION, NOT_RESOLVABLE)  # both end before attribution
        else:
            met = (
                result.violated
                and result.outcome == VERIFIED
                and self.hop in (None, result.attributed)
                and self.component in (None, component)
                and (self.band is None or within)
            )
        return {
            "loop": number,
            "violated": result.violated,
            "attributed": result.attributed,
            "component": component,
            **({"shift_ns": shift} if shift is not None else {}),
            **({"within_band": within} if self.band is not None else {}),
            "outcome": result.outcome,
            "reason": result.reason,
            "met": met,
            "compliance": result.compliance,
        }


def _shift(result: LoopResult) -> int | None:
    """The attributed hop's shift, candidate against control."""
    if result.attributed is None:
        return None
    rows = result.attribution[0]["hops"]
    return next(int(r["shift_ns"]) for r in rows if r["hop"] == result.attributed)


def expectation(plan: Plan, chain: Mapping[str, Any]) -> Expectation:
    """Read the manifest's ``selftest``; refuse one that expects nothing a loop could miss."""
    where, declared = plan.path, plan.effective.get("selftest")
    if declared is None:
        raise PlanError(f"{where}: no selftest declared")
    outcome = declared.get("expected_outcome", VERIFIED)
    hop, component = declared.get("expected_hop"), declared.get("expected_component")
    if outcome == VERIFIED and hop is None and component is None:
        raise PlanError(f"{where}: selftest needs expected_hop or expected_component")
    if outcome == NO_VERDICT and (hop or component or "band" in declared):
        raise PlanError(f"{where}: selftest expects no verdict, so no hop, component or band")
    if hop is not None and hop not in hop_ids(chain):
        raise PlanError(f"{where}: selftest.expected_hop '{hop}' is not a hop")
    if component is not None and component not in {h.get("component") for h in chain["hops"]}:
        raise PlanError(f"{where}: selftest.expected_component '{component}' is on no hop")
    band = None
    if "band" in declared:
        ends = [quantity_ns(declared["band"][end], f"{where}: band") for end in ("low", "high")]
        if ends[0] > ends[1]:
            raise PlanError(f"{where}: selftest.band is empty")
        band = (ends[0], ends[1])
    return Expectation(outcome, hop, component, band)


def selftest(
    plan: Plan,
    out: Path,
    options: RunOptions | None = None,
    progress: Callable[[str], None] = lambda _line: None,
) -> dict[str, Any]:
    """Repeat the loop ``selftest.count`` times and judge every loop by the manifest's
    expectation. A loop that breaks off is recorded as not met, and the others still run."""
    check_plan(plan)
    ctx = prepare(plan, out, options or RunOptions())
    chain = ctx.target.chain or {}
    expected = expectation(plan, chain)
    count = int(plan.effective["selftest"]["count"])
    results: list[LoopResult] = []
    loops: Rows = []
    for number in range(1, count + 1):
        one = _Loop(ctx, number, f"loop-{number:02d}/")
        broken = None
        try:
            one.run()
        except (HopboundFileError, FixtureError) as exc:
            broken = f"loop broken off: {exc}"
            one.result.outcome, one.result.reason = NO_VERDICT, broken
        results.append(one.result)
        entry = expected.judge(number, one.result, chain)
        loops.append(entry)
        shift = f", shift {entry['shift_ns']} ns" if "shift_ns" in entry else ""
        progress(
            f"loop {number}/{count}: {'met' if entry['met'] else 'NOT MET'}: attributed "
            f"{entry['attributed'] or 'nothing'}{shift}, {entry['outcome']} ({entry['reason']})"
        )
    unmet = [str(entry["loop"]) for entry in loops if not entry["met"]]
    findings = {
        "attribution": [a for r in results for a in r.attribution],
        "controls": [c for r in results for c in r.controls],
        "selftest": {
            "count": count,
            "expected_outcome": expected.outcome,
            **({"expected_hop": expected.hop} if expected.hop else {}),
            **({"expected_component": expected.component} if expected.component else {}),
            **({"band_ns": list(expected.band)} if expected.band else {}),
            "loops": loops,
        },
        "verification": {
            "outcome": REJECTED if unmet else VERIFIED,
            "reason": f"{count - len(unmet)} of {count} loops met the manifest's expectation"
            + (f"; not met: loop {', '.join(unmet)}" if unmet else ""),
        },
    }
    return record_of(ctx, [t for r in results for t in r.taken], findings)
