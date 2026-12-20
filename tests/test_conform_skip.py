# SPDX-License-Identifier: Apache-2.0
# Copyright 2026 Lei Zhou
"""``conform`` with verbs a profile does not offer: such items are skipped with the reason, a
declared injection whose round trip fails still fails, and the overall result needs the lifecycle
and instrument items to have run."""

from __future__ import annotations

from pathlib import Path

import pytest

from hopbound import cli
from hopbound.fixture import conform
from hopbound.fixture.conform import (
    FIXTURE_ITEMS,
    INSTRUMENT_ITEMS,
    ItemResult,
    Session,
    passed,
    run_items,
    write_results,
)
from hopbound.fixture.runner import Fixture
from test_method import OK, SHEBANG, fake_profile

STUB = Path(__file__).parent.parent / "profiles" / "stub"
OPTIONAL = ("inject-revert-round-trip", "apply-revert-round-trip", "loads-run")


def _items(*names: str) -> tuple[tuple[str, conform.Check], ...]:
    return tuple(i for i in FIXTURE_ITEMS if i[0] in names)


def test_items_with_nothing_offered_are_skipped_with_the_reason(tmp_path: Path) -> None:
    fixture = Fixture.load(fake_profile(tmp_path))  # no injections, controls, loads or collect
    assert fixture is not None
    session = Session(fixture, tmp_path / "run" / "target")
    results = run_items(session, _items(*OPTIONAL, "collect-checksums-match-bundle"), "fixture")
    assert [(r.item, r.result, r.detail) for r in results] == [
        ("inject-revert-round-trip", "skip", {"reason": "not offered: no injections declared"}),
        ("apply-revert-round-trip", "skip", {"reason": "not offered: no controls declared"}),
        ("loads-run", "skip", {"reason": "not offered: no loads declared"}),
        ("collect-checksums-match-bundle", "skip", {"reason": "not offered: collect"}),
    ]
    assert session.calls == []  # a skipped item runs no action
    write_results(results, tmp_path / "conformance")
    text = (tmp_path / "conformance" / "fixture-loads-run.json").read_text(encoding="utf-8")
    assert '"result":"skip"' in text.replace(" ", "")


def test_a_declared_injection_whose_round_trip_fails_still_fails(tmp_path: Path) -> None:
    profile = fake_profile(tmp_path)
    for verb in ("inject", "revert"):
        path = profile / "scripts" / verb
        path.write_text(SHEBANG + "import json\n" + OK, encoding="utf-8")
        path.chmod(0o755)
    text = (profile / "fixture.yaml").read_text(encoding="utf-8")
    text = text.replace(
        "actions:\n",
        "actions:\n  inject: { script: scripts/inject }\n  revert: { script: scripts/revert }\n",
    )
    (profile / "fixture.yaml").write_text(
        text + "injections:\n  - { point: stage, kind: cpu-quota }\n", encoding="utf-8"
    )
    fixture = Fixture.load(profile)
    assert fixture is not None
    (result,) = run_items(Session(fixture, tmp_path / "t"), _items(OPTIONAL[0]), "fixture")
    assert result.result == "fail"  # the status state never changed: no round trip
    assert not result.skipped


def test_a_declaration_without_its_verb_fails_rather_than_skips(tmp_path: Path) -> None:
    profile = fake_profile(tmp_path)
    with (profile / "fixture.yaml").open("a", encoding="utf-8") as handle:
        handle.write("loads:\n  - { id: cpu, levels: [high] }\n")
    (profile / "scripts" / "load").unlink()
    fixture = Fixture.load(profile)
    assert fixture is not None
    (result,) = run_items(Session(fixture, tmp_path / "t"), _items("loads-run"), "fixture")
    assert result.result == "fail"


def test_the_stub_offers_everything_so_nothing_is_skipped() -> None:
    fixture = Fixture.load(STUB)
    assert fixture is not None
    session = Session(fixture, Path("unused"))
    for declared, verbs in (
        ("injections", ("inject", "revert")),
        ("controls", ("apply", "revert")),
        ("loads", ("load",)),
        ("", ("collect",)),
    ):
        conform._offered(session, declared, verbs)  # raises NotOffered if it would skip


def _result(item: str, outcome: str) -> ItemResult:
    return ItemResult("x", item, outcome != "fail", {}, skipped=outcome == "skip")


REQUIRED = sorted(conform.REQUIRED_ITEMS)


def test_overall_result_rule() -> None:
    assert {name for name, _ in INSTRUMENT_ITEMS} < set(conform.REQUIRED_ITEMS)
    ran = [_result(i, "pass") for i in REQUIRED]
    assert passed([*ran, _result("loads-run", "skip")])
    assert not passed([*ran, _result("loads-run", "fail")])
    assert not passed([*ran[1:], _result(REQUIRED[0], "skip")])  # a required item skipped
    assert not passed([])


def test_cli_prints_skip_with_the_reason_and_exits_0(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    results = [_result(i, "pass") for i in REQUIRED]
    results.append(ItemResult("fixture", "loads-run", True, {"reason": "not offered: x"}, True))
    monkeypatch.setattr(cli, "conform_profile", lambda _f, _o: results)
    assert cli.main(["conform", str(STUB), "--out", str(tmp_path / "o")]) == 0
    out = capsys.readouterr().out
    assert "loads-run                          SKIP  (not offered: x)" in out
    assert out.rstrip().endswith(f"PASS ({tmp_path / 'o'})")
