.PHONY: setup build dev fmt lint test test-fast escape e2e images eval bench bench-up bench-down

PY := cd orchestrator && uv run

setup:
	rustup component add rustfmt clippy
	cd orchestrator && uv sync
	cd bench && uv sync

build:
	cargo build --release

dev:
	@echo "make dev: available from M4 (sandboxd + one toy task with the fake model)"; exit 1

fmt:
	cargo fmt --all
	$(PY) ruff format .
	$(PY) ruff check --fix .

lint:
	cargo fmt --all -- --check
	cargo clippy --all-targets -- -D warnings
	$(PY) ruff format --check .
	$(PY) ruff check .
	$(PY) mypy

# Full suite. Docker-backed tests skip with a message when Docker is unavailable.
test:
	cargo test --all-targets
	$(PY) pytest -q

# Unit tests only: no Docker, no network. Used by the Claude Stop hook.
test-fast:
	cargo test --lib -q
	$(PY) pytest -q -m "not docker and not e2e"

escape:
	@echo "make escape: available from M2 (escape suite)"; exit 1

e2e:
	@echo "make e2e: available from M4 (toy suite, fake model)"; exit 1

images:
	@echo "make images: available from M7 (pulls SWE-bench images; tens of GB)"; exit 1

# Costs money. Runs a 5-task pilot and prints projected cost before the full run.
eval:
	@echo "make eval: available from M7"; exit 1

bench:
	cd bench && uv run python $(NAME).py

bench-up:
	cd infra && npx cdk deploy BenchStack

bench-down:
	cd infra && npx cdk destroy BenchStack
