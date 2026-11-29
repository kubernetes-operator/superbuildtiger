"""Planning-only CLI — deliberately refuses installation and upgrade."""
from __future__ import annotations
import argparse
import json
import sys
from pathlib import Path
from .validation import validate
from .planner import build_plan


def main(argv=None):
    parser = argparse.ArgumentParser(prog="superbuildtiger", description="Playce Kube Installer scaffold (planning-only)")
    sub = parser.add_subparsers(dest="command", required=True)
    v = sub.add_parser("validate", help="Validate a design JSON without side effects")
    v.add_argument("spec", type=Path)
    b = sub.add_parser("build-plan", help="Generate a plan only — not an installable bundle")
    b.add_argument("spec", type=Path)
    b.add_argument("--output", type=Path, required=True)
    sv = sub.add_parser("serve", help="Run loopback-only local planning API + UI (no live operations)")
    sv.add_argument("--host", default="127.0.0.1", help="Loopback only; other addresses are refused")
    sv.add_argument("--port", type=int, default=8765)
    sv.add_argument("--db", default="out/superbuildtiger-dev.sqlite3", help="SQLite path (planning metadata only)")
    sub.add_parser("install", help="DISABLED: intentionally no real install in scaffold")
    sub.add_parser("upgrade", help="DISABLED: intentionally no real upgrade in scaffold")
    args = parser.parse_args(argv)
    if args.command in {"install", "upgrade"}:
        print("REFUSED: live Kubernetes modification not implemented. Planning-only scaffold.", file=sys.stderr)
        return 5
    if args.command == "serve":
        from .api import serve
        Path(args.db).parent.mkdir(parents=True, exist_ok=True)
        serve(args.db, args.host, args.port)
        return 0
    try:
        spec = json.loads(args.spec.read_text(encoding="utf-8"))
        if args.command == "validate":
            result = validate(spec)
            print(json.dumps(result, ensure_ascii=False, indent=2))
            return 0 if result["valid"] else 2
        if args.command == "build-plan":
            p = build_plan(spec, args.output)
            print(f"PLAN ONLY: {args.output}/package-plan.json (installable={p['bundle_installable']})")
            return 0
    except (OSError, ValueError, json.JSONDecodeError) as exc:
        print(f"ERROR: {exc}", file=sys.stderr)
        return 2
    return 1

if __name__ == "__main__":
    raise SystemExit(main())
