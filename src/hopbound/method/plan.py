# SPDX-License-Identifier: Apache-2.0
# Copyright 2026 Lei Zhou
"""The run plan: manifest with defaults, port declaration, identity hashes.

Paths in a manifest are relative to the working directory ``run`` is started from. Every field has
a default except ``chain`` and ``decision.pass``; ``run`` refuses a manifest without pass criteria
(``capture`` needs no manifest at all). Every contract named by ``decision.pass`` must be in the
profile's ``contracts.yaml`` and usable, and an arm that names one of its conditions must run
exactly that condition's aggressors. A port declaration missing a field is refused, naming it.
"""

from __future__ import annotations

import copy
import hashlib
import os
from collections.abc import Iterable, Iterator, Mapping
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from hopbound.instrument.comply import Contracts, load_contracts, resolve
from hopbound.instrument.files import HopboundFileError, load, parse_yaml

PORT_FIELDS = ("platform", "deployment", "coverage", "clocks", "differences")
DEFAULT_CAPTURE_S = 10.0
CAMPAIGN_TAG = "virtual"


class PlanError(HopboundFileError):
    """A manifest or port declaration that ``run`` refuses."""


def sha256_bytes(data: bytes) -> str:
    """Hex sha256."""
    return hashlib.sha256(data).hexdigest()


def profile_sha256(profile: Path) -> str:
    """The profile hash of a record without a ``profile_state``: every regular file on disk."""
    files = regular_files(profile)
    return hash_entries(
        (p.relative_to(profile).as_posix(), sha256_bytes(p.read_bytes())) for p in files
    )


def hash_entries(entries: Iterable[tuple[str, str]]) -> str:
    """SHA-256 over files sorted by POSIX relative path, as lines ``<relpath>\\0<sha256 of
    file>\\n``."""
    lines = "".join(f"{rel}\0{digest}\n" for rel, digest in sorted(entries))
    return sha256_bytes(lines.encode("utf-8", "surrogateescape"))


def regular_files(profile: Path) -> Iterator[Path]:
    """Every regular file under a directory. A symlink anywhere under it is refused."""
    for root, dirs, files in os.walk(profile, followlinks=False):
        for name in [*dirs, *files]:
            path = Path(root) / name
            if path.is_symlink():
                raise PlanError(f"{path}: symlink in the profile directory; refused")
        for name in files:
            path = Path(root) / name
            if not path.is_file():
                raise PlanError(f"{path}: not a regular file; refused")
            yield path


def _defaults(manifest: Mapping[str, Any]) -> dict[str, Any]:
    chain = Path(manifest["chain"])
    profile = manifest.get("target", {}).get("profile", chain.parent.as_posix())
    return {
        "target": {"profile": profile},
        "port": (Path(profile) / "port.yaml").as_posix(),
        "mode": "scored",
        "provenance": [CAMPAIGN_TAG],
        "input": {},
        "capture_s": DEFAULT_CAPTURE_S,
        "loads": [],
        "arms": [{"id": "R0"}],
        "repetitions": 1,
        "controls": [],
        "decision": {"noise_rule": "range"},
    }


@dataclass(frozen=True)
class Plan:
    """A manifest as written, the same with defaults applied, and its files."""

    path: Path
    written: dict[str, Any]
    effective: dict[str, Any]
    profile: Path
    chain: Path
    port_path: Path
    contracts: Contracts

    @property
    def pass_ids(self) -> tuple[str, ...]:
        """The contracts that decide, in the manifest's order."""
        return tuple(p["contract"] for p in self.effective["decision"]["pass"])

    @property
    def branch_of(self) -> dict[str, str]:
        """The branch a pass criterion names, by contract."""
        criteria = self.effective["decision"]["pass"]
        return {p["contract"]: p["branch"] for p in criteria if "branch" in p}


