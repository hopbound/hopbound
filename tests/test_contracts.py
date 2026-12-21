# SPDX-License-Identifier: Apache-2.0
# Copyright 2026 Lei Zhou
"""Contract files and the other new schema fields: each accepted, and refused when wrong."""

from __future__ import annotations

import copy
from pathlib import Path
from typing import Any

import pytest
import yaml

from hopbound.instrument.comply import (
    ContractError,
    exact,
    item_floor,
    load_contracts,
    quantity_ns,
    resolve,
)
from hopbound.instrument.files import HopboundFileError, check, load

MS4 = {"value": 4, "unit": "ms"}
FULL: dict[str, Any] = {
    "id": "c1",
    "spans": ["b-emit", "b-sink"],
    "definition": "reaction_time",
    "status": "assumed",
    "source": "test",
    "date": "2026-01-01",
    "objective": {
        "statistic": "quantile",
        "quantile": 0.99,
        "threshold": MS4,
        "target_fraction": 0.99,
        "window": "run",
    },
    "min_items": 100,
    "conditions": [
        {"id": "idle", "aggressors": []},
        {"id": "cpu-high", "aggressors": [{"id": "cpu", "level": "high"}], "input": "x"},
    ],
    "hop_budgets": [{"hop": "stage", "threshold": {"value": 2.5, "unit": "ms"}}],
    "policy": {
        "fault": "b-fault",
        "detected": "b-detected",
        "reaction": "b-reaction",
        "detection": {"value": 10, "unit": "ms"},
        "reaction_time": {"value": 20, "unit": "ms"},
        "ftti": {"value": 100, "unit": "ms"},
    },
}


def changed(path: str, value: Any) -> dict[str, Any]:
    """FULL with one field (dotted path) set, or removed when ``value`` is None."""
    contract = copy.deepcopy(FULL)
    *parents, last = path.split(".")
    node: Any = contract
    for key in parents:
        node = node[int(key)] if isinstance(node, list) else node[key]
    if value is None:
        del node[last]
    else:
        node[last] = value
    return contract


def write(tmp_path: Path, *contracts: dict[str, Any], version: str = "1") -> Path:
    path = tmp_path / "contracts.yaml"
    data = {"schema": "hopbound/contract/v0", "version": version, "contracts": list(contracts)}
    path.write_text(yaml.safe_dump(data), encoding="utf-8")
    return path


def test_every_new_field_is_accepted(tmp_path: Path) -> None:
    contracts = load_contracts(write(tmp_path, FULL, version="7"))
    assert contracts.version == "7"
    assert contracts.by_id["c1"] == FULL


@pytest.mark.parametrize("status", ["assumed", "agreed", "proposed", "derived", "missing"])
def test_statuses_accepted(tmp_path: Path, status: str) -> None:
    load_contracts(write(tmp_path, changed("status", status)))


@pytest.mark.parametrize(
    ("path", "value", "message"),
    [
        ("definition", None, "'definition' is a required property"),
        ("status", "guessed", "'guessed' is not one of"),
        ("objective.statistic", "median", "'median' is not one of"),
        ("objective.quantile", None, "'quantile' is a required property"),
        ("objective.quantile", 1, "greater than or equal to the maximum"),
        ("objective.statistic", "max", "quantile given, but the statistic is max"),
        ("objective.window", "day", "'run' was expected"),
        ("objective.threshold", {"value": 4, "unit": "min"}, "'min' is not one of"),
        ("objective.threshold", {"value": 0, "unit": "ms"}, "less than or equal to the minimum"),
        ("objective.surprise", 1, "'surprise' was unexpected"),
        ("conditions", None, "'conditions' is a required property"),
        ("conditions.1.aggressors", None, "'aggressors' is a required property"),
        ("conditions.1.surprise", 1, "'surprise' was unexpected"),
        ("hop_budgets.0.threshold", None, "'threshold' is a required property"),
        ("policy.ftti", None, "'ftti' is a required property"),
        ("min_items", 0, "less than the minimum"),
        ("date", "yesterday", "does not match"),
        ("status", "conflicting", "'values' is a required property"),
        (
            "values",
            [{"threshold": MS4, "source": "a", "date": "2026-01-01"}] * 2,
            "conflicting only",
        ),
        # not expressible in the schema: the loader's own refusals
        ("objective.threshold", None, "no threshold"),
        ("objective.threshold", {"value": 0.5, "unit": "ns"}, "not a whole number of ns"),
        ("objective.target_fraction", 0.9, "contradicts the statistic"),
        ("min_items", 99, "min_items 99 is below 100"),
        ("objective", None, "hop_budgets need an objective"),
        ("policy.ftti", {"value": 0.5, "unit": "ns"}, "not a whole number of ns"),
    ],
)
def test_wrong_fields_are_refused(tmp_path: Path, path: str, value: Any, message: str) -> None:
    with pytest.raises(HopboundFileError, match=message):
        load_contracts(write(tmp_path, changed(path, value)))


