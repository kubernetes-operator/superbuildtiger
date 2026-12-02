"""Local development HTTP API (standard library only) — Sprint 01.

SECURITY: login uses the password-file provider (`auth.PasswordFileAuth`, HttpOnly +
SameSite=Strict session cookie). Because the server speaks plain HTTP (no TLS yet) it:
- refuses to bind to anything other than loopback (use an SSH tunnel),
- rejects requests whose Host header is not a loopback name (DNS-rebinding defense),
- requires `Content-Type: application/json` on writes and rejects foreign `Origin`
  headers (no CORS is ever granted), which blocks drive-by browser CSRF,
- never accepts simulation headers or client-supplied customer IDs as identity.
It never performs SSH, Kubernetes, ansible, OS or download operations.
"""
from __future__ import annotations

import json
import re
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from urllib.parse import parse_qs, urlsplit

from . import __version__
from .auth import AuthError, PasswordFileAuth, PolicyError, ProviderFn
from .releases import EngineReleaseCatalog
from .builder import BuilderService
from .store import ApiError, Invalid, NotFound, Store

LOOPBACK_HOSTS = {"127.0.0.1", "localhost", "::1"}
MAX_BODY = 1_000_000
MOCKUP_DIR = Path(__file__).resolve().parents[2] / "mockups"
MOCKUP_FILE = "playce-builder-v0.9.html"   # v0.8 mockup stays at /mockups/playce-installer-mockup-v0.8.html


def _forbidden(msg):
    from .store import Forbidden
    return Forbidden(msg)


class Unauthorized(ApiError):
    status = 401
    code = "UNAUTHENTICATED"


ROUTES: list[tuple[str, re.Pattern, str, bool]] = []


def route(method: str, pattern: str, public: bool = False):
    def deco(fn):
        ROUTES.append((method, re.compile("^" + pattern + "$"), fn.__name__, public))
        return fn
    return deco