def _check_conditions(path: Path, effective: Mapping[str, Any], contracts: Contracts) -> None:
    """An arm under a contract's condition runs that condition's aggressors, no more, no less."""
    arms = {arm["id"]: arm for arm in effective["arms"]}
    for criterion in effective["decision"]["pass"]:
        contract = resolve(contracts, criterion["contract"])
        conditions = {c["id"]: c for c in contract["conditions"]}
        for arm in effective["arms"]:
            condition = conditions.get(arm.get("condition"))
            if condition is None:
                continue
            assumed = {a["id"]: a["level"] for a in condition["aggressors"] if a["level"] != "idle"}
            runs = {k: level for k, level in arm_loads(arm, arms).items() if level != "idle"}
            if runs != assumed:
                raise PlanError(
                    f"{path}: arm {arm['id']} declares condition {condition['id']} of contract "
                    f"{contract['id']} (aggressors {assumed or 'none'}) but runs {runs or 'none'}"
                )


def load_plan(path: Path) -> Plan:
    """Validate a manifest, apply defaults, and refuse what ``run`` cannot use."""
    written = load(path, expect="manifest").data
    effective = _defaults(written)
    for key, value in written.items():
        if isinstance(value, dict) and isinstance(effective.get(key), dict):
            effective[key] = {**effective[key], **copy.deepcopy(value)}
        else:
            effective[key] = copy.deepcopy(value)
    if not effective["decision"].get("pass"):
        raise PlanError(
            f"{path}: decision.pass is empty or absent; run refuses a plan without pass criteria"
        )
    if CAMPAIGN_TAG not in effective["provenance"]:
        raise PlanError(f"{path}: provenance must contain '{CAMPAIGN_TAG}' in this campaign")
    declared = {load_["id"]: load_["levels"] for load_ in effective["loads"]}
    arms = {arm["id"]: arm for arm in effective["arms"]}
    for arm in effective["arms"]:
        if "of" in arm and arm["of"] not in arms:
            raise PlanError(f"{path}: arm {arm['id']} is a control of unknown arm {arm['of']}")
        for aggressor, level in arm_loads(arm, arms).items():
            if aggressor not in declared:
                raise PlanError(f"{path}: arm {arm['id']} uses undeclared load {aggressor}")
            if level != "idle" and level not in declared[aggressor]:
                raise PlanError(
                    f"{path}: arm {arm['id']}: level {level} not declared for {aggressor}"
                )
    profile = Path(effective["target"]["profile"])
    contracts = load_contracts(profile / "contracts.yaml")
    _check_conditions(path, effective, contracts)
    return Plan(
        path,
        written,
        effective,
        profile,
        Path(effective["chain"]),
        Path(effective["port"]),
        contracts,
    )


def arm_loads(arm: Mapping[str, Any], arms: Mapping[str, Mapping[str, Any]]) -> dict[str, str]:
    """The load actions an arm issues. A control arm (``of: X``, ``aggressor: off``) runs X
    with no load action: its aggressors are not started (an idle level is not a control)."""
    if "of" in arm:
        return {} if arm.get("aggressor") == "off" else dict(arms[arm["of"]].get("load", {}))
    return dict(arm.get("load", {}))


def load_port(path: Path) -> dict[str, Any]:
    """A port declaration; a missing field is refused by name before schema validation."""
    try:
        raw = parse_yaml(
            path.read_text(encoding="utf-8"), path
        )  # raw first, to name a missing field
    except OSError as exc:
        raise PlanError(f"{path}: port declaration cannot be read: {exc}") from exc
    if not isinstance(raw, dict):
        raise PlanError(f"{path}: port declaration is not a mapping")
    for name in PORT_FIELDS:
        if name not in raw:
            raise PlanError(f"{path}: port declaration has no '{name}'; run refused")
    if not isinstance(raw["deployment"], dict) or "models" not in raw["deployment"]:
        raise PlanError(f"{path}: port declaration has no 'deployment.models'; run refused")
    return load(path, expect="port").data
