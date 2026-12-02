ROOT := $(abspath ..)
SCRIPT := $(ROOT)/project_template/import_media.py
TOML_FILES := $(ROOT)/project_template/import_media.toml $(CURDIR)/pyproject.toml
TESTS := $(CURDIR)/tests

.PHONY: help lint lint-python lint-toml typecheck test check

help:
	@echo "Available targets:"
	@echo "  make lint        Run Python lint (ruff), TOML lint/format check (tombi), and typecheck (mypy) via uv"
	@echo "  make test        Run the automated test suite (pytest) via uv"
	@echo "  make check       Run both lint and test"

lint: lint-python lint-toml typecheck

lint-python:
	uv run ruff check $(SCRIPT) $(TESTS)

lint-toml:
	uv run tombi lint $(TOML_FILES)
	uv run tombi format --check $(TOML_FILES)

typecheck:
	uv run mypy $(SCRIPT) $(TESTS)

test:
	uv run pytest -v

check: lint test