def openapi_document() -> dict:
    def op(summary, tag, body=None, status="200"):
        o = {"summary": summary, "tags": [tag], "responses": {status: {"description": "OK"},
                                                               "404": {"description": "Not found or not visible"},
                                                               "422": {"description": "Validation failed"}}}
        if body:
            o["requestBody"] = {"required": True, "content": {"application/json": {"schema": {"$ref": f"#/components/schemas/{body}"}}}}
        return o

    obj = {"type": "object"}
    return {
        "openapi": "3.0.3",
        "info": {
            "title": "SuperBuildTiger local planning API",
            "version": __version__,
            "description": "Loopback-only API. Build plans, and installable Kubespray bundles generated from verified offline assets (the server never executes them). "
                           "Password-file login with HttpOnly session cookie (sbt_session).",
        },
        "servers": [{"url": "http://127.0.0.1:8765"}],
        "paths": {
            "/healthz": {"get": op("Development server status (public)", "system")},
            "/v1/auth/login": {"post": op("Password-file login; sets HttpOnly session cookie (public)", "auth", "Login")},
            "/v1/auth/logout": {"post": op("Invalidate session", "auth")},
            "/v1/auth/session": {"get": op("Current principal and password policy summary", "auth")},
            "/v1/auth/password": {"post": op("Change own password (current + new; min 8 chars, policy enforced). "
                                             "Public so an expired password can be changed with username", "auth", "PasswordChange")},
            "/v1/customers/{customerId}/grants": {"get": op("Per-customer access grants", "access"),
                                                  "post": op("Set/remove grant (owner or admin)", "access", "Grant")},
            "/v1/workspace/mockup-v0.8": {"get": op("Server-authoritative workspace in v0.8 browser shape", "workspace")},
            "/v1/catalog/engine-releases/{engine}": {"get": op("Release-pinned engine releases with pin/retention policy", "catalog")},
            "/v1/customers": {"get": op("List customers visible to principal", "customers"),
                              "post": op("Create customer (grants creator)", "customers", "CustomerCreate", "201")},
            "/v1/customers/{customerId}": {"get": op("Get customer", "customers")},
            "/v1/customers/{customerId}/projects": {"get": op("List projects", "customers"),
                                                    "post": op("Create project", "customers", "ProjectCreate", "201")},
            "/v1/customers/{customerId}/sites": {"get": op("List sites", "customers"),
                                                 "post": op("Create site", "customers", "SiteCreate", "201")},
            "/v1/customers/{customerId}/audit-events": {"get": op("Customer audit trail", "audit")},
            "/v1/projects/{projectId}/services": {"get": op("List services", "customers"),
                                                  "post": op("Create service", "customers", "ServiceCreate", "201")},
            "/v1/sites/{siteId}/bastions": {"get": op("List shared Bastions of site", "bastions"),
                                            "post": op("Create shared Bastion (no NIC/VLAN)", "bastions", "BastionCreate", "201")},
            "/v1/bastions/{bastionId}": {"get": op("Get Bastion with referencing clusters", "bastions"),
                                         "patch": op("Update name/host_fqdn/nfs_export/nfs_validation (no NIC/VLAN)", "bastions", "BastionPatch")},
            "/v1/services/{serviceId}/clusters": {"get": op("List clusters", "clusters"),
                                                  "post": op("Create cluster", "clusters", "ClusterCreate", "201")},
            "/v1/clusters/{clusterId}": {"get": op("Get cluster", "clusters"),
                                         "patch": op("Update bastion_id/context/engine", "clusters", "ClusterPatch")},
            "/v1/clusters/{clusterId}/draft": {
                "get": op("Latest (or ?revision=N) planned draft; ETag = revision", "drafts"),
                "put": op("Save new revision (If-Match or base_revision; 409 on conflict)", "drafts", "DraftSave", "201"),
                "post": op("Alias of PUT", "drafts", "DraftSave", "201")},
            "/v1/clusters/{clusterId}/revisions": {"get": op("Planned/applied/observed revisions", "drafts")},
            "/v1/imports/mockup-v0.8": {"post": op("Upsert hierarchy from v0.8 mockup workspace", "imports", "MockupImport")},
            "/v1/build-plans": {"post": op("Validate confirmed draft -> PLAN_ONLY job", "build-plans", "BuildPlanCreate", "202")},
            "/v1/build-plans/{jobId}": {"get": op("Job state, blockers, required assets", "build-plans")},
            "/v1/build-plans/{jobId}/download": {"get": op("Download plan JSON (not installable)", "build-plans")},
            "/v1/assets": {"get": op("Offline asset sets in the asset store with SHA-256 verification", "bundles")},
            "/v1/builder": {"get": op("Builder status (enabled only with serve --builder on an internet host) and recent jobs", "builder")},
            "/v1/builder/jobs": {"post": op("Start asset build job {release, kube_version, arch, os[]} (admin)", "builder", None, "202")},
            "/v1/builder/jobs/{jobId}": {"get": op("Build job state and log tail", "builder")},
            "/v1/builder/jobs/{jobId}/cancel": {"post": op("Cancel running build job (admin)", "builder")},
            "/v1/clusters/{clusterId}/bundle-readiness": {"get": op("Installable bundle readiness checks (?mode=airgap|online)", "bundles")},
            "/v1/clusters/{clusterId}/bundles": {"get": op("Bundles generated for cluster", "bundles")},
            "/v1/bundles": {"get": op("All bundles the caller may see (every customer/cluster, newest first)", "bundles"), "post": op("Generate installable Kubespray bundle (409 BUNDLE_NOT_READY with failing checks; async=true → 202 BUILDING, poll GET for percent/stage)", "bundles", "BundleCreate", "201")},
            "/v1/bundles/{bundleId}": {"get": op("Bundle state, sha256, server path", "bundles")},
            "/v1/bundles/{bundleId}/download": {"get": op("Download bundle archive (tar / tar.gz)", "bundles")},
            "/v1/bundles/{bundleId}/readme": {"get": op("Installer manual (README.md) kept on the build site", "bundles")},
        },
        "components": {"schemas": {
            "CustomerCreate": {"type": "object", "required": ["code", "name"],
                               "properties": {"code": {"type": "string"}, "name": {"type": "string"}}},
            "ProjectCreate": {"type": "object", "required": ["name"],
                              "properties": {"name": {"type": "string"}, "code": {"type": "string"}, "build_year": {"type": "integer"}}},
            "SiteCreate": {"type": "object", "required": ["name"], "properties": {"name": {"type": "string"}, "zone": {"type": "string"}}},
            "ServiceCreate": {"type": "object", "required": ["name"], "properties": {"name": {"type": "string"}, "env": {"type": "string"}}},
            "BastionCreate": {"type": "object", "required": ["name"], "additionalProperties": False, "properties": {
                "name": {"type": "string"}, "host_fqdn": {"type": "string", "nullable": True}, "purpose": {"type": "string"},
                "nfs_validation": {"type": "boolean"}, "nfs_export": {"type": "string", "default": "/playcecloud/data/nfsshare"},
                "external_ref": {"type": "string"}}},
            "ClusterCreate": {"type": "object", "required": ["name", "site_id"], "properties": {
                "name": {"type": "string"}, "site_id": {"type": "string"}, "engine": {"enum": ["kubespray", "kubeadm", "capi"]},
                "context": {"type": "string"}, "bastion_id": {"type": "string", "nullable": True}}},
            "ClusterPatch": obj,
            "BastionPatch": obj,
            "PasswordChange": {"type": "object", "required": ["current_password", "new_password"],
                               "properties": {"username": {"type": "string", "description": "only when not logged in (expired password)"},
                                              "current_password": {"type": "string", "format": "password"},
                                              "new_password": {"type": "string", "format": "password", "minLength": 8}}},
            "Login": {"type": "object", "required": ["username", "password"],
                      "properties": {"username": {"type": "string"}, "password": {"type": "string", "format": "password"}}},
            "Grant": {"type": "object", "required": ["principal_id"], "properties": {
                "principal_id": {"type": "string"}, "role": {"enum": ["owner", "editor", "viewer", None]}}},
            "DraftSave": {"type": "object", "required": ["base_revision"], "properties": {
                "base_revision": {"type": "integer", "minimum": 0}, "confirmed": {"type": "boolean"},
                "wizard_step": {"type": "integer", "minimum": 1, "maximum": 12}, "design": obj,
                "format": {"enum": ["mockup-v0.8"]}, "mockup_spec": obj,
                "ui_state": {"type": "object", "properties": {"done": {"type": "array", "items": {"type": "integer"}}, "step": {"type": "integer"}}}}},
            "MockupImport": {"type": "object", "properties": {"customer": obj, "bastion": obj, "spec": obj, "cluster_id": {"type": "string"}}},
            "BundleCreate": {"type": "object", "properties": {
                "cluster_id": {"type": "string"}, "cluster_ids": {"type": "array", "items": {"type": "string"}},
                "spec_revision": {"type": "integer"}, "bastion_os": {"type": "string"}, "label": {"type": "string"},
                "mode": {"enum": ["airgap", "online"]}, "accept_unverified_release": {"type": "boolean"},
                "async": {"type": "boolean", "description": "build in the background; state BUILDING with percent/stage until READY/FAILED"}}},
            "BuildPlanCreate": {"type": "object", "required": ["cluster_id"], "properties": {
                "cluster_id": {"type": "string"}, "spec_revision": {"type": "integer"},
                "operation": {"enum": ["install"]}, "bundle_mode": {"enum": ["selected", "full"]},
                "dry_run": {"enum": [True]}}},
        }},
    }


