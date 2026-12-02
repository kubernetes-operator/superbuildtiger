#!/usr/bin/env bash
# Browser E2E with a throwaway account. Usage: NODE_PATH=/path/to/node_modules bash scripts/run_e2e.sh
# Creates out/e2e/ (temp DB + temp users file with a random password), runs the loopback server on
# port 8799, runs scripts/e2e_build_plan_ui.mjs, then removes the temp users file. Nothing is downloaded.
set -euo pipefail
cd "$(dirname "$0")/.."
export PYTHONPATH=src
OUT=out/e2e
PORT=${E2E_PORT:-8799}
rm -rf "$OUT"; mkdir -p "$OUT"
USERS="$OUT/auth/users.json"
E2E_USER=e2e-admin
E2E_PASS=$(python3 -c 'import secrets; print("Aa1!" + secrets.token_urlsafe(18))')
export E2E_USER E2E_PASS
export E2E_ASSETS="$PWD/$OUT/assets"
printf '%s\n' "$E2E_PASS" | python3 -m superbuildtiger.cli user add "$E2E_USER" --role admin --password-stdin --users-file "$USERS" >/dev/null
# Fixture offline asset set (random bytes + real SHA-256; the test fake kubespray tarball carries offline.yml)
python3 - "$OUT/assets" <<'PY'
import sys; sys.path.insert(0, "tests")
from pathlib import Path
from test_sprint02_bundles import make_asset_set
make_asset_set(Path(sys.argv[1]), release="v2.30.0", kube="1.34.3")
PY
python3 -m superbuildtiger.cli serve --port "$PORT" --db "$OUT/e2e.sqlite3" --users-file "$USERS" \
  --assets-dir "$OUT/assets" --bundles-dir "$OUT/bundles" > "$OUT/server.log" 2>&1 &
SRV=$!
cleanup() { kill "$SRV" 2>/dev/null || true; rm -f "$USERS"; }
trap cleanup EXIT
for _ in $(seq 1 30); do curl -fsS "http://127.0.0.1:$PORT/healthz" >/dev/null 2>&1 && break; sleep 0.2; done
node scripts/e2e_build_plan_ui.mjs "http://127.0.0.1:$PORT" "$OUT"
# Site-side check of the downloaded bundle: extract and run `install.sh verify` (checksums only, no changes)
B=$(cat "$OUT/bundle-path.txt"); mkdir -p "$OUT/site" && tar -xf "$B" -C "$OUT/site"
(cd "$OUT"/site/playce-kube-* && ./install.sh verify --base "$PWD/../../site-work" && python3 -c "import json;b=json.load(open('bundle.json'));print('  bundle.json:',b['mode'],[c['name'] for c in b['clusters']],[r['key'] for r in b['os_repos']])")
# v0.9 Installer Builder page on the same server
E2E_PASS="Fresh-Pass-42x" node scripts/e2e_builder_ui.mjs "http://127.0.0.1:$PORT" "$OUT"   # the v0.8 E2E changed the password
