<!--
SPDX-License-Identifier: CC-BY-4.0
Copyright © 2026 Lei Zhou
https://creativecommons.org/licenses/by/4.0/
-->

# Coding standard

Every rule here is a check that `make check` runs; none is advice. The pre-commit hook
(`.githooks/pre-commit`, enabled with `git config core.hooksPath .githooks`) and the CI workflow
(`.github/workflows/check.yml`) run the same target, so no check is configured twice.

Live tests drive the reference stub through systemd user scopes. The pre-commit hook runs them
(`make live`) after `make check`; when no user systemd session answers it prints
`live: NOT RUN (no user systemd session)` and refuses the commit. CI runners have no user systemd
session: the workflow prints `live: NOT RUN (no user systemd on CI runners)`.

Run and build output stays out of the tree's history. Runs go under `--runs-dir`, else
`$HOPBOUND_RUNS_DIR`, else `hopbound-runs/`; coverage data and reports go under `build/`. Before
anything else, the pre-commit hook refuses a commit that stages a path under `build/`,
`hopbound-runs/` or `$HOPBOUND_RUNS_DIR`.

## Components

| Component | Driver | Language | Check target |
|---|---|---|---|
| core: instrument, fixture, method, CLI (`src/hopbound/`) | security | Python 3.10 | `make check` |
| reference stub target (`targets/stub/`) and its integration profile (`profiles/stub/`) | security | Python 3.10 | `make check` |

The core runs and sequences other processes (integration-profile scripts, capture), so the
orchestration rules below apply to it.

## Tiers

**B** blocks every commit. **S** blocks security components (all components here). **W** warns.

## Checks

Each check entered the profile only after a planted defect made it fail once, on a throwaway branch.

| Check | Tool | Tier | Planted defect that made it fail |
|---|---|---|---|
| Format | `ruff format --check` | B | a misformatted function signature |
| Static analysis, unchecked results, forbidden calls | `ruff check`, rule sets `E,F,W,B,S,UP,SIM,PL` | B | `subprocess.run(..., shell=True)` |
| Types and invented symbols | `mypy --strict`, with the typeshed stubs of the two runtime libraries | B | a call with a wrong argument type; an import of a non-existent module attribute |
| Tests, twice, the second in random order, per-test timeout | `pytest` with `pytest-randomly` and `pytest-timeout` (120 s) | B | tests that pass only in file order; a test that sleeps past the timeout |
| Fuzzing of external-input parsers | `hypothesis` (adapters, schema loaders) | S | proved with the first parser |
| Module-level mutable state | `tests/checks/static_state.py` with `allowlist.txt` | B | a new module-level list; a stale allowlist line |
| Layer direction | `tests/test_layers.py` (AST import check) | B | `instrument` importing `method` |
| Suppression ledger, placeholders | `tests/checks/suppressions.py` | B | a lint suppression without an ID; a ledger ID cited nowhere; a to-do marker; a bare `pass` |
| Dependency pins | `tests/checks/deps.py`; `pip-audit` on every requirement file | B | a requirement without a hash; an advisory no longer ignored |
| Secrets | `detect-secrets` via `tests/checks/secrets.py` | B | a dummy key in the format of a real one |
| Checker not run | `make tools` | B | a checker's executable renamed |
| Coverage of changed lines | `coverage` and `diff-cover` | W | — |

Custom scripts exist only for defects no standard tool catches (module state, layer direction,
the suppression ledger).

## Rules the checks hold the code to

1. **No module-level mutable state** unless `allowlist.txt` has a line `<symbol> <file> <reason>`
   for it. A stale line fails the check.
2. **Layers depend one way.** `method` may import `fixture` and `instrument`; `fixture` may
   import `instrument`; `instrument` imports neither. Core code never imports `targets/`.
3. **Every suppression** (lint or type ignore, test skip or expected failure, checker exclusion
   or ignored advisory) cites a `DEV-<n>` ID from `DEVIATIONS.md` on the same line. Every ID in
   the ledger is cited somewhere.
4. **No placeholders:** no to-do or fix-me markers, no not-implemented exceptions, no bare `pass`.
5. **Dependencies** are pinned exactly, with sha256 hashes, in `requirements.txt` (runtime),
   `requirements-dev.txt` (checkers) and `requirements-build.txt` (pip and the build backend),
   and installed with `--require-hashes`. A new package needs its licence read and recorded.
6. **A checker that did not run is never a pass:** `make tools` fails, naming the missing tool.

## Orchestration rules

1. Every subprocess call has a timeout; argument lists only, never a shell.
2. Every file contract the core reads has tests for a wrong schema version, an unknown field and
   a missing field.
3. A run killed part-way leaves state that the next run (or `reset`) clears with no manual step.
4. Tests run under a per-test timeout.

## Environment

`make venv` builds `.venv/` from the pinned files only:

```
python3 -m venv .venv
.venv/bin/pip install --require-hashes --no-deps -r requirements-build.txt
.venv/bin/pip install --require-hashes -r requirements.txt -r requirements-dev.txt
.venv/bin/pip install --no-build-isolation --no-deps -e .
```
