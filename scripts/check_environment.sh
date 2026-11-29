#!/usr/bin/env bash
# Read-only development environment diagnostics. Does not install anything.
set -euo pipefail
cd "$(dirname "$0")/.."
printf 'Project: %s\n' "$PWD"
printf 'Python: '; python3 --version
printf 'Git: '; if command -v git >/dev/null 2>&1; then git --version; else echo 'not installed'; fi
for agent in codex claude; do
  if command -v "$agent" >/dev/null 2>&1; then
    printf '%s CLI: found (%s)\n' "$agent" "$(command -v "$agent")"
  else
    printf '%s CLI: not found (optional)\n' "$agent"
  fi
done
python3 -m unittest discover -s tests -v
PYTHONPATH=src python3 -m superbuildtiger.cli validate specs/examples/ha-airgap.json
bash -n scripts/playce-kube-discovery.sh
printf '\nBaseline checks complete. This project does not install Kubernetes.\n'
