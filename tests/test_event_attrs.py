# SPDX-License-Identifier: Apache-2.0
# Copyright 2026 Lei Zhou
"""An event's ``attrs``, and what is not made of a bundle whose items are not correlated yet."""

from __future__ import annotations

import json
from pathlib import Path

import pytest
import yaml

from hopbound.cli import main
from hopbound.instrument.adapters import Event
from hopbound.instrument.files import dump_json, load
from instrument_support import STUB, STUB_FILES, BundleSpec, build_bundle


def test_events_with_and_without_attrs_round_trip_validate_and_hash(tmp_path: Path) -> None:
    plain = Event("b", 1, 5, "host-raw", "x:1")
    rich = Event("b", 1, 5, "host-raw", "x:1", {"timing": "sampled", "t_lo": 4, "names": ["a"]})
    path = tmp_path / "events.jsonl"
    header = {"schema": "hopbound/events/v0"}
    path.write_text("".join(dump_json(x) for x in (header, plain.as_json(), rich.as_json())))
    first, second = load(path, expect="events").lines
    assert "attrs" not in first
    assert second["attrs"] == {"timing": "sampled", "t_lo": 4, "names": ["a"]}
    assert Event(**second) == rich
    assert Event(**second).attrs == rich.attrs
    assert plain == rich  # attrs say more about a crossing; they do not make it another one
    assert len({plain, rich}) == 1


def test_an_uncorrelated_chain_has_no_ledger_and_no_hop_figures(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    chain = yaml.safe_load((STUB / "chain.yaml").read_text(encoding="utf-8"))
    chain["correlation"] = {"strategy": "stimulus-encoded", "decoder": "none-yet"}
    chain_file = tmp_path / "chain.yaml"
    chain_file.write_text(yaml.safe_dump(chain), encoding="utf-8")
    window = (0, 10**18)
    build_bundle(
        tmp_path / "b", BundleSpec(STUB_FILES.probes, chain_file, window, STUB_FILES.files)
    )
    assert main(["ledger", str(tmp_path / "b")]) == 1
    assert "not yet correlated (correlation.decoder: none-yet)" in capsys.readouterr().err
    assert not (tmp_path / "ledger.jsonl").exists()
    assert main(["stat", str(tmp_path / "b")]) == 0
    said = capsys.readouterr().out
    assert "no hop is timed" in said
    assert "median_low_ns" not in said
    assert json.loads((tmp_path / "b" / "bundle.json").read_text())["counts"]["p-stage"]["events"]
