#!/usr/bin/env python3
"""Serve existing static Installer mockup locally (no network fetch, no Kubernetes actions).

Accessible at http://127.0.0.1:8765/playce-installer-mockup-v0.8.html
Use an SSH tunnel to view from your workstation when the server is remote.
"""
from __future__ import annotations
import argparse
from functools import partial
from http.server import SimpleHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path


class QuietHandler(SimpleHTTPRequestHandler):
    def end_headers(self):
        self.send_header("Cache-Control", "no-store")
        self.send_header("X-Content-Type-Options", "nosniff")
        super().end_headers()


def main() -> None:
    parser = argparse.ArgumentParser(description="Local mockup preview (static only)")
    parser.add_argument("--host", default="127.0.0.1", help="Bind address; 127.0.0.1 is recommended")
    parser.add_argument("--port", default=8765, type=int)
    args = parser.parse_args()
    root = Path(__file__).resolve().parents[1] / "mockups"
    if args.host not in {"127.0.0.1", "localhost", "::1"}:
        raise SystemExit("Refusing external bind: static preview must use loopback; access via SSH tunnel")
    handler = partial(QuietHandler, directory=str(root))
    with ThreadingHTTPServer((args.host, args.port), handler) as server:
        print(f"STATIC MOCKUP: http://{args.host}:{args.port}/playce-installer-mockup-v0.8.html", flush=True)
        print("No backend or Installer execution is attached. Ctrl+C to stop.", flush=True)
        try:
            server.serve_forever()
        except KeyboardInterrupt:
            pass

if __name__ == "__main__":
    main()
