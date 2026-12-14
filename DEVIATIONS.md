<!--
SPDX-License-Identifier: CC-BY-4.0
Copyright © 2026 Lei Zhou
https://creativecommons.org/licenses/by/4.0/
-->

# Deviations (suppression ledger)

Every suppression in the code (a lint or type ignore, a skipped or expected-failure test, a checker
exclusion) cites one ID below on the same line. `tests/checks/suppressions.py` fails on a suppression
without an ID, on an ID not listed here, and on an ID here that no code cites.

| ID | Rule | Location | Reason | Alternative considered | Mitigation | Approved |
|---|---|---|---|---|---|---|
| DEV-001 | ruff S603 (subprocess call: check for execution of untrusted input) | every `subprocess.run` site citing DEV-001 | S603 fires on every subprocess call, including fixed argv lists with no shell; the core runs child processes by design (fixture runner, checks) | disable S603 for the whole tree (hides new sites) | argv lists only, never `shell=True` (S602, not suppressed); every call has a timeout; each site cites this ID | 2026-12-13, Lei Zhou |
| DEV-002 | ruff S607 (process started with a partial executable path) | every `subprocess.run` site citing DEV-002 | system tools (`git`, `systemctl`, `systemd-run`) are resolved from `PATH`, which differs between the host, CI and a fresh clone | hard-coded absolute paths (break across hosts) | fixture scripts run with a minimal environment whose `PATH` is set by the core; each site cites this ID | 2026-12-13, Lei Zhou |
| DEV-003 | ruff S101 (assert), PLR2004 (magic value) in `tests/**` | `pyproject.toml` `per-file-ignores` | `assert` is pytest's mechanism; test data compares literal expected values written by hand (the expected values are written by hand) | inline suppression per assert (hundreds of sites) | applies only under `tests/`; `src/`, `targets/`, `profiles/` keep both rules | 2026-12-13, Lei Zhou |
| DEV-004 | pip-audit B check | `Makefile` `audit` target (`AUDIT_IGNORE` lines) | the 44 filelock 4.1.0 advisory IDs listed one per line in the Makefile `AUDIT_IGNORE` lines (each line cites DEV-004); filelock is a checker-only dependency (pip-audit → CacheControl[filecache]), never shipped; no fixed release supports Python 3.10 | a Python ≥ 3.11 check environment (host install, spec change); another auditor (unreviewed) | exactly those IDs ignored, one `--ignore-vuln` per ID, no wildcard; pip-audit runs with `--cache-dir` set to a fresh `mktemp -d` directory (mode 0700), removed after the run. Re-check when the check environment moves to Python ≥ 3.11, when filelock publishes a fix for Python 3.10, or when a new filelock advisory appears (not ignored, so the gate fails) | 2026-12-13, Lei Zhou |
| DEV-005 | mypy `--strict` on untyped third-party packages | `pyproject.toml` `[tool.mypy]` `untyped_calls_exclude` and the `yaml`/`jsonschema` override | PyYAML and jsonschema ship no type information; their stub packages are not pinned dependencies. mypy reads their source (`follow_untyped_imports`) and allows calls into PyYAML, whose functions are unannotated | pin the typeshed stub packages (new dependencies, not adopted); ignore the missing imports (no checking of those calls at all) | every call into both libraries is confined to `src/hopbound/instrument/files.py`; YAML is read with the safe loader only and every result is validated against its JSON Schema before use | pending — author |
