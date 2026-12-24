.PHONY: setup build dev fmt lint test test-fast escape escape-report chaos e2e toy-image images eval bench bench-up bench-down bench-cloud \
	vm-up vm-down vm-delete vm-shell

# Runtime for Docker-backed tests: runc (default, not isolated) or runsc (gVisor).
# On macOS, RUNTIME=runsc talks to the Lima gVisor VM (make vm-up); on Linux, to local Docker.
RUNTIME ?= runc
VM := asbx-gvisor
export ASBX_TEST_RUNTIME := $(RUNTIME)
ifeq ($(RUNTIME)$(shell uname -s),runscDarwin)
export DOCKER_HOST := unix://$(HOME)/.lima/$(VM)/sock/docker.sock
endif
# Workspace storage (ADR 0005): an XFS-quota volume per sandbox. Docker Desktop has no XFS
# project quotas, so runc on macOS uses the memory-backed tmpfs workspace instead.
ifeq ($(RUNTIME)$(shell uname -s),runcDarwin)
WORKSPACE ?= tmpfs
else
WORKSPACE ?= volume
endif
export ASBX_WORKSPACE := $(WORKSPACE)
# The Lima VM's volumes live on a real (virtual) XFS disk; CI's is a loop file. Tests that
# depend on real disk behaviour check this (workspace memory charging, ADR 0005).
ifeq ($(shell uname -s),Darwin)
export ASBX_REAL_XFS := 1
endif
# A gVisor run must really reach gVisor: fail instead of skipping when Docker is unreachable
# (e.g. the VM is down), so `RUNTIME=runsc make test` can't pass without testing anything.
ifeq ($(RUNTIME),runsc)
export ASBX_REQUIRE_DOCKER := 1
endif

PY := cd orchestrator && uv run

setup:
	rustup component add rustfmt clippy
	cd orchestrator && uv sync
	cd bench && uv sync
	cd infra && npm ci

build:
	cargo build --release

# One toy task, end to end, with the fake model: a private sandboxd on the runtime chosen by
# RUNTIME, the coder, the grader. Free. Needs the toy image (make toy-image).
dev:
	cargo build -q -p sandboxd
	$(PY) python -m agentsandbox.toy --spawn-sandboxd --tasks toy-01-pagination --expect-solved 1

fmt:
	cargo fmt --all
	$(PY) ruff format .
	$(PY) ruff check --fix .

lint:
	cargo fmt --all -- --check
	cargo clippy --all-targets -- -D warnings
	$(PY) ruff format --check . ../bench
	$(PY) ruff check . ../bench
	$(PY) mypy
	$(PY) mypy --strict ../bench/escape_report.py ../bench/sandbox_start.py ../bench/chaos.py ../bench/sandbox_perf.py ../bench/throughput.py ../bench/cloud.py

# Full suite. Docker-backed tests skip with a message when Docker is unavailable.
test:
	cargo test --all-targets
	$(PY) pytest -q -m "not e2e"
	$(PY) pytest -q ../bench/tests

# Unit tests only: no Docker, no network. Used by the Claude Stop hook.
test-fast:
	cargo test --lib -q
	$(PY) pytest -q -m "not docker and not e2e"
	$(PY) pytest -q -m "not docker" ../bench/tests

# Escape suite (SPEC §6.2): real attacks, one runtime (RUNTIME=runc|runsc). Prints N/N contained.
# SOURCE=pool runs every attack in a sandbox claimed from a warm pool.
SOURCE ?= cold
escape:
	cd bench && uv run python escape_report.py --runtime $(RUNTIME) --source $(SOURCE) --no-write

# Same, and writes bench/results/escape-<runtime>-<date>-<sha>.json. ARGS e.g. --host-label=...
escape-report:
	cd bench && uv run python escape_report.py --runtime $(RUNTIME) --source $(SOURCE) $(ARGS)

