#!/usr/bin/env bash
# Prints the correct agent prompt; never invokes or grants permissions to an agent automatically.
set -euo pipefail
cd "$(dirname "$0")/.."
case "${1:-}" in
  codex) cat docs/prompts/CODEX_START.md ;;
  claude) cat docs/prompts/CLAUDE_START.md ;;
  *) printf 'Usage: bash scripts/first_sprint_prompt.sh codex|claude\n' >&2; exit 2 ;;
esac
