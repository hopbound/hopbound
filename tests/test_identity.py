# SPDX-License-Identifier: Apache-2.0
# Copyright 2026 Lei Zhou
"""What a record says it was made from: a committed profile, an uncommitted one, one outside any
work tree; the Hopbound that measured; and records made by the older rule."""

from __future__ import annotations

import hashlib
import json
import os
import subprocess
from collections.abc import Callable
from importlib import metadata
from pathlib import Path
from typing import Any

import pytest

from hopbound.cli import main
from hopbound.instrument.files import load
from hopbound.method.identity import instrument_identity
from hopbound.method.plan import PlanError, load_plan, profile_sha256
from hopbound.method.run import run
from test_method import fake_options, fake_profile, manifest


def git(repo: Path, *args: str) -> str:
    """git in a throwaway repository, whatever repository a hook around this test works on."""
    env = {k: v for k, v in os.environ.items() if not k.startswith("GIT_")}
    who = ["-c", "user.name=t", "-c", "user.email=t@example.invalid"]
    return subprocess.run(  # noqa: S603 -- DEV-001
        ["git", *who, *args],  # noqa: S607 -- DEV-002
        cwd=repo,
        env=env,
        capture_output=True,
        text=True,
        check=True,
        timeout=60,
    ).stdout.strip()


def state_of(directory: Path) -> str:
    """``clean`` or ``uncommitted``, as git itself sees a directory of a checkout."""
    said = git(directory, "status", "--porcelain", "--untracked-files=all", "--ignored", "--", ".")
    return "uncommitted" if [x for x in said.splitlines() if "__pycache__" not in x] else "clean"


def committed(root: Path) -> Path:
    """The fake profile, committed in a repository of its own that ignores ``*.log``."""
    profile = fake_profile(root)
    git(root, "init", "-q")
    (root / ".gitignore").write_text("*.log\n__pycache__/\n", encoding="utf-8")
    git(root, "add", ".gitignore", "profile")
    git(root, "commit", "-q", "-m", "profile")
    return profile


def recorded(root: Path, profile: Path, **options: Any) -> dict[str, Any]:
    """The identity of one run's record, read back from the file."""
    chosen = fake_options()
    for name, value in options.items():
        setattr(chosen, name, value)
    out = root / "out"
    path = manifest(root, profile, arms=[{"id": "R0"}], loads=[], repetitions=1)
    run(load_plan(path), out, chosen)
    identity: dict[str, Any] = load(out / "record.json", expect="record").data["identity"]
    return identity


def by_definition(profile: Path) -> str:
    """The hash of every file on disk but those under ``__pycache__``, written out by hand."""
    files = [p for p in profile.rglob("*") if p.is_file() and p.parent.name != "__pycache__"]
    named = {p.relative_to(profile).as_posix(): p.read_bytes() for p in files}
    lines = "".join(f"{n}\0{hashlib.sha256(named[n]).hexdigest()}\n" for n in sorted(named))
    return hashlib.sha256(lines.encode()).hexdigest()


def test_a_committed_profile_is_clean(tmp_path: Path) -> None:
    profile = committed(tmp_path)
    index = (tmp_path / ".git" / "index").read_bytes()
    os.utime(profile / "chain.yaml", (1, 1))  # git would like to refresh its index
    identity = recorded(tmp_path, profile)
    assert identity["profile_state"] == "clean"
    assert identity["profile_sha256"] == by_definition(profile)
    assert "profile_uncommitted" not in identity
    assert (tmp_path / ".git" / "index").read_bytes() == index


def modify(profile: Path) -> str:
    (profile / "chain.yaml").write_text(
        (profile / "chain.yaml").read_text(encoding="utf-8") + "# x\n", encoding="utf-8"
    )
    return "chain.yaml"


def modify_unseen(profile: Path) -> str:
    """The index is told not to look."""
    git(profile, "update-index", "--assume-unchanged", "chain.yaml")
    return modify(profile)


def stage_only(profile: Path) -> str:
    """Staged, then put back on disk: only the index differs."""
    before = (profile / "chain.yaml").read_bytes()
    git(profile, "add", modify(profile))
    (profile / "chain.yaml").write_bytes(before)
    return "chain.yaml"