# E4 chaos (SPEC §12.4): fake model, 32 toy tasks at once, 200 random kills of sandboxes,
# workers and sandboxd, each run checked against a crash-free reference. Free, but long;
# writes bench/results/chaos-*.json. Needs the toy image (make toy-image).
chaos:
	cargo build -q -p sandboxd
	cd bench && uv run python chaos.py --runtime $(RUNTIME) $(ARGS)

# All 10 toy tasks through a real sandboxd with the fake model (must solve 10/10), plus the
# isolation and failure-path end-to-end tests. Free; proves the plumbing, not the model.
e2e:
	cargo build -q -p sandboxd
	ASBX_REQUIRE_DOCKER=1 $(PY) pytest -q -m e2e

# Toy task image (M4), built with no context so hidden tests never reach the daemon.
# On macOS it's built into Docker Desktop and into the Lima gVisor VM (if it's running).
TOY_IMAGE := agentsandbox/toy:1
export ASBX_TOY_IMAGE := $(TOY_IMAGE)
toy-image:
	docker build -q -t $(TOY_IMAGE) - < tasks/toy/Dockerfile
ifeq ($(shell uname -s),Darwin)
	@if limactl list -q 2>/dev/null | grep -qx $(VM); then \
	  DOCKER_HOST=unix://$(HOME)/.lima/$(VM)/sock/docker.sock docker build -q -t $(TOY_IMAGE) - < tasks/toy/Dockerfile; \
	else echo "Lima VM $(VM) not found: built for Docker Desktop only"; fi
endif

# Pulls SWE-bench images (tens of GB, x86). ARGS='--ids <id>,<id>' for some of the subset.
images:
	cd orchestrator && uv run --with datasets==5.2.0 python -m agentsandbox.eval.prepare fetch
	cd orchestrator && uv run python -m agentsandbox.eval.prepare images $(ARGS)

# Costs money with a real model: it runs a 5-task pilot, prints the projected cost and stops.
# make eval CONFIG=full ARGS="--model deepseek-flash --max-usd 5 --sandboxd unix:///sock"
# make eval ARGS="--resume RUN_ID --confirm --sandboxd unix:///sock"
eval:
	cd orchestrator && uv run python -m agentsandbox.eval run $(if $(CONFIG),--config $(CONFIG)) $(ARGS)

# ARGS go to the script, e.g. make bench NAME=sandbox_start RUNTIME=runsc ARGS='--pool --concurrency 16'
bench:
	cd bench && uv run python $(NAME).py $(ARGS)

# The EC2 bench host (ADR 0014). COSTS MONEY. Without ARGS=--confirm, bench-up and
# bench-cloud only print what they would do. bench-cloud: create, run, fetch, destroy.
bench-up:
	cd bench && uv run python cloud.py up $(ARGS)

bench-down:
	cd bench && uv run python cloud.py down $(ARGS)

bench-cloud:
	cd bench && uv run python cloud.py run $(ARGS)

# gVisor dev VM (macOS). Config: dev/lima/gvisor.yaml; runsc pinned in dev/gvisor/install-runsc.sh.
vm-up:
	@test -d $(HOME)/.lima/_disks/asbx-xfs || limactl disk create asbx-xfs --size 20GiB --format raw
	@if limactl list -q 2>/dev/null | grep -qx $(VM); then limactl start $(VM); \
	else limactl start --name=$(VM) --tty=false dev/lima/gvisor.yaml; fi
	limactl copy dev/gvisor/install-runsc.sh $(VM):/tmp/install-runsc.sh
	limactl shell $(VM) sudo sh /tmp/install-runsc.sh
	limactl copy dev/xfs/setup-docker-volumes-xfs.sh $(VM):/tmp/setup-xfs.sh
	limactl shell $(VM) sudo sh /tmp/setup-xfs.sh auto
	@echo "VM ready: RUNTIME=runsc make test"

vm-down:
	limactl stop $(VM)

vm-delete:
	limactl delete --force $(VM)

vm-shell:
	limactl shell $(VM)
