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
| DEV-005 | adoption gate: a tool on the evidence path needs security support | `src/hopbound/instrument/ctf2jsonl.py` (`import bt2`, and its mypy `import-not-found` ignore on the same line) | the CTF converter reads ros2_tracing traces with the babeltrace2 Python bindings as packaged by Ubuntu 24.04 (`python3-bt2` 2.0.5, in the `universe` component, so without Canonical security support); upstream's maintained line is 2.1.x | build babeltrace2 2.1.x from source in the target's image (more build time, own patching duty); a Hopbound CTF reader (more code on the evidence path) | its only input is traces our own target writes in our own container (no untrusted input); it runs only inside that container, never on the host; the bindings are not a Hopbound dependency. Exit when a supported 2.1.x package is available to the image, or when the next campaign is planned, whichever is first | 2026-12-20, Lei Zhou |