def delete(profile: Path) -> str:
    (profile / "scripts" / "load").rename(profile.parent / "load")
    return "scripts/load"


def lose_the_executable_bit(profile: Path) -> str:
    (profile / "scripts" / "load").chmod(0o644)
    return "scripts/load"


def add_untracked(profile: Path) -> str:
    (profile / "scripts" / "new file").write_text("x", encoding="utf-8")
    return "scripts/new file"


def add_ignored(profile: Path) -> str:
    (profile / "scripts" / "quota.log").write_text("x", encoding="utf-8")
    return "scripts/quota.log"


CHANGES = [
    modify,
    modify_unseen,
    stage_only,
    delete,
    lose_the_executable_bit,
    add_untracked,
    add_ignored,
]


@pytest.mark.parametrize("change", CHANGES, ids=lambda c: c.__name__)
@pytest.mark.parametrize("verb", ["run", "loop", "selftest"])
def test_a_profile_not_as_committed_is_refused_by_name(
    tmp_path: Path, capsys: pytest.CaptureFixture[str], verb: str, change: Callable[[Path], str]
) -> None:
    profile = committed(tmp_path)
    name = change(profile)
    changes: dict[str, Any] = {}
    if verb != "run":
        arm = {"condition": "idle", "cause": "none"}
        changes = {
            "arms": [{"id": "control", **arm}, {"id": "candidate", **arm}],
            "repetitions": 3,
            "selftest": {"expected_hop": "b-in-b-out", "count": 1},
        }
    path = manifest(tmp_path, profile, **changes)
    assert main([verb, str(path), "--out", str(tmp_path / "out")]) == 1
    assert f"not as committed: {name}; commit or remove" in capsys.readouterr().err
    assert list((tmp_path / "out").iterdir()) == []  # nothing ran


@pytest.mark.parametrize("change", CHANGES, ids=lambda c: c.__name__)
def test_an_uncommitted_profile_runs_when_asked_and_says_so(
    tmp_path: Path, change: Callable[[Path], str]
) -> None:
    profile = committed(tmp_path)
    name = change(profile)
    identity = recorded(tmp_path, profile, uncommitted=True)
    assert identity["profile_state"] == "uncommitted"
    assert identity["profile_uncommitted"] == [name]
    assert identity["profile_sha256"] == by_definition(profile)


def test_uncommitted_on_a_committed_profile_is_still_clean(tmp_path: Path) -> None:
    profile = committed(tmp_path)
    assert recorded(tmp_path, profile, uncommitted=True)["profile_state"] == "clean"


def test_the_command_line_passes_uncommitted(tmp_path: Path) -> None:
    profile = committed(tmp_path)
    add_untracked(profile)
    path = manifest(tmp_path, profile, repetitions=1, capture_s=0.001)
    out = tmp_path / "out"
    main(["run", str(path), "--uncommitted", "--out", str(out)])
    assert (out / "describe").is_dir()  # past the refusal


def test_a_repository_without_a_commit_has_only_uncommitted_files(tmp_path: Path) -> None:
    profile = fake_profile(tmp_path)
    git(tmp_path, "init", "-q")
    with pytest.raises(PlanError, match=r"not as committed: chain\.yaml, contracts\.yaml"):
        recorded(tmp_path, profile)


def test_a_profile_that_is_the_repository_itself(tmp_path: Path) -> None:
    profile = fake_profile(tmp_path)
    git(profile, "init", "-q")
    git(profile, "add", ".")
    git(profile, "commit", "-q", "-m", "profile")
    assert recorded(tmp_path, profile)["profile_state"] == "clean"


def test_a_repository_git_cannot_read_is_refused(tmp_path: Path) -> None:
    profile = fake_profile(tmp_path)
    (tmp_path / ".git").write_text("gitdir: /none\n", encoding="utf-8")
    with pytest.raises(PlanError, match="its git repository cannot be read"):
        recorded(tmp_path, profile)


