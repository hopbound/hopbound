# SPDX-License-Identifier: Apache-2.0
# Copyright 2026 Lei Zhou
#
# `make check` runs every B and S check of docs/CODING_STANDARD.md; W checks warn.
# A missing checker fails the target and names the tool (NOT RUN is never a pass).

VENV       ?= .venv
BIN        := $(VENV)/bin
PY         := $(BIN)/python
DIFF_BASE  ?= HEAD
PY_FILES    = $(shell git ls-files -co --exclude-standard -- '*.py' 'profiles/stub/scripts/*' 'profiles/vcockpit/scripts/*' '.githooks/pre-commit')
CODE_FILES  = $(PY_FILES) Makefile pyproject.toml
STATE_FILES = $(filter src/% targets/% profiles/%,$(PY_FILES))
TOOLS       = ruff mypy pytest coverage diff-cover pip-audit detect-secrets
PLUGINS     = pytest_randomly pytest_timeout hypothesis yaml jsonschema hopbound

# pip-audit: filelock 4.1.0 advisories, checker-only dependency (DEVIATIONS.md DEV-004).
# One line per ID, no wildcard; a new advisory is not listed, so the gate fails on it.
AUDIT_IGNORE += --ignore-vuln CVE-2026-112906  # DEV-004
AUDIT_IGNORE += --ignore-vuln CVE-2026-112907  # DEV-004
AUDIT_IGNORE += --ignore-vuln CVE-2026-112908  # DEV-004
AUDIT_IGNORE += --ignore-vuln CVE-2026-112909  # DEV-004
AUDIT_IGNORE += --ignore-vuln CVE-2026-112910  # DEV-004
AUDIT_IGNORE += --ignore-vuln CVE-2026-112911  # DEV-004
AUDIT_IGNORE += --ignore-vuln CVE-2026-112912  # DEV-004
AUDIT_IGNORE += --ignore-vuln CVE-2026-112913  # DEV-004
AUDIT_IGNORE += --ignore-vuln CVE-2026-112914  # DEV-004
AUDIT_IGNORE += --ignore-vuln CVE-2026-112915  # DEV-004
AUDIT_IGNORE += --ignore-vuln CVE-2026-112934  # DEV-004
AUDIT_IGNORE += --ignore-vuln CVE-2026-112935  # DEV-004
AUDIT_IGNORE += --ignore-vuln CVE-2026-112937  # DEV-004
AUDIT_IGNORE += --ignore-vuln CVE-2026-112938  # DEV-004
AUDIT_IGNORE += --ignore-vuln CVE-2026-112939  # DEV-004
AUDIT_IGNORE += --ignore-vuln CVE-2026-112940  # DEV-004
AUDIT_IGNORE += --ignore-vuln CVE-2026-112941  # DEV-004
AUDIT_IGNORE += --ignore-vuln CVE-2026-144333  # DEV-004
AUDIT_IGNORE += --ignore-vuln CVE-2026-144334  # DEV-004
AUDIT_IGNORE += --ignore-vuln CVE-2026-144335  # DEV-004
AUDIT_IGNORE += --ignore-vuln CVE-2026-144336  # DEV-004
AUDIT_IGNORE += --ignore-vuln CVE-2026-144338  # DEV-004
AUDIT_IGNORE += --ignore-vuln CVE-2026-144339  # DEV-004
AUDIT_IGNORE += --ignore-vuln CVE-2026-144340  # DEV-004
AUDIT_IGNORE += --ignore-vuln CVE-2026-144342  # DEV-004
AUDIT_IGNORE += --ignore-vuln CVE-2026-144352  # DEV-004
AUDIT_IGNORE += --ignore-vuln CVE-2026-144353  # DEV-004
AUDIT_IGNORE += --ignore-vuln CVE-2026-144381  # DEV-004
AUDIT_IGNORE += --ignore-vuln CVE-2026-144382  # DEV-004
AUDIT_IGNORE += --ignore-vuln CVE-2026-144383  # DEV-004
AUDIT_IGNORE += --ignore-vuln CVE-2026-144384  # DEV-004
AUDIT_IGNORE += --ignore-vuln CVE-2026-144385  # DEV-004
AUDIT_IGNORE += --ignore-vuln CVE-2026-144386  # DEV-004
AUDIT_IGNORE += --ignore-vuln CVE-2026-144387  # DEV-004
AUDIT_IGNORE += --ignore-vuln CVE-2026-144388  # DEV-004
AUDIT_IGNORE += --ignore-vuln CVE-2026-144389  # DEV-004
AUDIT_IGNORE += --ignore-vuln CVE-2026-144391  # DEV-004
AUDIT_IGNORE += --ignore-vuln CVE-2026-144392  # DEV-004
AUDIT_IGNORE += --ignore-vuln CVE-2026-144393  # DEV-004
AUDIT_IGNORE += --ignore-vuln CVE-2026-144394  # DEV-004
AUDIT_IGNORE += --ignore-vuln CVE-2026-144395  # DEV-004
AUDIT_IGNORE += --ignore-vuln CVE-2026-144403  # DEV-004
AUDIT_IGNORE += --ignore-vuln CVE-2026-144404  # DEV-004
AUDIT_IGNORE += --ignore-vuln CVE-2026-144405  # DEV-004

.PHONY: check tools format lint types static-state suppressions deps audit secrets tests coverage venv live first-ledger stub-record

check: tools format lint types static-state suppressions deps audit secrets tests coverage
	@echo "check: PASS"

