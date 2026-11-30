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
printf '%s\n' "$E2E_PASS" | python3 -m superbuildtiger.cli user add "$E2E_USER" --role admin --password-stdin --users-file "$USERS" >/dev/null
python3 -m superbuildtiger.cli serve --port "$PORT" --db "$OUT/e2e.sqlite3" --users-file "$USERS" > "$OUT/server.log" 2>&1 &
SRV=$!
cleanup() { kill "$SRV" 2>/dev/null || true; rm -f "$USERS"; }
trap cleanup EXIT
for _ in $(seq 1 30); do curl -fsS "http://127.0.0.1:$PORT/healthz" >/dev/null 2>&1 && break; sleep 0.2; done
node scripts/e2e_build_plan_ui.mjs "http://127.0.0.1:$PORT" "$OUT"
