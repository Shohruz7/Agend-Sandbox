#!/usr/bin/env bash
# PostToolUse hook (Edit|Write|MultiEdit): format only the file that was just edited.
# Never blocks: formatting problems surface later in `make lint`.
set -u
root="$(cd "$(dirname "$0")/../.." && pwd)"
file="$(python3 -c 'import json,sys; d=json.load(sys.stdin); print(d.get("tool_input",{}).get("file_path",""))' 2>/dev/null || true)"
[ -n "$file" ] && [ -f "$file" ] || exit 0
case "$file" in
  "$root"/*.rs)
    rustfmt --edition 2021 "$file" >/dev/null 2>&1 || true ;;
  "$root"/orchestrator/*.py|"$root"/bench/*.py)
    (cd "$root/orchestrator" && uv run --quiet ruff format "$file" >/dev/null 2>&1) || true ;;
esac
exit 0
