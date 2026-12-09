#!/usr/bin/env bash
# Stop hook: if code changed (uncommitted), run `make test-fast` before Claude may stop.
# On failure, exit 2 so the failure is fed back to Claude. Gives up after 3 consecutive
# failures so a stuck test-fix loop ends and the human can step in (docs/AGENT_SETUP.md).
set -u
root="$(cd "$(dirname "$0")/../.." && pwd)"
cd "$root" || exit 0
state_dir="$root/.claude/state"
counter="$state_dir/stop-test-failures"
mkdir -p "$state_dir"

changed="$(git status --porcelain -- '*.rs' '*.py' '*.toml' 'Makefile' 2>/dev/null | grep -v '^??.*__pycache__' || true)"
if [ -z "$changed" ]; then
  rm -f "$counter"
  exit 0
fi

if out="$(make test-fast 2>&1)"; then
  rm -f "$counter"
  exit 0
fi

n=$(( $(cat "$counter" 2>/dev/null || echo 0) + 1 ))
echo "$n" > "$counter"
if [ "$n" -ge 3 ]; then
  rm -f "$counter"
  echo "make test-fast still failing after 3 attempts; stopping so the human can decide." >&2
  exit 0
fi
{
  echo "make test-fast failed (attempt $n/3). Fix the failure; never weaken or skip tests."
  echo "$out" | tail -60
} >&2
exit 2
