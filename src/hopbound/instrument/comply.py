# SPDX-License-Identifier: Apache-2.0
# Copyright 2026 Lei Zhou
"""Timing contracts and the mask test: contracts against ledgers, one verdict per row.

``load_contracts`` reads a contract file and refuses what its schema cannot express: a threshold
that is not a whole number of ns, a sample floor too small for its quantile, a target fraction
that contradicts the statistic, an objective without a threshold where a verdict needs one.

``comply`` applies fixed rules in order, the first that applies decides: a failed instrument check
(calibration ``fail``, a silent probe) is ``failed check``; a condition no arm ran, an aggressor
without evidence that it ran, or too few items is ``incomplete``; a condition the contract does
not assume is ``outside``; then the statistic decides, with the stated measurement error: ``pass``
or ``fail`` only when the error cannot change the answer. All arithmetic is exact.
"""

from __future__ import annotations

import math
from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from fractions import Fraction
from pathlib import Path
from types import MappingProxyType
from typing import Any

from hopbound.instrument.clocks import ceil_float
from hopbound.instrument.decode import sha256_file
from hopbound.instrument.files import HopboundFileError, check, dump_json, load
from hopbound.instrument.ledger import branches

UNIT_NS = MappingProxyType({"ns": 1, "us": 1_000, "ms": 1_000_000, "s": 1_000_000_000})


class ContractError(HopboundFileError):
    """A contract file, or a contract named by a manifest, that cannot be used."""


def exact(value: float) -> Fraction:
    """A number as written in the file (0.99 is 99/100, not the nearest binary float)."""
    return Fraction(str(value))


def quantity_ns(quantity: Mapping[str, Any], where: str) -> int:
    """``{value, unit}`` in integer ns; refused when it is not a whole number of ns."""
    value = exact(quantity["value"]) * UNIT_NS[quantity["unit"]]
    if value.denominator != 1:
        raise ContractError(
            f"{where}: {quantity['value']} {quantity['unit']} is not a whole number of ns"
        )
    return int(value)


@dataclass(frozen=True)
class Contracts:
    """A validated contract file."""

    path: Path
    version: str | None
    by_id: Mapping[str, Mapping[str, Any]]


def item_floor(contract: Mapping[str, Any]) -> int:
    """The least number of items a verdict needs: ``min_items``, else what the statistic needs."""
    objective = contract["objective"]
    needed = 1
    if objective["statistic"] == "quantile":
        needed = math.ceil(1 / (1 - exact(objective["quantile"])))
    return max(needed, int(contract.get("min_items", needed)))


def _check_objective(contract: Mapping[str, Any], where: str) -> None:
    objective = contract["objective"]
    status, statistic = contract["status"], objective["statistic"]
    if "quantile" in objective and statistic != "quantile":
        raise ContractError(f"{where}: quantile given, but the statistic is {statistic}")
    if "threshold" in objective:
        quantity_ns(objective["threshold"], where)
    elif status not in ("missing", "conflicting"):
        raise ContractError(f"{where}: objective has no threshold (status {status})")
    if "target_fraction" in objective:
        implied = {"max": Fraction(1), "quantile": exact(objective.get("quantile", 1))}
        if statistic not in implied:
            raise ContractError(f"{where}: a mean has no target_fraction")
        if exact(objective["target_fraction"]) != implied[statistic]:
            raise ContractError(
                f"{where}: target_fraction {objective['target_fraction']} contradicts the "
                f"statistic (implied: {float(implied[statistic])})"
            )
    floor = item_floor({**contract, "min_items": 1})
    if contract.get("min_items", floor) < floor:
        raise ContractError(
            f"{where}: min_items {contract['min_items']} is below {floor}, the least that "
            f"supports quantile {objective['quantile']}"
        )


def _duplicates(ids: list[str]) -> list[str]:
    return sorted({i for i in ids if ids.count(i) > 1})


