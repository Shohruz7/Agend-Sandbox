#!/bin/sh
# Set up the EC2 bench host (ADR 0014): Docker, the pinned gVisor, Rust, uv, XFS volumes on
# the spare EBS disk, the toy image. bench/cloud.py runs it as root from a clone of the repo,
# at the commit under test. Never run it on a machine you keep.
set -eu
export HOME=/root DEBIAN_FRONTEND=noninteractive

apt-get update -qq
apt-get install -y -qq build-essential curl git make xfsprogs zstd
command -v docker >/dev/null 2>&1 || curl -fsSL --proto '=https' https://get.docker.com | sh
sh dev/gvisor/install-runsc.sh
sh dev/xfs/setup-docker-volumes-xfs.sh auto
command -v "$HOME/.cargo/bin/cargo" >/dev/null 2>&1 ||
  curl -fsSL --proto '=https' https://sh.rustup.rs | sh -s -- -y --profile minimal
command -v "$HOME/.local/bin/uv" >/dev/null 2>&1 ||
  curl -fsSL --proto '=https' https://astral.sh/uv/install.sh | sh
export PATH="$HOME/.cargo/bin:$HOME/.local/bin:$PATH"
(cd orchestrator && uv sync -q)
(cd bench && uv sync -q)
docker pull -q python:3.12-slim
make toy-image
cargo build -q -p sandboxd
cargo build -q --release -p sandboxd
# Private store and lock directories, not the world-writable /tmp defaults (M3 follow-up).
install -d -m 0700 /var/lib/asbx /var/lib/asbx/lock
