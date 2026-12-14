# SPDX-License-Identifier: Apache-2.0
# Copyright 2026 Lei Zhou
"""Fixture runner: no shell, minimal environment, timeouts, JSON results, nothing faked."""

from __future__ import annotations

import json
import os
from pathlib import Path

import pytest

from hopbound.fixture.runner import ActionUnavailable, Fixture, FixtureError
from hopbound.instrument.files import HopboundFileError

SHEBANG = "#!/usr/bin/env python3\n"


def make_profile(
    root: Path, scripts: dict[str, str], timeouts: dict[str, int] | None = None
) -> Path:
    profile = root / "profile"
    (profile / "scripts").mkdir(parents=True)
    actions = []
    for verb, body in scripts.items():
        path = profile / "scripts" / verb
        path.write_text(SHEBANG + body, encoding="utf-8")
        path.chmod(0o755)
        timeout = (timeouts or {}).get(verb)
        actions.append(
            f"  {verb}: {{ script: scripts/{verb}"
            + (f", timeout_s: {timeout}" if timeout else "")
            + " }"
        )
    (profile / "fixture.yaml").write_text(
        "schema: hopbound/fixture/v0\nactions:\n" + "\n".join(actions) + "\n", encoding="utf-8"
    )
    return profile


OK = 'import json; print(json.dumps({"status": "ok"}))\n'


def test_no_fixture_file_means_no_fixture(tmp_path: Path) -> None:
    assert Fixture.load(tmp_path) is None


def test_ok_action(tmp_path: Path) -> None:
    fixture = Fixture.load(make_profile(tmp_path, {"status": OK}))
    assert fixture is not None
    result = fixture.run("status", (), tmp_path / "run")
    assert result.ok
    assert result.data == {"status": "ok"}


def test_missing_action_is_unavailable_never_faked(tmp_path: Path) -> None:
    fixture = Fixture.load(make_profile(tmp_path, {"status": OK}))
    assert fixture is not None
    with pytest.raises(ActionUnavailable, match="'inject' is not offered"):
        fixture.run("inject", ("stage", "cpu-quota"), tmp_path / "run")


def test_error_status_is_not_ok(tmp_path: Path) -> None:
    body = 'import json, sys; print(json.dumps({"status": "error", "error": "x"})); sys.exit(1)\n'
    fixture = Fixture.load(make_profile(tmp_path, {"start": body}))
    assert fixture is not None
    result = fixture.run("start", (), tmp_path / "run")
    assert not result.ok
    assert result.returncode == 1


def test_output_that_is_not_one_json_object_with_status_is_refused(tmp_path: Path) -> None:
    fixture = Fixture.load(
        make_profile(tmp_path, {"status": "print('hello')\n", "stop": "print('{}')\n"})
    )
    assert fixture is not None
    with pytest.raises(FixtureError, match="not one JSON object"):
        fixture.run("status", (), tmp_path / "run")
    with pytest.raises(FixtureError, match="not one JSON object"):
        fixture.run("stop", (), tmp_path / "run")


def test_timeout_is_enforced(tmp_path: Path) -> None:
    body = "import time; time.sleep(30)\n"
    fixture = Fixture.load(make_profile(tmp_path, {"start": body}, {"start": 1}))
    assert fixture is not None
    with pytest.raises(FixtureError, match="timed out after 1 s"):
        fixture.run("start", (), tmp_path / "run")


def test_minimal_environment_cwd_and_args(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    body = (
        "import json, os, sys\n"
        'print(json.dumps({"status": "ok", "env": sorted(os.environ), "cwd": os.getcwd(),'
        ' "args": sys.argv[1:], "run": os.environ["HOPBOUND_RUN_DIR"]}))\n'
    )
    monkeypatch.setenv("SECRET_TOKEN", "must-not-pass")
    profile = make_profile(tmp_path, {"describe": body})
    fixture = Fixture.load(profile)
    assert fixture is not None
    data = fixture.run("describe", ("a b", "$HOME"), tmp_path / "run").data
    assert "SECRET_TOKEN" not in data["env"]
    assert set(data["env"]) <= {
        "PATH",
        "LANG",
        "HOME",
        "XDG_RUNTIME_DIR",
        "DBUS_SESSION_BUS_ADDRESS",
        "HOPBOUND_RUN_DIR",
        "PYTHONDONTWRITEBYTECODE",
        "LC_CTYPE",
    }
    assert "PYTHONDONTWRITEBYTECODE" in data["env"]  # scripts never write into their profile
    assert data["cwd"] == str(profile.resolve())
    assert data["args"] == ["a b", "$HOME"]  # no shell: nothing split or expanded
    assert data["run"] == str((tmp_path / "run").resolve())


def test_script_outside_the_profile_is_refused(tmp_path: Path) -> None:
    profile = make_profile(tmp_path, {"status": OK})
    text = (profile / "fixture.yaml").read_text(encoding="utf-8")
    (profile / "fixture.yaml").write_text(
        text.replace("scripts/status", "scripts/../../x"), encoding="utf-8"
    )
    with pytest.raises(HopboundFileError, match="does not match"):
        Fixture.load(profile)
    (profile / "scripts" / "link").symlink_to(tmp_path / "elsewhere")
    (tmp_path / "elsewhere").write_text(SHEBANG + OK, encoding="utf-8")
    (profile / "fixture.yaml").write_text(
        text.replace("scripts/status", "scripts/link"), encoding="utf-8"
    )
    fixture = Fixture.load(profile)
    assert fixture is not None
    with pytest.raises(FixtureError, match="outside the profile"):
        fixture.run("status", (), tmp_path / "run")


def test_non_executable_script_is_refused(tmp_path: Path) -> None:
    profile = make_profile(tmp_path, {"status": OK})
    os.chmod(profile / "scripts" / "status", 0o644)
    fixture = Fixture.load(profile)
    assert fixture is not None
    with pytest.raises(FixtureError, match="not executable"):
        fixture.run("status", (), tmp_path / "run")


def test_fixture_file_contract_is_checked(tmp_path: Path) -> None:
    profile = make_profile(tmp_path, {"status": OK})
    path = profile / "fixture.yaml"
    path.write_text(path.read_text().replace("fixture/v0", "fixture/v7"), encoding="utf-8")
    with pytest.raises(HopboundFileError, match="hopbound/fixture/v7"):
        Fixture.load(profile)
    path.write_text(
        "schema: hopbound/fixture/v0\nactions: { teleport: { script: scripts/status } }\n",
        encoding="utf-8",
    )
    with pytest.raises(HopboundFileError, match="teleport"):
        Fixture.load(profile)
    path.write_text("schema: hopbound/fixture/v0\n", encoding="utf-8")
    with pytest.raises(HopboundFileError, match="'actions' is a required property"):
        Fixture.load(profile)


def test_result_json_is_parsed_exactly(tmp_path: Path) -> None:
    payload = {"status": "ok", "files": [{"path": "a", "sha256": "0" * 64}]}
    body = f"import json; print(json.dumps({payload!r}))\n"
    fixture = Fixture.load(make_profile(tmp_path, {"collect": body}))
    assert fixture is not None
    assert fixture.run("collect", (), tmp_path / "run").data == json.loads(json.dumps(payload))