tools:
	@status=0; \
	for t in $(TOOLS); do [ -x "$(BIN)/$$t" ] || { echo "NOT RUN: $$t (missing from $(BIN))"; status=1; }; done; \
	for m in $(PLUGINS); do "$(PY)" -c "import $$m" 2>/dev/null || { echo "NOT RUN: python module $$m (missing)"; status=1; }; done; \
	[ $$status -eq 0 ] && echo "tools: PASS" || { echo "tools: FAIL"; exit 1; }

format:
	$(BIN)/ruff format --check $(PY_FILES)

lint:
	$(BIN)/ruff check $(PY_FILES)

# Extensionless scripts each count as module __main__ for mypy, so each is checked on its own.
types:
	$(BIN)/mypy $(filter %.py,$(PY_FILES))
	@for f in $(filter-out %.py,$(PY_FILES)); do $(BIN)/mypy --no-error-summary "$$f" || exit 1; done; \
	  echo "mypy: scripts checked: $(words $(filter-out %.py,$(PY_FILES)))"

static-state:
	$(PY) tests/checks/static_state.py . $(STATE_FILES)

suppressions:
	$(PY) tests/checks/suppressions.py . $(CODE_FILES)

deps:
	$(PY) tests/checks/deps.py .

# Fresh private cache per run (mode 0700), removed afterwards (DEV-004 mitigation).
audit:
	@cache=$$(mktemp -d) && chmod 0700 "$$cache" && \
	  $(BIN)/pip-audit --require-hashes --disable-pip --progress-spinner off --cache-dir "$$cache" \
	  $(AUDIT_IGNORE) -r requirements-build.txt -r requirements.txt -r requirements-dev.txt; \
	  status=$$?; rm -rf "$$cache"; exit $$status

secrets:
	$(PY) tests/checks/secrets.py . $(BIN)/detect-secrets

# Twice: in file order, then in random order. pytest-randomly prints the seed;
# `make tests RANDOM_SEED=<n>` repeats an order.
RANDOM_SEED ?=
# Live tests drive the reference stub through systemd user scopes; they need a user session,
# which CI runners lack, so they run in `make live`, not in `make check`.
tests:
	@mkdir -p build
	$(BIN)/pytest -p no:randomly -q -m "not live"
	$(BIN)/coverage run -m pytest -p randomly -m "not live" $(if $(RANDOM_SEED),--randomly-seed=$(RANDOM_SEED))

live:
	$(BIN)/pytest -p no:randomly -m live -v

# W tier: coverage of changed lines against DIFF_BASE; warns, never fails the target.
coverage:
	@$(BIN)/coverage xml -q -o build/coverage.xml && \
	  $(BIN)/diff-cover build/coverage.xml --compare-branch=$(DIFF_BASE) --fail-under=100 \
	  || echo "WARN (W tier): changed lines not fully covered (see above)"

# Fresh environment from the pinned files only.
venv:
	python3 -m venv $(VENV)
	$(BIN)/pip install --require-hashes --no-deps -r requirements-build.txt
	$(BIN)/pip install --require-hashes -r requirements.txt -r requirements-dev.txt
	$(BIN)/pip install --no-build-isolation --no-deps -e .

# First ledger from a fresh clone: the environment from the pins, one capture of the reference
# stub (started and stopped through its fixture, stimulated in the window), then its ledger, under
# $(FIRST). Every capture is tagged virtual; nothing timed here is a result.
# Runs go under $(HOPBOUND_RUNS_DIR): from the environment, else hopbound-runs/ (never staged).
HOPBOUND_RUNS_DIR ?= hopbound-runs
export HOPBOUND_RUNS_DIR
FIRST := $(HOPBOUND_RUNS_DIR)/first-ledger
# Before the window: wait for every thermal zone to move < 1 degC over 5 s (at most 60 s).
SETTLE = $(PY) -m hopbound.instrument.settle
TIP    = $(PY) -c 'import sys; from pathlib import Path; from hopbound.fixture.runner import Fixture; \
  f = Fixture.load(Path("profiles/stub")); r = f.run(sys.argv[1], (), Path(sys.argv[2])); \
  print(sys.argv[1] + ": " + r.data.get("status", "?")); sys.exit(0 if r.ok else 1)'

$(BIN)/hopbound:
	$(MAKE) venv

first-ledger: $(BIN)/hopbound
	rm -rf $(FIRST)
	$(TIP) reset $(FIRST)/target
	$(TIP) start $(FIRST)/target
	@$(SETTLE) wait $(FIRST)/thermal-settle.json && \
	  $(BIN)/hopbound capture profiles/stub --for 5 --out $(FIRST)/bundle \
	  --run-dir $(FIRST)/target --stimulate; status=$$?; \
	  $(TIP) stop $(FIRST)/target || status=1; exit $$status
	$(BIN)/hopbound stat $(FIRST)/bundle
	$(BIN)/hopbound ledger $(FIRST)/bundle
	@$(SETTLE) note $(FIRST)/bundle

# One validated record from a fresh clone: the stub's run plan, an idle and a busy arm, each
# checked against the stub's timing contract. A failed contract is an
# answer too: the target fails only if a run or the record does.
RECORD := $(HOPBOUND_RUNS_DIR)/stub-record

stub-record: $(BIN)/hopbound
	rm -rf $(RECORD)
	$(BIN)/hopbound run profiles/stub/manifest.yaml --out $(RECORD)
	$(BIN)/hopbound validate $(RECORD)/record.json
