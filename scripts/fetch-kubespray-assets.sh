#!/usr/bin/env bash
# Compatibility wrapper → `superbuildtiger builder` (ADR 0007). Run on an INTERNET-connected build host.
#   scripts/fetch-kubespray-assets.sh --release v2.31.0 [--kube-version 1.35.4] [--arch amd64] [--os ubuntu-24.04 ...]
set -euo pipefail
cd "$(dirname "${BASH_SOURCE[0]}")/.."
PYTHONPATH=src exec python3 -m superbuildtiger.cli builder build "$@"