def load_contracts(path: Path) -> Contracts:
    """Read and validate a contract file."""
    data = load(path, expect="contract").data
    repeated = _duplicates([c["id"] for c in data["contracts"]])
    if repeated:
        raise ContractError(f"{path}: contract id used twice: {', '.join(repeated)}")
    for contract in data["contracts"]:
        where = f"{path}: contract {contract['id']}"
        if "values" in contract and contract["status"] != "conflicting":
            raise ContractError(f"{where}: values are for status conflicting only")
        repeated = _duplicates([c["id"] for c in contract.get("conditions", [])])
        if repeated:
            raise ContractError(f"{where}: condition id used twice: {', '.join(repeated)}")
        if "objective" in contract:
            _check_objective(contract, where)
        elif "hop_budgets" in contract:
            raise ContractError(f"{where}: hop_budgets need an objective (its statistic)")
        for entry in [*contract.get("values", []), *contract.get("hop_budgets", [])]:
            quantity_ns(entry["threshold"], where)
        for name in ("detection", "reaction_time", "ftti"):
            if name in contract.get("policy", {}):
                quantity_ns(contract["policy"][name], where)
    return Contracts(path, data.get("version"), {c["id"]: c for c in data["contracts"]})


def resolve(contracts: Contracts, contract_id: str) -> Mapping[str, Any]:
    """The contract a manifest names; an unknown or a retired one is refused."""
    contract = contracts.by_id.get(contract_id)
    if contract is None:
        raise ContractError(f"{contracts.path}: no contract '{contract_id}'")
    if contract["status"] == "retired":
        raise ContractError(f"{contracts.path}: contract '{contract_id}' is retired")
    if "objective" not in contract:
        raise ContractError(f"{contracts.path}: contract '{contract_id}' has no objective")
    return contract


@dataclass(frozen=True)
class CaptureView:
    """What compliance needs of one capture: where it ran, its validity, and its ledger rows."""

    arm: str
    repetition: int
    condition: str | None
    positivity: Sequence[Mapping[str, Any]]
    calibration: str
    reasons: Sequence[str]
    silent: Sequence[str]
    rows: Sequence[Mapping[str, Any]]

    @property
    def name(self) -> str:
        """``<arm> r<repetition>``."""
        return f"{self.arm} r{self.repetition}"


def silent_probes(bundle: Mapping[str, Any]) -> list[str]:
    """Probes declared observed that produced no event in the window."""
    probes = bundle["calibration"]["probes"]
    return sorted(
        p for p, c in probes.items() if c["silent"] and c["armed"] != "declared_unobserved"
    )


def _verified(run_dir: Path, name: str, digest: str) -> Path:
    path = (run_dir / name).resolve()
    if not path.is_relative_to(run_dir.resolve()) or not path.is_file():
        raise HopboundFileError(f"{run_dir}: {name} missing")
    if sha256_file(path) != digest:
        raise HopboundFileError(f"{run_dir}: checksum of {name} does not verify")
    return path


def view(run_dir: Path, entry: Mapping[str, Any]) -> CaptureView:
    """One record capture entry as a view; its bundle and ledger must match their checksums.

    A capture whose calibration failed has no ledger: it carries no rows.
    """
    bundle = load(_verified(run_dir, entry["bundle"] + "/bundle.json", entry["bundle_sha256"]))
    rows: Sequence[Mapping[str, Any]] = ()
    if entry["calibration"]["verdict"] != "fail":
        rows = load(_verified(run_dir, entry["ledger"], entry["ledger_sha256"]), "ledger").lines
    return CaptureView(
        entry["arm"],
        entry["repetition"],
        entry.get("condition"),
        entry.get("positivity", ()),
        entry["calibration"]["verdict"],
        entry["calibration"]["reasons"],
        silent_probes(bundle.data),
        rows,
    )