def test_a_mean_takes_no_target_fraction(tmp_path: Path) -> None:
    objective = {"statistic": "mean", "threshold": MS4}
    load_contracts(write(tmp_path, changed("objective", objective)))
    with pytest.raises(ContractError, match="a mean has no target_fraction"):
        load_contracts(write(tmp_path, changed("objective", {**objective, "target_fraction": 1})))


def test_repeated_ids_are_refused(tmp_path: Path) -> None:
    with pytest.raises(ContractError, match="contract id used twice: c1"):
        load_contracts(write(tmp_path, FULL, FULL))
    twice = changed("conditions", [{"id": "idle", "aggressors": []}] * 2)
    with pytest.raises(ContractError, match="condition id used twice: idle"):
        load_contracts(write(tmp_path, twice))


def test_resolve_refuses_unknown_retired_and_empty(tmp_path: Path) -> None:
    bare = {k: FULL[k] for k in ("spans", "definition", "status", "source")}
    contracts = load_contracts(
        write(tmp_path, FULL, {**bare, "id": "old", "status": "retired"}, {**bare, "id": "bare"})
    )
    assert resolve(contracts, "c1") == FULL
    for name, message in (("c9", "no contract"), ("old", "retired"), ("bare", "no objective")):
        with pytest.raises(ContractError, match=message):
            resolve(contracts, name)


def test_numbers_are_taken_as_written() -> None:
    assert quantity_ns({"value": 2.3, "unit": "us"}, "x") == 2300  # 2.3 * 1000 is not exact
    assert exact(0.99) * 100 == 99
    # 1 - 0.99 in binary floats is slightly above 0.01; the exact floor is 100
    assert item_floor({"objective": {"statistic": "quantile", "quantile": 0.99}}) == 100
    assert item_floor({"objective": {"statistic": "max"}}) == 1
    assert item_floor({"objective": {"statistic": "max"}, "min_items": 9}) == 9


def manifest(**changes: Any) -> dict[str, Any]:
    return {"schema": "hopbound/manifest/v0", "chain": "c.yaml", **changes}


@pytest.mark.parametrize("cause", ["none", "stage cpu-quota", "stage cpu-quota high"])
def test_manifest_fields_accepted(cause: str) -> None:
    arm = {"id": "control", "condition": "idle", "cause": cause}
    data = manifest(arms=[arm], selftest={"expected_hop": "stage", "count": 20})
    check(data, "manifest", Path("m"))


@pytest.mark.parametrize(
    "bad",
    [
        {"arms": [{"id": "a", "cause": "stage"}]},
        {"arms": [{"id": "a", "cause": "a b c d"}]},
        {"arms": [{"id": "a", "condition": "not an id"}]},
        {"decision": {"noise_rule": "sigma"}},
        {"selftest": {"expected_hop": "stage"}},
        {"selftest": {"expected_hop": "stage", "count": 0}},
    ],
)
def test_manifest_fields_refused(bad: dict[str, Any]) -> None:
    with pytest.raises(HopboundFileError):
        check(manifest(**bad), "manifest", Path("m"))


def fixture(**changes: Any) -> dict[str, Any]:
    actions = {"status": {"script": "scripts/status"}}
    return {"schema": "hopbound/fixture/v0", "actions": actions, **changes}


def test_fixture_fields() -> None:
    load_ = {"id": "cpu", "levels": ["low", "high"]}
    effect = {"part": "stage", "counter": "nr_throttled"}
    good = fixture(
        loads=[{**load_, "nominal": {"low": 0.3, "high": {"per_cpu": 0.9}}}],
        injections=[{"point": "stage", "kind": "cpu-quota", "effect": effect}],
        controls=[{"id": "restore", "hop": "stage"}],
    )
    check(good, "fixture", Path("f"))
    for bad in (
        fixture(loads=[{**load_, "nominal": {"low": 0}}]),
        fixture(loads=[{**load_, "nominal": {"low": {"per_core": 1}}}]),
        fixture(injections=[{"point": "s", "kind": "k", "effect": {"part": "stage"}}]),
        fixture(controls=[{"id": "restore", "hop": 3}]),
    ):
        with pytest.raises(HopboundFileError):
            check(bad, "fixture", Path("f"))


def test_existing_profiles_validate_unchanged() -> None:
    files = sorted((Path(__file__).parent.parent / "profiles").glob("*/*.yaml"))
    assert len(files) >= 11
    for path in files:
        load(path)
