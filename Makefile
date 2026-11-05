# NeptuneMemory CI
# Usage: make ci        — full pipeline (container + install + test + teardown)
#        make test      — run all tests (assumes container running)
#        make container — start local Neptune container (idempotent)
#        make install   — pip install with all extras into .venv

SHELL := /bin/bash
.DEFAULT_GOAL := help

VENV := .venv
PYTHON := $(VENV)/bin/python3
PIP := $(VENV)/bin/pip

.PHONY: help ci ci-fargate test container container-stop install clean oss-gate-internal

# oss-gate-internal runs edition/hooks/pre-commit --range when the edition/
# overlay is present (edition/README.md describes it) and skips otherwise.
# OSS_GATE_PYTHON is the interpreter it uses.
NM_ROOT := $(patsubst %/,%,$(dir $(abspath $(lastword $(MAKEFILE_LIST)))))
OSS_GATE_PYTHON ?= $(if $(wildcard $(NM_ROOT)/$(PYTHON)),$(NM_ROOT)/$(PYTHON),python3)

help:
	@echo "make ci             — full CI pipeline (oss-gate-internal + container + install + test + stop)"
	@echo "make oss-gate-internal — run edition/hooks/pre-commit --range when edition/ is present"
	@echo "make ci-fargate     — run tests on Fargate (all shards in parallel, ~10 min)"
	@echo "make test           — run all tests (container must be running)"
	@echo "make container      — start local Neptune container (idempotent)"
	@echo "make container-stop — stop container"
	@echo "make install        — create venv and install all extras"
	@echo "make clean          — remove venv, stop container"

ci: oss-gate-internal container install
	@rc=0; \
	NEPTUNE_GRAPH_ID=local \
	NM_KIROCREW_DATA_DIR= \
	NEPTUNE_MEMORY_S3_BUCKET=neptune-memory-local \
	NEPTUNE_DISPATCH_MAX_PENDING=1000 \
	AWS_DEFAULT_REGION=us-east-1 \
	NEPTUNE_ANALYTICS_ENDPOINT_URL="http://localhost:$$(cat .ci-port)" \
	$(PYTHON) test/test_all.py || rc=$$?; \
	$(MAKE) _server-log-summary; \
	echo ""; \
	echo "── tmux tests ──"; \
	bash bin/tmux/run-tests-safe.sh all || rc=$$((rc + $$?)); \
	$(MAKE) container-stop; \
	exit $$rc

# Exits with the hook's status. Skipped, exit 0, only where there is no
# edition/ overlay at all.
oss-gate-internal:
	@if [ ! -d "$(NM_ROOT)/edition/oss_gate" ]; then \
		echo "oss-gate-internal: skipped (no edition/ overlay)"; exit 0; \
	fi; \
	OSS_GATE_PYTHON="$(OSS_GATE_PYTHON)" sh "$(NM_ROOT)/edition/hooks/pre-commit" --range

ci-fargate: install
	@echo "=== Running NeptuneMemory tests on Fargate (the shards in ci/fargate/nm-suite.json) ==="
	$(PYTHON) tests/nm-test-runner --all

install: $(VENV)/.installed

$(VENV)/.installed: pyproject.toml
	python3 -m venv $(VENV)
	$(PIP) install -q --upgrade pip
	$(PIP) install -q -e ".[web,episode-index,dev,ontology]"
	@touch $@

container:
	@bin/test-container start

container-stop:
	@bin/test-container stop

test: $(VENV)/.installed
	@test -f .ci-port || { echo "ERROR: no .ci-port — run 'make container' first"; exit 1; }
	@rc=0; \
	NEPTUNE_GRAPH_ID=local \
	NM_KIROCREW_DATA_DIR= \
	NEPTUNE_MEMORY_S3_BUCKET=neptune-memory-local \
	NEPTUNE_DISPATCH_MAX_PENDING=1000 \
	AWS_DEFAULT_REGION=us-east-1 \
	NEPTUNE_ANALYTICS_ENDPOINT_URL="http://localhost:$$(cat .ci-port)" \
	$(PYTHON) test/test_all.py || rc=$$?; \
	$(MAKE) _server-log-summary; \
	echo ""; \
	echo "── tmux tests ──"; \
	bash bin/tmux/run-tests-safe.sh all || rc=$$((rc + $$?)); \
	exit $$rc

_server-log-summary:
	@echo ""
	@echo "── Neptune Server Log Summary ──"
	@name=$$(cat .ci-container 2>/dev/null); \
	if [ -n "$$name" ] && docker inspect "$$name" >/dev/null 2>&1; then \
		oom=$$(docker logs "$$name" 2>&1 | grep -c "Out of [Mm]emory\|MEMORY_LIMIT_EXCEEDED"); \
		dict=$$(docker logs "$$name" 2>&1 | grep "Alloc Stats.*Dictionary_ForwardMap" | tail -1 | sed 's/.*allocated bytes:[[:space:]]*//'); \
		segs=$$(docker logs "$$name" 2>&1 | grep -c "Cannot allocate new segment"); \
		vss=$$(docker logs "$$name" 2>&1 | grep -c "DFX_VSSUpsert"); \
		echo "  OOM errors:          $$oom"; \
		echo "  Segment failures:    $$segs"; \
		echo "  VSSUpsert failures:  $$vss"; \
		echo "  Dict ForwardMap:     $$dict bytes"; \
		if [ "$$oom" -gt 0 ]; then \
			echo "  ⚠ Container hit memory limit — increase NEPTUNE_TEST_MEMORY or reduce test cycles"; \
		fi; \
	else \
		echo "  (container not running — no log available)"; \
	fi

clean:
	-bin/test-container stop 2>/dev/null
	rm -rf $(VENV) .ci-port .ci-container .ci-lock .ci-p8-config.json
