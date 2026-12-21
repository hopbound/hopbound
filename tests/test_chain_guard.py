# SPDX-License-Identifier: Apache-2.0
# Copyright 2026 Lei Zhou
"""A chain that cannot be timed is refused wherever it enters; branching out is allowed."""

from __future__ import annotations

import json
import shutil
from pathlib import Path
from typing import Any

import pytest
import yaml
from hypothesis import given
from hypothesis import strategies as st

from hopbound.cli import main
from hopbound.fixture.conform import conform_profile
from hopbound.fixture.runner import Fixture
from hopbound.instrument.files import HopboundFileError, check_chain, load
from instrument_support import KNOWN
from test_method import fake_profile, manifest

ROOT = Path(__file__).resolve().parent.parent
JOIN = [("a", "c"), ("b", "c"), ("c", "d")]
REFUSED = [
    (JOIN, "boundary c has 2 incoming hops (from a, b); joins are not supported in chain v0"),
    ([("a", "b"), ("a", "c"), ("b", "d"), ("c", "d")], "boundary d has 2 incoming hops"),
    ([("a", "b"), ("b", "a")], "the hops form a cycle: a -> b -> a"),
    ([("a", "b"), ("b", "c"), ("c", "d"), ("d", "b")], "the hops form a cycle: b -> c -> d -> b"),
    ([("a", "b"), ("c", "c")], "the hops form a cycle: c -> c"),
    ([("a", "b"), ("b", "c"), ("a", "b")], "hop a -> b is declared twice"),
    ([("a", "b"), ("b", "x")], "hop b -> x: 'x' is not a boundary"),
    ([("x", "b")], "hop x -> b: 'x' is not a boundary"),
    ([], "hops: [] should be non-empty"),
]


def test_two_hops_with_one_id_are_refused(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    """Named twice, or named as another hop is called that has no id."""
    path = tmp_path / "chain.yaml"
    for ids in (("h", "h"), (None, "a-b")):
        chain = chain_of([("a", "b"), ("b", "c")])
        for hop, name in zip(chain["hops"], ids, strict=True):
            hop.update({"id": name} if name else {})
        path.write_text(yaml.safe_dump(chain), encoding="utf-8")
        assert main(["validate", str(path)]) == 1
        said = f"hops a -> b and b -> c have the same id '{ids[1]}'"
        assert said in capsys.readouterr().err


FORKED = [("a", "b"), ("b", "c"), ("b", "d")]


def chain_of(hops: list[tuple[str, str]], probe: str = "p") -> dict[str, Any]:
    return {
        "schema": "hopbound/chain/v0",
        "path": {"id": "made"},
        "boundaries": [{"id": b, "probe": probe, "observed": True} for b in "abcd"],
        "hops": [{"from": a, "to": b, "visibility": "boundary"} for a, b in hops],
        "correlation": {"strategy": "in-band", "field": "id"},
    }


def validated(tmp_path: Path, hops: list[tuple[str, str]]) -> int:
    path = tmp_path / "chain.yaml"
    path.write_text(yaml.safe_dump(chain_of(hops)), encoding="utf-8")
    return main(["validate", str(path)])


@pytest.mark.parametrize(("hops", "reason"), REFUSED, ids=lambda v: v if isinstance(v, str) else "")
def test_each_rule_refuses_and_names_the_place(
    tmp_path: Path, capsys: pytest.CaptureFixture[str], hops: list[tuple[str, str]], reason: str
) -> None:
    assert validated(tmp_path, hops) == 1
    assert reason in capsys.readouterr().err


def test_a_forked_chain_and_the_shipped_chains_pass(tmp_path: Path) -> None:
    assert validated(tmp_path, FORKED) == 0
    for name in ("stub", "arm-stop-pipeline"):
        assert main(["validate", str(ROOT / "profiles" / name / "chain.yaml")]) == 0


@given(st.lists(st.tuples(st.sampled_from("abcd"), st.sampled_from("abcd")), min_size=1))
def test_a_chain_passes_exactly_when_it_is_a_forest(hops: list[tuple[str, str]]) -> None:
    """Judged another way: each boundary has at most one source, and going back always ends."""
    source = {b: a for a, b in hops}
    forest = len(source) == len(hops)
    for start in source:
        at, steps = start, 0
        while at in source and steps <= len(source):
            at, steps = source[at], steps + 1
        forest = forest and steps <= len(source)
    try:
        check_chain(chain_of(hops), "made")
    except HopboundFileError:
        assert not forest
    else:
        assert forest


# a join is refused from each entry point


def joined_profile(root: Path) -> Path:
    """The fake profile with a join: a third boundary before the last one."""
    profile = fake_profile(root)
    chain = load(profile / "chain.yaml", expect="chain").data
    chain["boundaries"].append({"id": "b-side", "probe": "p-in", "observed": True})
    chain["hops"].append({"from": "b-side", "to": "b-out", "visibility": "boundary"})
    (profile / "chain.yaml").write_text(yaml.safe_dump(chain), encoding="utf-8")
    return profile


JOINED = "boundary b-out has 2 incoming hops (from b-in, b-side); joins are not supported"


@pytest.mark.parametrize("verb", ["run", "loop", "selftest", "capture"])
def test_a_join_is_refused_before_any_action(
    tmp_path: Path, capsys: pytest.CaptureFixture[str], verb: str
) -> None:
    profile, out = joined_profile(tmp_path), tmp_path / "out"
    arm = {"condition": "idle", "cause": "none"}
    path = manifest(
        tmp_path,
        profile,
        arms=[{"id": "control", **arm}, {"id": "candidate", **arm}],
        repetitions=3,
        selftest={"expected_hop": "b-in-b-out", "count": 1},
    )
    args = [str(profile), "--for", "0.01"] if verb == "capture" else [str(path)]
    assert main([verb, *args, "--out", str(out)]) == 1
    assert JOINED in capsys.readouterr().err
    assert not out.exists() or list(out.iterdir()) == []


def test_conform_fails_on_a_join(tmp_path: Path) -> None:
    fixture = Fixture.load(joined_profile(tmp_path))
    assert fixture is not None
    results = {r.item: r for r in conform_profile(fixture, tmp_path / "run")}
    assert JOINED in results["checksums-verify"].detail["error"]


@pytest.mark.parametrize("verb", ["ledger", "stat", "validate"])
def test_an_existing_bundle_with_a_join_is_refused(
    tmp_path: Path, capsys: pytest.CaptureFixture[str], verb: str
) -> None:
    """A bundle made before the rule: its ledger would charge the shared hop twice."""
    bundle = tmp_path / "bundle"
    shutil.copytree(KNOWN / "stub-bundle", bundle)
    path = bundle / "bundle.json"
    path.chmod(0o644)
    data = json.loads(path.read_text(encoding="utf-8"))
    chain, last = data["chain"], data["chain"]["hops"][-1]
    chain["boundaries"].append({**chain["boundaries"][0], "id": "b-side"})
    chain["hops"].append({"from": "b-side", "to": last["to"], "visibility": "boundary"})
    path.write_text(json.dumps(data), encoding="utf-8")
    assert main([verb, str(path if verb == "validate" else bundle)]) == 1
    said = capsys.readouterr().err
    assert f"boundary {last['to']} has 2 incoming hops" in said
    assert "joins are not supported in chain v0" in said
    assert not (tmp_path / "ledger.jsonl").exists()
