#!/bin/sh
# Install a pinned gVisor (runsc) release and register it with Docker as the "runsc" runtime.
# Used by the Lima dev VM (`make vm-up`) and by CI. Run as root on Linux. Idempotent.
#
# The tarball checksums are pinned here, not fetched from the same bucket, so a tampered
# release can't pass the check. To upgrade: change GVISOR_RELEASE and both SHA512 values,
# taken from the release's gvisor.tar.zstd.sha512 files.
set -eu

GVISOR_RELEASE=20261130.0
SHA512_aarch64=bf540b950619dfc9fff9941914314c2cf892914c0b871eb7281314fcb8c4690156f50d4c3fa7a317c82842049dec0374a0d5d3cbd2fb649e2254f9761e0ce4ca
SHA512_x86_64=8550a08e09926743e0973073ee0b15d2af3fb32e749dbf4b892c7cd76bdd9d5f57c43faffb602bd8e663c5c4004505c1e11281790fbbbe3fa00b5f34e4604aaf
PREFIX=/usr/local/bin

arch=$(uname -m)
case "$arch" in
  aarch64 | arm64) arch=aarch64; want=$SHA512_aarch64 ;;
  x86_64 | amd64) arch=x86_64; want=$SHA512_x86_64 ;;
  *) echo "unsupported architecture: $arch" >&2; exit 1 ;;
esac

# runsc is installed last, so a run interrupted half way is never taken as complete.
if [ -x "$PREFIX/runsc" ] && [ -x "$PREFIX/containerd-shim-runsc-v1" ] && [ -d "$PREFIX/gvisor-bin" ] \
  && "$PREFIX/runsc" --version 2>/dev/null | grep -q "release-$GVISOR_RELEASE"; then
  echo "runsc release-$GVISOR_RELEASE already installed"
else
  command -v zstd >/dev/null 2>&1 || { apt-get update -qq && apt-get install -y -qq zstd; }
  tmp=$(mktemp -d)
  trap 'rm -rf "$tmp"' EXIT
  url="https://storage.googleapis.com/gvisor/releases/release/$GVISOR_RELEASE/$arch/gvisor.tar.zstd"
  curl -fsSL --proto '=https' --tlsv1.2 --retry 3 -o "$tmp/gvisor.tar.zstd" "$url"
  echo "$want  $tmp/gvisor.tar.zstd" | sha512sum -c -
  tar --zstd -xf "$tmp/gvisor.tar.zstd" -C "$tmp"
  # runsc finds its helpers in gvisor-bin/ next to itself.
  rm -f "$PREFIX/runsc"
  rm -rf "$PREFIX/gvisor-bin"
  cp -R "$tmp/gvisor-bin" "$PREFIX/gvisor-bin"
  chmod -R a+rX "$PREFIX/gvisor-bin"
  install -m 0755 "$tmp/containerd-shim-runsc-v1" "$PREFIX/"
  install -m 0755 "$tmp/runsc" "$PREFIX/"
fi

"$PREFIX/runsc" --version
# Register with Docker only if needed: restarting Docker stops every running container.
if ! docker info --format '{{json .Runtimes}}' | grep -q '"runsc"'; then
  "$PREFIX/runsc" install
  systemctl restart docker
fi
docker info --format '{{json .Runtimes}}' | grep -q '"runsc"' || { echo "runsc not registered with Docker" >&2; exit 1; }
echo "runsc registered with Docker"