@dataclass(frozen=True)
class Span:
    """A boundary pair on one branch of the chain, and the hops between them."""

    source: str
    target: str
    branch: str
    hops: tuple[tuple[str, str], ...]
    whole: bool  # the pair the ledger reports as end to end


def find_span(
    chain: Mapping[str, Any], source: str, target: str, branch: str | None = None
) -> Span:
    """Place a contract's boundary pair on the chain; refused when no branch has both in order."""
    pair = chain.get("end_to_end")
    for name, path in branches(chain):
        if branch is not None and name != branch:
            continue
        nodes = [path[0].source, *(h.target for h in path)]
        ends = (pair["from"], pair["to"]) if pair else (nodes[0], nodes[-1])
        whole = (source, target) == ends
        between: tuple[tuple[str, str], ...] = ()
        if source in nodes and target in nodes and nodes.index(source) < nodes.index(target):
            hops = path[nodes.index(source) : nodes.index(target)]
            between = tuple((h.source, h.target) for h in hops)
        if whole or between:
            return Span(source, target, name, between, whole)
    where = f" on branch {branch}" if branch is not None else ""
    raise ContractError(f"no path from {source} to {target}{where} in the chain")


def hop_ids(chain: Mapping[str, Any]) -> dict[str, tuple[str, str]]:
    """Hop id (or ``from-to`` when it has none) -> its boundaries."""
    return {h.get("id", f"{h['from']}-{h['to']}"): (h["from"], h["to"]) for h in chain["hops"]}


def measured(row: Mapping[str, Any], span: Span) -> tuple[int, Fraction] | None:
    """The span's time for one ledger row and its stated error; None when it was not measured
    on the reference clock."""
    if span.whole:
        if "end_to_end_ns" not in row:
            return None
        return row["end_to_end_ns"], exact(row["end_to_end_error_ns"])
    by_pair = {(h["from"], h["to"]): h for h in row["hops"]}
    hops = [by_pair.get(pair) for pair in span.hops]
    total, error = 0, Fraction(0)
    for hop in hops:
        if hop is None or hop.get("unaligned"):
            return None
        total += hop["delta_ns"]
        error += exact(hop["error_ns"])
    return total, error


@dataclass(frozen=True)
class Sample:
    """The span's times over some captures, their largest stated error, and the items without."""

    values: tuple[int, ...]
    error: Fraction
    missing: int


def sample(views: Sequence[CaptureView], span: Span) -> Sample:
    """Every item with both boundaries, in the given captures."""
    values: list[int] = []
    error, missing = Fraction(0), 0
    for capture in views:
        for row in capture.rows:
            if row["branch"] != span.branch:
                continue
            found = measured(row, span)
            if found is None:
                missing += 1
                continue
            values.append(found[0])
            error = max(error, found[1])
    return Sample(tuple(values), error, missing)


def statistic(values: Sequence[int], objective: Mapping[str, Any]) -> Fraction:
    """The objective's statistic, exact. A quantile is the nearest rank (an observed value), so
    "the q-quantile is within the threshold" says "at least q of the items are"."""
    if objective["statistic"] == "max":
        return Fraction(max(values))
    if objective["statistic"] == "mean":
        return Fraction(sum(values), len(values))
    rank = math.ceil(exact(objective["quantile"]) * len(values))
    return Fraction(sorted(values)[rank - 1])


def judge(value: Fraction, error: Fraction, threshold: int) -> str:
    """Error-aware verdict: pass or fail only when the stated error cannot change it."""
    if value + error <= threshold:
        return "pass"
    if value - error > threshold:
        return "fail"
    return "incomplete"


def _number(value: Fraction) -> int | float:
    return int(value) if value.denominator == 1 else ceil_float(value)


