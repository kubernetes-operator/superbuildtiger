#!/usr/bin/env bash
# Playce Kube air-gap installer entry point. Run on the deploy server (Bastion):
#   sudo ./install.sh            # interactive wizard
#   sudo ./install.sh status     # verify | repo | check | prepare | deploy | kubeconfig | status | contexts | reset
set -euo pipefail
cd "$(dirname "${BASH_SOURCE[0]}")"
command -v python3 >/dev/null 2>&1 || { echo "python3가 필요합니다 (Ubuntu/RHEL 기본 포함)"; exit 1; }
exec python3 installer/playce_installer.py "$@"
