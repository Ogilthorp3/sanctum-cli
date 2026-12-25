.PHONY: help venv install dev test lint format typecheck check clean run dragon-packages

PYTHON ?= python3.12
VENV ?= .venv
ACTIVATE = . $(VENV)/bin/activate

help:
	@echo "sanctum-cli — dev targets"
	@echo
	@echo "  make venv        Create $(VENV) using uv"
	@echo "  make install     Install package + dev deps (editable)"
	@echo "  make test        Run pytest"
	@echo "  make lint        Run ruff lint"
	@echo "  make format      Run ruff format"
	@echo "  make typecheck   Run mypy"
	@echo "  make check       Run all gates (lint + typecheck + test)"
	@echo "  make run         sanctum status against live config"
	@echo "  make dragon-packages   Renew the fixed packages of the Python Dragon"
	@echo "  make clean       Remove venv + caches"

venv:
	@if [ -d "$(VENV)" ]; then \
		echo "$(VENV) already exists; skipping (use 'make clean' to recreate)"; \
	else \
		uv venv --python $(PYTHON) $(VENV); \
	fi

install: venv
	uv pip install --python $(VENV)/bin/python -e ".[dev]"

test:
	$(ACTIVATE) && pytest

lint:
	$(ACTIVATE) && ruff check sanctum_cli tests

format:
	$(ACTIVATE) && ruff format sanctum_cli tests
	$(ACTIVATE) && ruff check --fix sanctum_cli tests

typecheck:
	$(ACTIVATE) && mypy sanctum_cli

check: lint typecheck test

run:
	$(ACTIVATE) && sanctum status

# `sanctum dragon install --runtime python` installs exactly sanctum_cli/data/dragon-packages.txt:
# mlx-lm and everything behind it, each with 1 version and its checksums. To renew the file:
#   1. For another mlx-lm, change DEFAULT_MLX_LM_VERSION in sanctum_cli/commands/dragon.py.
#   2. Run `make dragon-packages`, and try that Dragon on a Mac.
#   3. Does a new Dragon need it? Release this program first, then name the Dragon in the feed.
# A bad release is mostly found in its first days, so each package must be 1 week old. You need a
# fix that is younger? `make dragon-packages AGE="1 day"`. macOS 14 is the oldest that mlx runs on.
AGE ?= 1 week
dragon-packages:
	sed -n 's/^DEFAULT_MLX_LM_VERSION = "\(.*\)"/mlx-lm==\1/p' sanctum_cli/commands/dragon.py \
	| MACOSX_DEPLOYMENT_TARGET=14.0 uv pip compile - --quiet --upgrade --exclude-newer "$(AGE)" \
		--python-version 3.12 --python-platform aarch64-apple-darwin \
		--only-binary :all: --generate-hashes \
		--custom-compile-command "make dragon-packages" \
		--output-file sanctum_cli/data/dragon-packages.txt

clean:
	rm -rf $(VENV) build dist .mypy_cache .pytest_cache .ruff_cache htmlcov .coverage
	find . -type d -name __pycache__ -exec rm -rf {} + 2>/dev/null || true