@dataclass(frozen=True)
class _Check:
    """One line of the mask: a contract's span or one of its hops, against one threshold."""

    contract: Mapping[str, Any]
    span: Span
    threshold: int | None
    source: str
    hop: str | None = None

    def row(
        self, condition: str | None, arms: Sequence[str], verdict: str, reasons: Sequence[str]
    ) -> dict[str, Any]:
        """The fields every compliance row has."""
        return {
            "contract": self.contract["id"],
            "condition": condition,
            **({"hop": self.hop} if self.hop else {}),
            "arms": list(arms),
            "status": self.contract["status"],
            "source": self.source,
            "verdict": verdict,
            "n": 0,
            "statistic": self.contract["objective"]["statistic"],
            **({"threshold_ns": self.threshold} if self.threshold is not None else {}),
            "reasons": list(reasons),
        }


def _checks(
    contract: Mapping[str, Any], chain: Mapping[str, Any], branch: str | None
) -> list[_Check]:
    """The contract's end-to-end line (one per value when its sources conflict) and hop lines."""
    where = f"contract {contract['id']}"
    span = find_span(chain, contract["spans"][0], contract["spans"][1], branch)
    source = str(contract["source"])
    if contract["status"] == "conflicting":
        lines = [
            _Check(contract, span, quantity_ns(v["threshold"], where), str(v["source"]))
            for v in contract["values"]
        ]
    else:
        given = contract["objective"].get("threshold")
        threshold = quantity_ns(given, where) if given else None
        lines = [_Check(contract, span, threshold, source)]
    pairs = hop_ids(chain)
    for budget in contract.get("hop_budgets", []):
        if budget["hop"] not in pairs:
            raise ContractError(f"{where}: no hop '{budget['hop']}' in the chain")
        hop_span = find_span(chain, *pairs[budget["hop"]], branch)
        threshold = quantity_ns(budget["threshold"], where)
        lines.append(_Check(contract, hop_span, threshold, source, budget["hop"]))
    return lines


def _silent_aggressors(capture: CaptureView, condition: Mapping[str, Any]) -> list[str]:
    """Why a capture does not show its condition's aggressors: each must have positive evidence,
    and none may run that the condition does not list."""
    found = {(p["load"], p["level"]): p for p in capture.positivity}
    wanted = {(a["id"], a["level"]) for a in condition["aggressors"] if a["level"] != "idle"}
    problems = []
    for load_id, level in sorted(wanted):
        evidence = found.get((load_id, level))
        if evidence is None or not evidence["holds"]:
            why = evidence.get("reason", "no use measured") if evidence else "no evidence"
            problems.append(f"aggressor silent: {load_id} {level} in {capture.name} ({why})")
    for load_id, level in sorted(set(found) - wanted):
        problems.append(f"{capture.name} ran {load_id} {level}, not in the condition")
    return problems


def _judge_condition(
    line: _Check, condition: Mapping[str, Any], views: Sequence[CaptureView]
) -> dict[str, Any]:
    """One compliance row: the rules in their fixed order, the first that applies decides."""
    arms = list(dict.fromkeys(v.arm for v in views))
    broken = [
        f"{v.name}: calibration fail: {'; '.join(v.reasons)}"
        for v in views
        if v.calibration == "fail"
    ]
    broken += [f"{v.name}: probe {p} silent" for v in views for p in v.silent]
    if broken:
        return line.row(condition["id"], arms, "failed check", broken)
    if not views:
        return line.row(condition["id"], arms, "incomplete", ["condition not run"])
    excluded: dict[str, list[str]] = {}
    for capture in views:
        problems = _silent_aggressors(capture, condition)
        if problems:
            excluded.setdefault(capture.arm, []).extend(problems)
    reasons = [reason for arm in excluded.values() for reason in arm]
    kept = [v for v in views if v.arm not in excluded]
    if not kept:
        return line.row(condition["id"], arms, "incomplete", reasons)
    data = sample(kept, line.span)
    row = line.row(condition["id"], list(dict.fromkeys(v.arm for v in kept)), "", reasons)
    row.update({"n": len(data.values), "missing": data.missing})
    if not data.values:
        row["verdict"] = "incomplete"
        row["reasons"].append("too few items: 0")
        return row
    value = statistic(data.values, line.contract["objective"])
    row["statistic_ns"] = math.ceil(value)
    row["error_ns"] = _number(data.error)
    if line.threshold is not None:
        over = [v - line.threshold for v in data.values if v > line.threshold]
        row["violations"] = len(over)
        row["worst_excess_ns"] = max(over, default=0)
        row["margin_ns"] = line.threshold - row["statistic_ns"]
    floor = item_floor(line.contract)
    if len(data.values) < floor:
        row["verdict"] = "incomplete"
        row["reasons"].append(f"too few items: {len(data.values)}, needs {floor}")
    elif line.contract["status"] == "missing" or line.threshold is None:
        row["verdict"] = "no verdict"
        row["reasons"].append("the contract has no agreed value; measured only")
    else:
        row["verdict"] = judge(value, data.error, line.threshold)
        if row["verdict"] == "incomplete":
            row["reasons"].append("within measurement error")
    return row


