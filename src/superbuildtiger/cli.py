"""Planning-only CLI — deliberately refuses installation and upgrade."""
from __future__ import annotations
import argparse
import json
import sys
from pathlib import Path
from .validation import validate
from .planner import build_plan

DEFAULT_USERS_FILE = "var/auth/users.json"


def _read_new_password(args, username, getpass_fn):
    if args.password_stdin:
        pw = sys.stdin.readline().rstrip("\n")
    else:
        pw = getpass_fn(f"New password for {username}: ")
        if pw != getpass_fn("Repeat password: "):
            raise ValueError("passwords do not match")
    return pw


def user_command(args, getpass_fn=None) -> int:
    """Operator account management. Passwords are read interactively (or from stdin), never from argv."""
    import getpass
    from .auth import PolicyError, UsersFile
    getpass_fn = getpass_fn or getpass.getpass
    users = UsersFile(args.users_file)
    try:
        if args.user_cmd == "add":
            info = users.add_user(args.username, _read_new_password(args, args.username, getpass_fn),
                                  role=args.role, can_create_customers=args.can_create_customers)
            print(f"added user {info['username']} (role={info['role']}, can_create_customers={info['can_create_customers']}) -> {args.users_file}")
        elif args.user_cmd == "passwd":
            users.set_password(args.username, _read_new_password(args, args.username, getpass_fn))
            print(f"password changed for {args.username}")
        elif args.user_cmd in ("disable", "enable"):
            users.set_disabled(args.username, args.user_cmd == "disable")
            print(f"{args.user_cmd}d {args.username}")
        elif args.user_cmd == "list":
            print(json.dumps(users.list_users(), ensure_ascii=False, indent=2))
        elif args.user_cmd == "policy":
            pol = users.set_policy(min_length=args.min_length, min_character_classes=args.min_character_classes,
                                   max_age_days=args.max_age_days, history=args.history)
            print("password policy: " + json.dumps(pol))
        return 0
    except PolicyError as exc:
        print("REFUSED: " + "; ".join(exc.problems), file=sys.stderr)
        return 3
    except (ValueError, PermissionError, FileNotFoundError) as exc:
        print(f"ERROR: {exc}", file=sys.stderr)
        return 2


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
    sv.add_argument("--users-file", default=DEFAULT_USERS_FILE, help="Password file (JSON, chmod 600)")
    sv.add_argument("--assets-dir", default="var/assets", help="Offline asset store (from scripts/fetch-kubespray-assets.sh)")
    sv.add_argument("--bundles-dir", default="out/bundles", help="Where generated installer bundles are written")
    sv.add_argument("--builder", action="store_true", help="Enable web-triggered asset builds (INTERNET-connected build host only)")
    bd = sub.add_parser("builder", help="INTERNET build host: collect Kubespray assets + offline OS repos into the asset store")
    bd.add_argument("action", choices=["build", "kubespray", "os"])
    bd.add_argument("--release", default=None, help="Kubespray tag/line (default: pinned latest-1)")
    bd.add_argument("--kube-version", default=None)
    bd.add_argument("--arch", default="amd64", choices=["amd64", "arm64"])
    bd.add_argument("--os", action="append", default=[], help="OS repo key (repeatable): ubuntu-22.04, ubuntu-24.04, el8, el9")
    bd.add_argument("--assets-dir", default="var/assets")
    bd.add_argument("--force", action="store_true")
    bd.add_argument("--images-only", action="store_true",
                    help="kubespray: re-fetch only the image archives of an existing asset set (registry → archive)")
    bd.add_argument("--charts-only", action="store_true",
                    help="kubespray: add the Helm charts Kubespray needs offline (e.g. Cilium) to an existing asset set")
    a = sub.add_parser("assets", help="List / verify offline asset sets (read-only; never downloads)")
    a.add_argument("action", choices=["list"])
    a.add_argument("--assets-dir", default="var/assets")
    u = sub.add_parser("user", help="Manage password-file accounts (interactive password prompt)")
    usub = u.add_subparsers(dest="user_cmd", required=True)
    for name in ("add", "passwd", "disable", "enable", "list", "policy"):
        x = usub.add_parser(name)
        x.add_argument("--users-file", default=DEFAULT_USERS_FILE)
        if name == "policy":   # change the policy stored in an existing users file (no value = unchanged)
            x.add_argument("--min-length", type=int)
            x.add_argument("--min-character-classes", type=int)
            x.add_argument("--max-age-days", type=int)
            x.add_argument("--history", type=int)
        elif name != "list":
            x.add_argument("username")
        if name in ("add", "passwd"):
            x.add_argument("--password-stdin", action="store_true", help="read the password from one stdin line")
        if name == "add":
            x.add_argument("--role", choices=["admin", "user"], default="user")
            x.add_argument("--can-create-customers", action="store_true")
    sub.add_parser("install", help="DISABLED here: installs run at the site via the bundle's install.sh")
    sub.add_parser("upgrade", help="DISABLED: intentionally no real upgrade in scaffold")
    args = parser.parse_args(argv)
    if args.command in {"install", "upgrade"}:
        print("REFUSED: live Kubernetes modification not implemented. Planning-only scaffold.", file=sys.stderr)
        return 5
    if args.command == "serve":
        from .api import serve
        Path(args.db).parent.mkdir(parents=True, exist_ok=True)
        serve(args.db, args.users_file, args.host, args.port, args.assets_dir, args.bundles_dir, args.builder)
        return 0
    if args.command == "user":
        return user_command(args)
    if args.command == "builder":
        from .builder import Builder, BuildError
        try:
            b = Builder(args.assets_dir)
            if args.action == "os":
                for k in args.os or ["ubuntu-24.04"]:
                    b.fetch_os_repo(k, args.arch, force=args.force)
            elif args.action == "kubespray":
                b.fetch_kubespray(args.release, args.arch, args.kube_version, args.force, images_only=args.images_only,
                                  charts_only=args.charts_only)
            else:
                print(json.dumps(b.build(args.release, args.arch, args.kube_version, args.os, args.force), indent=2))
        except BuildError as exc:
            print(f"BUILD FAILED: {exc}", file=sys.stderr)
            return 4
        return 0
    if args.command == "assets":
        from .assets import AssetStore
        d = AssetStore(args.assets_dir).describe()
        if not d["sets"]:
            print(f"No asset sets under {args.assets_dir}. Build them on an internet-connected host: superbuildtiger builder build --release v2.31.0 --os ubuntu-24.04")
        for st in d["sets"]:
            gib = st["total_size"] / 1024 ** 3
            print(f"{st['engine']} {st['release']} {st['arch']} k8s {st['kubernetes_version']}: "
                  f"{'VERIFIED' if st['verified'] else 'INVALID'} · {len(st['files'])} files · {gib:.2f} GiB"
                  + ("" if st["verified"] else " · " + "; ".join(st["problems"])))
        return 0 if all(st["verified"] for st in d["sets"]) else 3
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