class ApiHandler(BaseHTTPRequestHandler):
    server_version = "SuperBuildTigerDev/" + __version__
    store: Store
    provider: ProviderFn
    auth: PasswordFileAuth | None = None
    releases: dict

    def log_message(self, fmt, *args):  # keep request bodies/IPs out of logs; method+path only
        if getattr(self.server, "quiet", False):
            return
        super().log_message(fmt, *args)

    # ------------------------------------------------------------ plumbing
    def _send(self, status: int, payload, headers: dict | None = None, raw: bytes | None = None,
              content_type: str = "application/json; charset=utf-8"):
        body = raw if raw is not None else json.dumps(payload, ensure_ascii=False, indent=2).encode("utf-8")
        self.send_response(status)
        self.send_header("Content-Type", content_type)
        self.send_header("Content-Length", str(len(body)))
        self.send_header("Cache-Control", "no-store")
        self.send_header("X-Content-Type-Options", "nosniff")
        self.send_header("X-Frame-Options", "DENY")
        self.send_header("Referrer-Policy", "no-referrer")
        for k, v in (headers or {}).items():
            self.send_header(k, v)
        self.end_headers()
        if self.command != "HEAD":
            self.wfile.write(body)

    def _host_ok(self) -> bool:
        host = (self.headers.get("Host") or "").strip()
        m = re.match(r"^\[?([^\]]+?)\]?(?::(\d+))?$", host)
        return bool(m) and m.group(1) in LOOPBACK_HOSTS

    def _origin_ok(self) -> bool:
        origin = self.headers.get("Origin")
        if origin is None:
            return True
        o = urlsplit(origin)
        return o.scheme == "http" and o.hostname in LOOPBACK_HOSTS and (o.port or 80) == self.server.server_address[1]

    def _json_body(self):
        ctype = (self.headers.get("Content-Type") or "").split(";")[0].strip().lower()
        if ctype != "application/json":
            raise ApiError("Content-Type must be application/json", code="UNSUPPORTED_MEDIA_TYPE")
        length = int(self.headers.get("Content-Length") or 0)
        if length > MAX_BODY:
            raise ApiError("request body too large", code="BODY_TOO_LARGE")
        raw = self.rfile.read(length) if length else b"{}"
        try:
            return json.loads(raw.decode("utf-8"))
        except (UnicodeDecodeError, json.JSONDecodeError):
            raise ApiError("invalid JSON body", code="INVALID_JSON")

    def _dispatch(self, method: str):
        try:
            if not self._host_ok():
                return self._send(421, {"error": "MISDIRECTED", "message": "loopback Host header required"})
            if method in ("POST", "PUT", "PATCH", "DELETE") and not self._origin_ok():
                return self._send(403, {"error": "FOREIGN_ORIGIN", "message": "cross-origin writes are refused"})
            url = urlsplit(self.path)
            path = url.path.rstrip("/") or "/"
            self.query = parse_qs(url.query)
            if method in ("GET", "HEAD") and not path.startswith("/v1/") and path not in ("/healthz", "/openapi.json"):
                return self._static(path)
            for m, rx, name, public in ROUTES:
                mm = rx.match(path)
                if mm and m == method:
                    principal = self.provider(self.headers)
                    if principal is None and not public:
                        raise Unauthorized("login required")
                    body = self._json_body() if method in ("POST", "PUT", "PATCH") else None
                    return getattr(self, name)(principal, body, *mm.groups())
            if any(rx.match(path) for _, rx, _, _ in ROUTES):
                return self._send(405, {"error": "METHOD_NOT_ALLOWED", "message": method})
            raise NotFound("route not found")
        except ApiError as exc:
            status = exc.status if exc.code not in ("UNSUPPORTED_MEDIA_TYPE", "BODY_TOO_LARGE") else (415 if exc.code == "UNSUPPORTED_MEDIA_TYPE" else 413)
            return self._send(status, exc.as_dict())
        except Exception as exc:  # pragma: no cover - defensive
            self.log_error("internal error: %s", type(exc).__name__)
            return self._send(500, {"error": "INTERNAL", "message": "internal error"})

    def do_GET(self): self._dispatch("GET")
    def do_HEAD(self): self._dispatch("HEAD")
    def do_POST(self): self._dispatch("POST")
    def do_PUT(self): self._dispatch("PUT")
    def do_PATCH(self): self._dispatch("PATCH")
    def do_DELETE(self): self._dispatch("DELETE")

    def _static(self, path: str):
        if path == "/":
            return self._send(302, {}, headers={"Location": "/" + MOCKUP_FILE}, raw=b"")
        name = path.lstrip("/")
        if name.startswith("mockups/"):
            name = name[len("mockups/"):]
        target = (MOCKUP_DIR / name).resolve()
        if MOCKUP_DIR.resolve() not in target.parents or not target.is_file() or target.suffix not in (".html", ".png"):
            return self._send(404, {"error": "NOT_FOUND", "message": "static file not found"})
        ctype = "text/html; charset=utf-8" if target.suffix == ".html" else "image/png"
        return self._send(200, None, raw=target.read_bytes(), content_type=ctype)

    # ------------------------------------------------------------- routes
    @route("GET", r"/healthz", public=True)
    def healthz(self, p, body):
        return self._send(200, {
            "status": "ok", "service": "superbuildtiger-local-api", "version": __version__,
            "mode": "PLAN_AND_BUNDLE", "bind": "loopback-only",
            "auth": "password-file" if self.auth else "injected-provider",
            "authenticated": p is not None,
            "live_operations": "disabled on this server (bundles are executed by the operator at the site)",
        })

    @route("POST", r"/v1/auth/login", public=True)
    def login(self, p, body):
        if self.auth is None:
            raise ApiError("password login not configured", code="AUTH_NOT_CONFIGURED")
        username = body.get("username") if isinstance(body, dict) else None
        uname = username if isinstance(username, str) and len(username) <= 64 else "invalid"
        try:
            token, principal = self.auth.login(username, body.get("password") if isinstance(body, dict) else None)
        except AuthError as exc:
            self.store.audit_anonymous(uname, "login", exc.code)
            return self._send(exc.status, {"error": exc.code, "message": exc.message})
        self.store.audit_anonymous(principal.id, "login", "ok")
        return self._send(200, {"principal": principal.id, "role": principal.role,
                                "can_create_customers": principal.can_create_customers},
                          headers={"Set-Cookie": self.auth.cookie_header(token)})

    @route("POST", r"/v1/auth/logout", public=True)
    def logout(self, p, body):
        if self.auth:
            self.auth.logout(self.auth.token_from(self.headers))
            if p is not None:
                self.store.audit_anonymous(p.id, "logout", "ok")
        return self._send(200, {"logged_out": True},
                          headers={"Set-Cookie": PasswordFileAuth.clear_cookie_header()})

    @route("POST", r"/v1/auth/password", public=True)
    def change_password(self, p, body):
        """Logged-in user changes their own password; with an expired password (login refused) the username is sent."""
        if self.auth is None:
            raise ApiError("password login not configured", code="AUTH_NOT_CONFIGURED")
        body = body if isinstance(body, dict) else {}
        username = p.id if p is not None else body.get("username")
        uname = username if isinstance(username, str) and len(username) <= 64 else "invalid"
        try:
            self.auth.change_password(username, body.get("current_password"), body.get("new_password"),
                                      keep_token=self.auth.token_from(self.headers) if p is not None else None)
        except AuthError as exc:
            self.store.audit_anonymous(uname, "password_change", exc.code)
            return self._send(exc.status, {"error": exc.code, "message": exc.message})
        except PolicyError as exc:
            self.store.audit_anonymous(uname, "password_change", "POLICY")
            return self._send(400, {"error": "PASSWORD_POLICY", "message": "; ".join(exc.problems), "problems": exc.problems})
        self.store.audit_anonymous(uname, "password_change", "ok")
        return self._send(200, {"changed": True, "principal": uname})

    @route("GET", r"/v1/auth/session")
    def session(self, p, body):
        pol = self.auth.policy if self.auth else {}
        return self._send(200, {"principal": p.id, "role": p.role, "can_create_customers": p.can_create_customers,
                                "authenticated_by": p.authenticated_by,
                                "session_idle_minutes": pol.get("session_idle_minutes"),
                                "session_max_hours": pol.get("session_max_hours"),
                                "password_policy": {k: pol.get(k) for k in ("min_length", "min_character_classes", "history", "max_age_days")}})

    @route("GET", r"/v1/customers/([A-Za-z0-9-]+)/grants")
    def list_grants(self, p, body, cid):
        return self._send(200, {"items": self.store.list_grants(p, cid)})

    @route("POST", r"/v1/customers/([A-Za-z0-9-]+)/grants")
    def set_grant(self, p, body, cid):
        return self._send(200, self.store.set_grant(p, cid, body))

    @route("PATCH", r"/v1/bastions/([A-Za-z0-9-]+)")
    def patch_bastion(self, p, body, bid):
        return self._send(200, self.store.update_bastion(p, bid, body))

    @route("GET", r"/v1/workspace/mockup-v0\.8")
    def workspace(self, p, body):
        return self._send(200, self.store.workspace_mockup(p))

    @route("GET", r"/v1/catalog/engine-releases/([a-z0-9-]+)")
    def engine_releases(self, p, body, engine):
        cat = self.releases.get(engine)
        if cat is None:
            raise NotFound("no release catalog for engine")
        out = cat.as_dict()
        if engine == "kubespray":
            # OS choices follow each release's own README (recorded when the builder fetched it); local asset sets
            # tell the UI which Kubernetes versions are already packaged for air-gap.
            from .osinfo import supported_os_for_release
            root = getattr(self.store.assets, "root", None)
            default = (cat.data.get("supported_os_default") or {}).get("items") or []
            have: dict[str, set] = {}
            for s in (self.store.assets.list_sets(verify=False) if root else []):
                if s.engine == "kubespray":
                    have.setdefault(s.release, set()).add(s.kubernetes_version)
            for line in out["lines"]:
                local = supported_os_for_release(root, line["tag"])
                line["supported_os"] = local or default
                line["supported_os_source"] = "release README (asset store)" if local else "catalog default"
                line["asset_kubernetes_versions"] = sorted(have.get(line["tag"], ()))
        return self._send(200, out)

    @route("GET", r"/openapi.json", public=True)
    def openapi(self, p, body):
        return self._send(200, openapi_document())

    @route("GET", r"/v1/customers")
    def list_customers(self, p, body):
        return self._send(200, {"items": self.store.list_customers(p)})

    @route("POST", r"/v1/customers")
    def create_customer(self, p, body):
        return self._send(201, self.store.create_customer(p, body))

    @route("GET", r"/v1/customers/([A-Za-z0-9-]+)")
    def get_customer(self, p, body, cid):
        return self._send(200, self.store.get_customer(p, cid))

    @route("GET", r"/v1/customers/([A-Za-z0-9-]+)/projects")
    def list_projects(self, p, body, cid):
        return self._send(200, {"items": self.store.list_projects(p, cid)})

    @route("POST", r"/v1/customers/([A-Za-z0-9-]+)/projects")
    def create_project(self, p, body, cid):
        return self._send(201, self.store.create_project(p, cid, body))

    @route("GET", r"/v1/customers/([A-Za-z0-9-]+)/sites")
    def list_sites(self, p, body, cid):
        return self._send(200, {"items": self.store.list_sites(p, cid)})

    @route("POST", r"/v1/customers/([A-Za-z0-9-]+)/sites")
    def create_site(self, p, body, cid):
        return self._send(201, self.store.create_site(p, cid, body))

    @route("GET", r"/v1/customers/([A-Za-z0-9-]+)/audit-events")
    def list_audit(self, p, body, cid):
        return self._send(200, {"items": self.store.list_audit(p, cid)})

    @route("GET", r"/v1/projects/([A-Za-z0-9-]+)/services")
    def list_services(self, p, body, pid):
        return self._send(200, {"items": self.store.list_services(p, pid)})

    @route("POST", r"/v1/projects/([A-Za-z0-9-]+)/services")
    def create_service(self, p, body, pid):
        return self._send(201, self.store.create_service(p, pid, body))

    @route("GET", r"/v1/sites/([A-Za-z0-9-]+)/bastions")
    def list_bastions(self, p, body, sid):
        return self._send(200, {"items": self.store.list_bastions(p, sid)})

    @route("POST", r"/v1/sites/([A-Za-z0-9-]+)/bastions")
    def create_bastion(self, p, body, sid):
        return self._send(201, self.store.create_bastion(p, sid, body))

    @route("GET", r"/v1/bastions/([A-Za-z0-9-]+)")
    def get_bastion(self, p, body, bid):
        return self._send(200, self.store.get_bastion(p, bid))

    @route("GET", r"/v1/services/([A-Za-z0-9-]+)/clusters")
    def list_clusters(self, p, body, sid):
        return self._send(200, {"items": self.store.list_clusters(p, sid)})

    @route("POST", r"/v1/services/([A-Za-z0-9-]+)/clusters")
    def create_cluster(self, p, body, sid):
        return self._send(201, self.store.create_cluster(p, sid, body))

    @route("GET", r"/v1/clusters/([A-Za-z0-9-]+)")
    def get_cluster(self, p, body, cid):
        return self._send(200, self.store.get_cluster(p, cid))

    @route("PATCH", r"/v1/clusters/([A-Za-z0-9-]+)")
    def patch_cluster(self, p, body, cid):
        return self._send(200, self.store.update_cluster(p, cid, body))

    @route("GET", r"/v1/clusters/([A-Za-z0-9-]+)/draft")
    def get_draft(self, p, body, cid):
        rev = self.query.get("revision", [None])[0]
        if rev is not None and not rev.isdigit():
            raise Invalid("revision must be integer")
        d = self.store.get_draft(p, cid, int(rev) if rev else None)
        return self._send(200, d, headers={"ETag": d["etag"]})

    def _save_draft(self, p, body, cid):
        if not isinstance(body, dict):
            raise Invalid("body must be object")
        im = self.headers.get("If-Match")
        if im is not None and "base_revision" not in body:
            v = im.strip().removeprefix("W/").strip('"')
            if not v.isdigit():
                raise Invalid("If-Match must be a revision ETag such as \"3\"")
            body = {**body, "base_revision": int(v)}
        d = self.store.save_draft(p, cid, body)
        return self._send(201, d, headers={"ETag": d["etag"]})

    @route("PUT", r"/v1/clusters/([A-Za-z0-9-]+)/draft")
    def put_draft(self, p, body, cid):
        return self._save_draft(p, body, cid)

    @route("POST", r"/v1/clusters/([A-Za-z0-9-]+)/draft")
    def post_draft(self, p, body, cid):
        return self._save_draft(p, body, cid)

    @route("GET", r"/v1/clusters/([A-Za-z0-9-]+)/revisions")
    def revisions(self, p, body, cid):
        return self._send(200, self.store.list_revisions(p, cid))

    @route("POST", r"/v1/imports/mockup-v0\.8")
    def import_mockup(self, p, body):
        return self._send(200, self.store.import_mockup(p, body))

    @route("POST", r"/v1/build-plans")
    def create_build_plan(self, p, body):
        job = self.store.create_build_plan(p, body)
        return self._send(202, job, headers={"Location": job["links"]["self"]})

    @route("GET", r"/v1/build-plans/([A-Za-z0-9-]+)")
    def get_build_plan(self, p, body, jid):
        return self._send(200, self.store.get_build_plan(p, jid))

    @route("GET", r"/v1/build-plans/([A-Za-z0-9-]+)/download")
    def download_build_plan(self, p, body, jid):
        d = self.store.download_build_plan(p, jid)
        raw = (json.dumps(d, ensure_ascii=False, indent=2, sort_keys=True) + "\n").encode("utf-8")
        return self._send(200, None, raw=raw, headers={
            "Content-Disposition": f'attachment; filename="playce-build-plan-{jid}-PLAN-ONLY.json"'})

    # ------------------------------------------------------- installer bundles (ADR 0006)
    def _send_file(self, path: Path, filename: str, ctype: str):
        size = path.stat().st_size
        self.send_response(200)
        self.send_header("Content-Type", ctype)
        self.send_header("Content-Length", str(size))
        self.send_header("Content-Disposition", f'attachment; filename="{filename}"')
        self.send_header("Cache-Control", "no-store")
        self.send_header("X-Content-Type-Options", "nosniff")
        self.end_headers()
        if self.command == "HEAD":
            return
        with open(path, "rb") as f:
            while chunk := f.read(1024 * 1024):
                self.wfile.write(chunk)

    # ------------------------------------------------------- builder (internet build host, ADR 0007)
    @route("GET", r"/v1/builder")
    def builder_info(self, p, body):
        return self._send(200, self.builder.info())

    @route("POST", r"/v1/builder/jobs")
    def builder_start(self, p, body):
        if not p.is_admin:
            raise _forbidden("builder jobs require the admin role")
        try:
            j = self.builder.start(p.id, body if isinstance(body, dict) else {})
        except PermissionError as exc:
            raise Invalid(str(exc), code="BUILDER_DISABLED")
        except ValueError as exc:
            raise Invalid(str(exc))
        except RuntimeError as exc:
            from .store import Conflict
            raise Conflict(str(exc), code="BUILDER_BUSY")
        self.store.audit_anonymous(p.id, "builder_start", j["job_id"])
        return self._send(202, j, headers={"Location": f"/v1/builder/jobs/{j['job_id']}"})

    @route("GET", r"/v1/builder/jobs/([A-Za-z0-9-]+)")
    def builder_job(self, p, body, jid):
        j = self.builder.get(jid)
        if j is None:
            raise NotFound("build job not found")
        return self._send(200, j)

    @route("POST", r"/v1/builder/jobs/([A-Za-z0-9-]+)/cancel")
    def builder_cancel(self, p, body, jid):
        if not p.is_admin:
            raise _forbidden("builder jobs require the admin role")
        if self.builder.get(jid) is None:
            raise NotFound("build job not found")
        return self._send(200, {"cancel_requested": self.builder.cancel(jid)})

    @route("GET", r"/v1/assets")
    def list_assets(self, p, body):
        return self._send(200, self.store.list_assets(p))

    @route("GET", r"/v1/clusters/([A-Za-z0-9-]+)/bundle-readiness")
    def bundle_readiness(self, p, body, cid):
        rev = self.query.get("revision", [None])[0]
        if rev is not None and not rev.isdigit():
            raise Invalid("revision must be integer")
        mode = self.query.get("mode", [None])[0]
        return self._send(200, self.store.bundle_readiness(p, cid, int(rev) if rev else None, mode))

    @route("GET", r"/v1/clusters/([A-Za-z0-9-]+)/bundles")
    def list_bundles(self, p, body, cid):
        return self._send(200, {"items": self.store.list_bundles(p, cid)})

    @route("GET", r"/v1/bundles")
    def list_all_bundles(self, p, body):
        return self._send(200, {"items": self.store.list_all_bundles(p)})

    @route("POST", r"/v1/bundles")
    def create_bundle(self, p, body):
        b = self.store.create_bundle(p, body)
        status = {"READY": 201, "BUILDING": 202}.get(b["state"], 500)
        return self._send(status, b, headers={"Location": b["links"]["self"]})

    @route("GET", r"/v1/bundles/([A-Za-z0-9-]+)")
    def get_bundle(self, p, body, bid):
        return self._send(200, self.store.get_bundle(p, bid))

    @route("GET", r"/v1/bundles/([A-Za-z0-9-]+)/readme")
    def bundle_readme(self, p, body, bid):
        text, name = self.store.bundle_readme(p, bid)
        disp = "attachment" if self.query.get("download") == ["1"] else "inline"
        return self._send(200, None, raw=text.encode("utf-8"), content_type="text/markdown; charset=utf-8",
                          headers={"Content-Disposition": f'{disp}; filename="{name}"'})

    @route("GET", r"/v1/bundles/([A-Za-z0-9-]+)/download")
    def download_bundle(self, p, body, bid):
        path, filename = self.store.bundle_file(p, bid)
        ctype = "application/gzip" if filename.endswith(".gz") else "application/x-tar"
        return self._send_file(path, filename, ctype)


