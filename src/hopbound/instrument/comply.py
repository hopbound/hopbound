# SPDX-License-Identifier: Apache-2.0
# Copyright 2026 Lei Zhou
"""Timing contracts: the contract file and what makes one usable.

``load_contracts`` reads a contract file and refuses what its schema cannot express: a threshold
that is not a whole number of ns, a sample floor too small for its quantile, a target fraction
that contradicts the statistic, an objective without a threshold where a verdict needs one.
"""

from __future__ import annotations

import math
from collections.abc import Mapping
from dataclasses import dataclass
from fractions import Fraction
from pathlib import Path
from types import MappingProxyType
from typing import Any

from hopbound.instrument.files import HopboundFileError, load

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