def comply(
    contracts: Contracts,
    chain: Mapping[str, Any],
    views: Sequence[CaptureView],
    branch_of: Mapping[str, str] | None = None,
) -> list[dict[str, Any]]:
    """The mask test: one row per contract, condition and threshold, in declaration order.

    A retired contract and one without an objective have no row. An arm under a condition a
    contract does not assume gives that contract one ``outside`` row per such condition.
    """
    rows: list[dict[str, Any]] = []
    for contract_id, contract in contracts.by_id.items():
        if contract["status"] == "retired" or "objective" not in contract:
            continue
        lines = _checks(contract, chain, (branch_of or {}).get(contract_id))
        assumed = {c["id"] for c in contract["conditions"]}
        for condition in contract["conditions"]:
            here = [v for v in views if v.condition == condition["id"]]
            rows += [_judge_condition(line, condition, here) for line in lines]
        for other in dict.fromkeys(v.condition for v in views if v.condition not in assumed):
            arms = list(dict.fromkeys(v.arm for v in views if v.condition == other))
            why = (
                f"{', '.join(arms)}: condition {other} is not one the contract assumes"
                if other
                else f"{', '.join(arms)}: no condition declared"
            )
            rows.append(lines[0].row(other, arms, "outside", [why]))
    return rows


def document(contracts: Contracts, rows: Sequence[Mapping[str, Any]], path: Path) -> dict[str, Any]:
    """The content of ``compliance.json``; every row validates as a record's compliance row."""
    for row in rows:
        check(row, "record", path, "compliance_row")
    source: dict[str, Any] = {"sha256": sha256_file(contracts.path)}
    if contracts.version is not None:
        source["version"] = contracts.version
    return {"contracts": source, "compliance": list(rows)}


def write_compliance(contracts: Contracts, rows: Sequence[Mapping[str, Any]], out: Path) -> Path:
    """Write ``compliance.json`` into the run directory."""
    path = out / "compliance.json"
    path.write_text(dump_json(document(contracts, rows, path)), encoding="utf-8")
    return path


def lines(rows: Sequence[Mapping[str, Any]]) -> list[str]:
    """The rows as printed: verdict first, then what it rests on."""
    out = []
    for row in rows:
        name = row["contract"] + (f"/{row['hop']}" if "hop" in row else "")
        text = f"{row['verdict']:13} {name} under {row['condition'] or '(none declared)'}"
        if "statistic_ns" in row:
            text += f": n {row['n']}, {row['statistic']} {row['statistic_ns']} ns"
        if "margin_ns" in row:
            text += (
                f", margin {row['margin_ns']} ns, violations {row['violations']}, "
                f"worst excess {row['worst_excess_ns']} ns"
            )
        out.append(text + "".join(f"\n  {reason}" for reason in row["reasons"]))
    return out