def make_server(store: Store, host: str = "127.0.0.1", port: int = 8765,
                provider: ProviderFn | None = None, auth: PasswordFileAuth | None = None,
                quiet: bool = False, builder=None) -> ThreadingHTTPServer:
    if host not in LOOPBACK_HOSTS:
        raise SystemExit("Refusing non-loopback bind: plain HTTP (no TLS) — use an SSH tunnel.")
    provider = provider or auth
    if provider is None:
        raise SystemExit("No authentication provider configured (users file required).")
    handler = type("BoundApiHandler", (ApiHandler,), {"store": store, "provider": staticmethod(provider),
                                                     "auth": auth, "releases": store.releases,
                                                     "builder": builder or BuilderService(store.assets.root or "var/assets", "out/build-logs", False)})
    server = ThreadingHTTPServer((host, port), handler)
    server.quiet = quiet
    server.daemon_threads = True
    return server


def serve(db_path: str, users_file: str, host: str = "127.0.0.1", port: int = 8765,
          assets_dir: str = "var/assets", bundles_dir: str = "out/bundles", builder: bool = False) -> None:
    from .auth import UsersFile
    from .db import connect
    if host not in LOOPBACK_HOSTS:
        raise SystemExit("Refusing non-loopback bind: plain HTTP (no TLS) — use an SSH tunnel.")
    users = UsersFile(users_file)
    try:
        auth = PasswordFileAuth(users)
    except FileNotFoundError:
        raise SystemExit(f"Users file not found: {users_file}\n"
                         f"Create the first account yourself (interactive password prompt):\n"
                         f"  PYTHONPATH=src python3 -m superbuildtiger.cli user add <username> --role admin --users-file {users_file}")
    except (PermissionError, ValueError) as exc:
        raise SystemExit(str(exc))
    if not users.load()["users"]:
        raise SystemExit(f"{users_file} has no users; run `superbuildtiger user add` first")
    from .assets import AssetStore
    store = Store(connect(db_path), assets=AssetStore(assets_dir), bundles_dir=bundles_dir)
    server = make_server(store, host, port, auth=auth,
                         builder=BuilderService(assets_dir, Path(bundles_dir).parent / "build-logs", enabled=builder))
    real_port = server.server_address[1]
    print(f"SuperBuildTiger local API (plan + installable bundles; never executes installs): http://{host}:{real_port}/healthz", flush=True)
    print(f"Installer Builder UI: http://{host}:{real_port}/{MOCKUP_FILE}", flush=True)
    print(f"Database: {db_path} (planning metadata only; no secrets; NOT encrypted)", flush=True)
    print(f"Login: password file {users_file}", flush=True)
    print(f"Offline assets: {assets_dir} · Bundles: {bundles_dir} · Builder (internet downloads): {'ENABLED' if builder else 'disabled'}", flush=True)
    try:
        server.serve_forever()
    except KeyboardInterrupt:
        pass
    finally:
        server.server_close()