def test_a_callers_git_variables_do_not_redirect_the_check(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A hook sets GIT_DIR and GIT_INDEX_FILE for its own repository."""
    profile = committed(tmp_path)
    monkeypatch.setenv("GIT_DIR", "/none")
    monkeypatch.setenv("GIT_INDEX_FILE", "/none/index")
    assert recorded(tmp_path, profile)["profile_state"] == "clean"


def test_a_profile_outside_any_work_tree_says_so(tmp_path: Path) -> None:
    profile = fake_profile(tmp_path)
    add_ignored(profile)
    identity = recorded(tmp_path, profile)
    assert identity["profile_state"] == "not under version control"
    assert identity["profile_sha256"] == by_definition(profile)


@pytest.mark.parametrize("prepare", [committed, fake_profile])
def test_python_caches_change_nothing(tmp_path: Path, prepare: Callable[[Path], Path]) -> None:
    profile = prepare(tmp_path)
    cache = profile / "scripts" / "__pycache__"
    cache.mkdir()
    before = by_definition(profile)
    (cache / "start.cpython-310.pyc").write_bytes(b"x")
    identity = recorded(tmp_path, profile)
    assert identity["profile_sha256"] == before
    assert identity["profile_state"] in ("clean", "not under version control")


# the Hopbound that measured


def test_the_record_names_this_hopbound(tmp_path: Path) -> None:
    instrument = recorded(tmp_path, fake_profile(tmp_path))["instrument"]
    root = Path(__file__).resolve().parent.parent
    assert instrument["version"] == metadata.version("hopbound")
    assert instrument["commit"] == git(root, "rev-parse", "HEAD")
    changed = git(root, "status", "--porcelain", "--untracked-files=all", "--", "src/hopbound")
    assert instrument["state"] == ("uncommitted" if changed else "clean")


def test_an_instruments_state_is_recorded_never_refused(tmp_path: Path) -> None:
    version = {"version": metadata.version("hopbound")}
    package = fake_profile(tmp_path)  # any directory of files
    unversioned = {**version, "state": "not under version control"}
    assert instrument_identity(package) == unversioned
    git(tmp_path, "init", "-q")
    assert instrument_identity(package) == unversioned
    (tmp_path / "other").write_text("x", encoding="utf-8")
    git(tmp_path, "add", "other")
    git(tmp_path, "commit", "-q", "-m", "somebody else's")
    assert instrument_identity(package) == unversioned  # installed inside another work tree
    git(tmp_path, "add", "profile")
    git(tmp_path, "commit", "-q", "-m", "package")
    commit = git(tmp_path, "rev-parse", "HEAD")
    assert instrument_identity(package) == {**version, "commit": commit, "state": "clean"}
    modify(package)
    assert instrument_identity(package) == {**version, "commit": commit, "state": "uncommitted"}


# comply: each record by the rule it was made by


def checked_again(record: Path, capsys: pytest.CaptureFixture[str]) -> bool:
    """Whether ``comply`` finds the profile as it was."""
    capsys.readouterr()
    assert main(["comply", str(record)]) == 0
    return "not part of the profile" not in capsys.readouterr().out


def test_comply_recomputes_the_new_hash(tmp_path: Path, capsys: pytest.CaptureFixture[str]) -> None:
    profile = committed(tmp_path)
    recorded(tmp_path, profile)
    (profile / "scripts" / "__pycache__").mkdir()
    (profile / "scripts" / "__pycache__" / "x.pyc").write_bytes(b"x")
    assert checked_again(tmp_path / "out", capsys)
    modify(profile)
    assert not checked_again(tmp_path / "out", capsys)


def test_comply_keeps_the_meaning_of_an_older_record(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    """An older record has three hashes; its profile hash counted every file, caches too."""
    profile = committed(tmp_path)
    cache = profile / "scripts" / "__pycache__"
    cache.mkdir()
    (cache / "x.pyc").write_bytes(b"x")
    recorded(tmp_path, profile)
    path = tmp_path / "out" / "record.json"
    record = json.loads(path.read_text(encoding="utf-8"))
    kept = {k: record["identity"][k] for k in ("manifest_sha256", "chain_sha256")}
    record["identity"] = {**kept, "profile_sha256": profile_sha256(profile)}
    path.write_text(json.dumps(record), encoding="utf-8")
    assert checked_again(path, capsys)
    (cache / "x.pyc").write_bytes(b"y")
    assert not checked_again(path, capsys)
