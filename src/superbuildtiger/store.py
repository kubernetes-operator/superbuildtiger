"""Customer-scoped repository + service layer (Sprint 01).

Every public method takes an explicit `Principal`. Authorization is evaluated here on
the server against `principal_grants`; nothing trusts a client-provided customer_id.
Inaccessible resources raise `NotFound` (no cross-customer enumeration).
"""
from __future__ import annotations

import hashlib
import json
import sqlite3
import threading
import uuid
from datetime import datetime, timezone
from ipaddress import ip_interface, ip_network

from .auth import Principal
from .capabilities import SUPPORTED, UNSUPPORTED, CapabilityCatalog
from .importers import MOCKUP_FORMAT, find_secret_like_keys, from_mockup_v08
from .planner import README_TEXT, make_plan, stable_json
from .releases import EngineReleaseCatalog
from .assets import AssetStore
from . import bundle as bundle_mod
from pathlib import Path
from .validation import ALLOWED_ENGINES, ALLOWED_VLAN, validate

PLAN_ONLY_STATE = "PLAN_ONLY_NOT_READY_FOR_INSTALL"
BASTION_NFS_LABEL = "Bastion NFS (검증 전용)"
DEFAULT_NFS_EXPORT = "/playcecloud/data/nfsshare"
PERFORMANCE_NOTE = "기본 예시이며 실제 장비 성능에 맞춰 튜닝됩니다"
GRANT_ROLES = ("owner", "editor", "viewer")
WRITE_ROLES = ("owner", "editor")
FORBIDDEN_BASTION_FIELDS = {"nics", "nic", "interfaces", "vlan", "vlan_id", "vlans", "bond", "network_attachments"}


class ApiError(Exception):
    status = 400
    code = "BAD_REQUEST"

    def __init__(self, message: str, *, code: str | None = None, details=None):
        super().__init__(message)
        self.message = message
        if code:
            self.code = code
        self.details = details

    def as_dict(self) -> dict:
        d = {"error": self.code, "message": self.message}
        if self.details is not None:
            d["details"] = self.details
        return d


class NotFound(ApiError):
    status = 404
    code = "NOT_FOUND"


class Forbidden(ApiError):
    status = 403
    code = "FORBIDDEN"


class Conflict(ApiError):
    status = 409
    code = "CONFLICT"


class Invalid(ApiError):
    status = 422
    code = "VALIDATION_FAILED"


def _now() -> str:
    return datetime.now(timezone.utc).isoformat(timespec="seconds")


def _new_id(prefix: str) -> str:
    return f"{prefix}-{uuid.uuid4().hex[:12].upper()}"


def _req_str(data: dict, key: str, errors: list[str], max_len: int = 200) -> str:
    v = data.get(key)
    if not isinstance(v, str) or not v.strip():
        errors.append(f"{key}: required non-empty string")
        return ""
    if len(v) > max_len:
        errors.append(f"{key}: longer than {max_len} characters")
    return v.strip()


def _opt_str(data: dict, key: str, errors: list[str], max_len: int = 255):
    v = data.get(key)
    if v is None or (isinstance(v, str) and not v.strip()):
        return None
    if not isinstance(v, str):
        errors.append(f"{key}: must be string")
        return None
    if len(v) > max_len:
        errors.append(f"{key}: longer than {max_len} characters")
    return v.strip()


def _row(r: sqlite3.Row | None) -> dict | None:
    return dict(r) if r is not None else None


class Store:
    def __init__(self, conn: sqlite3.Connection, catalog: CapabilityCatalog | None = None,
                 releases: dict[str, EngineReleaseCatalog] | None = None,
                 assets: AssetStore | None = None, bundles_dir: str | Path | None = None):
        self.conn = conn
        self.assets = assets or AssetStore(None)
        self.bundles_dir = Path(bundles_dir) if bundles_dir else None
        self.catalog = catalog or CapabilityCatalog.load()
        if releases is None:
            ks = EngineReleaseCatalog.load("kubespray")
            releases = {"kubespray": ks} if ks else {}
        self.releases = releases
        self._lock = threading.RLock()
        self._jobs_lock = threading.Lock()
        self._bundle_jobs: dict[str, dict] = {}   # background bundle builds (in memory; DB row on completion)

    # ------------------------------------------------------------------ infra
    def _tx(self):
        store = self

        class _Tx:
            def __enter__(self_inner):
                store._lock.acquire()
                store.conn.execute("BEGIN IMMEDIATE")
                return store.conn

            def __exit__(self_inner, exc_type, exc, tb):
                try:
                    store.conn.execute("ROLLBACK" if exc_type else "COMMIT")
                finally:
                    store._lock.release()
                return False

        return _Tx()

    def _q(self, sql: str, args=()) -> list[sqlite3.Row]:
        with self._lock:
            return self.conn.execute(sql, args).fetchall()

    def _q1(self, sql: str, args=()) -> sqlite3.Row | None:
        with self._lock:
            return self.conn.execute(sql, args).fetchone()

    def audit(self, p: Principal, action: str, kind: str, target_id, outcome: str = "ok",
              customer_id: str | None = None, detail=None, conn=None) -> None:
        c = conn or self.conn
        with self._lock:
            c.execute(
                "INSERT INTO audit_events(at, principal_id, customer_id, action, target_kind, target_id, outcome, detail_json) VALUES (?,?,?,?,?,?,?,?)",
                (_now(), p.id, customer_id, action, kind, target_id, outcome,
                 json.dumps(detail, ensure_ascii=False) if detail is not None else None),
            )

    def audit_anonymous(self, actor: str, action: str, outcome: str) -> None:
        """Auth events (login/logout). Never records passwords."""
        with self._lock:
            self.conn.execute(
                "INSERT INTO audit_events(at, principal_id, customer_id, action, target_kind, target_id, outcome, detail_json) VALUES (?,?,?,?,?,?,?,NULL)",
                (_now(), str(actor)[:64], None, action, "session", None, outcome))

    # ---------------------------------------------------------- authorization
    def _grant_role(self, p: Principal, customer_id: str) -> str | None:
        """'admin' for tenant admins, else the per-customer grant role, else None."""
        if p.is_admin:
            r = self._q1("SELECT 1 FROM customers WHERE id=? AND tenant_id=?", (customer_id, p.tenant_id))
            return "admin" if r else None
        r = self._q1(
            "SELECT g.role FROM principal_grants g JOIN customers c ON c.id=g.customer_id WHERE g.principal_id=? AND g.customer_id=? AND c.tenant_id=?",
            (p.id, customer_id, p.tenant_id),
        )
        return r[0] if r else None

    def _granted(self, p: Principal, customer_id: str) -> bool:
        return self._grant_role(p, customer_id) is not None

    def _check_write(self, p: Principal, customer_id: str, label: str, rid) -> None:
        role = self._grant_role(p, customer_id)
        if role not in ("admin", *WRITE_ROLES):
            self.audit(p, "write", label, str(rid), "denied", customer_id, {"role": role})
            raise Forbidden("read-only access to this customer", code="READ_ONLY")

    def _require_customer(self, p: Principal, customer_id: str, write: bool = False) -> dict:
        if not isinstance(customer_id, str) or not self._granted(p, customer_id):
            self.audit(p, "access", "customer", str(customer_id), "denied", None)
            raise NotFound("customer not found")
        if write:
            self._check_write(p, customer_id, "customer", customer_id)
        return _row(self._q1("SELECT * FROM customers WHERE id=?", (customer_id,)))

    def _scoped(self, p: Principal, table: str, rid: str, label: str, write: bool = False) -> dict:
        r = _row(self._q1(f"SELECT * FROM {table} WHERE id=?", (rid,)))
        if r is None or not self._granted(p, r["customer_id"]):
            if r is not None:
                self.audit(p, "access", label, rid, "denied", None)
            raise NotFound(f"{label} not found")
        if write:
            self._check_write(p, r["customer_id"], label, rid)
        return r

    # --------------------------------------------------------------- customers
    def create_customer(self, p: Principal, data: dict) -> dict:
        if not p.can_create_customers:
            raise Forbidden("principal may not create customers")
        errors: list[str] = []
        code = _req_str(data, "code", errors, 64)
        name = _req_str(data, "name", errors)
        if errors:
            raise Invalid("invalid customer", details=errors)
        if self._q1("SELECT 1 FROM customers WHERE tenant_id=? AND code=?", (p.tenant_id, code)):
            raise Conflict("customer code already exists in tenant", code="CUSTOMER_CODE_EXISTS")
        cid = _new_id("CUS")
        with self._tx() as c:
            c.execute("INSERT INTO customers(id, tenant_id, code, name, status, created_at) VALUES (?,?,?,?,?,?)",
                      (cid, p.tenant_id, code, name, "active", _now()))
            c.execute("INSERT INTO principal_grants(principal_id, customer_id, role, created_at) VALUES (?,?,?,?)",
                      (p.id, cid, "owner", _now()))
            self.audit(p, "create", "customer", cid, customer_id=cid, conn=c)
        return self.get_customer(p, cid)

    def list_customers(self, p: Principal) -> list[dict]:
        if p.is_admin:
            rows = self._q("SELECT c.*, 'admin' AS access_role FROM customers c WHERE c.tenant_id=? ORDER BY c.code", (p.tenant_id,))
        else:
            rows = self._q(
                "SELECT c.*, g.role AS access_role FROM customers c JOIN principal_grants g ON g.customer_id=c.id WHERE g.principal_id=? AND c.tenant_id=? ORDER BY c.code",
                (p.id, p.tenant_id),
            )
        return [dict(r) for r in rows]

    def list_grants(self, p: Principal, customer_id: str) -> list[dict]:
        self._require_customer(p, customer_id)
        return [dict(r) for r in self._q("SELECT principal_id, role, created_at FROM principal_grants WHERE customer_id=? ORDER BY principal_id", (customer_id,))]

    def set_grant(self, p: Principal, customer_id: str, data: dict) -> dict:
        self._require_customer(p, customer_id)
        if self._grant_role(p, customer_id) not in ("admin", "owner"):
            raise Forbidden("only owner or admin may manage access", code="NOT_OWNER")
        pid, role = data.get("principal_id"), data.get("role")
        if not isinstance(pid, str) or not pid.strip() or role not in (*GRANT_ROLES, None):
            raise Invalid("principal_id required; role one of owner/editor/viewer (null removes)")
        with self._tx() as c:
            if role is None:
                owners = c.execute("SELECT COUNT(*) FROM principal_grants WHERE customer_id=? AND role='owner' AND principal_id<>?", (customer_id, pid)).fetchone()[0]
                target = c.execute("SELECT role FROM principal_grants WHERE customer_id=? AND principal_id=?", (customer_id, pid)).fetchone()
                if owners == 0 and target is not None and target[0] == "owner":
                    raise Conflict("cannot remove the last owner", code="LAST_OWNER")
                c.execute("DELETE FROM principal_grants WHERE customer_id=? AND principal_id=?", (customer_id, pid))
            else:
                c.execute("INSERT INTO principal_grants(principal_id, customer_id, role, created_at) VALUES (?,?,?,?) "
                          "ON CONFLICT(principal_id, customer_id) DO UPDATE SET role=excluded.role", (pid, customer_id, role, _now()))
            self.audit(p, "grant", "customer", customer_id, customer_id=customer_id, conn=c, detail={"principal_id": pid, "role": role})
        return {"items": self.list_grants(p, customer_id)}

    def get_customer(self, p: Principal, customer_id: str) -> dict:
        c = self._require_customer(p, customer_id)
        c["counts"] = {
            t: self._q1(f"SELECT COUNT(*) FROM {t} WHERE customer_id=?", (customer_id,))[0]
            for t in ("projects", "sites", "services", "bastions", "clusters")
        }
        return c

    # ------------------------------------------------------- project/site/svc
    def create_project(self, p: Principal, customer_id: str, data: dict) -> dict:
        self._require_customer(p, customer_id, write=True)
        errors: list[str] = []
        name = _req_str(data, "name", errors)
        code = _opt_str(data, "code", errors, 64)
        year = data.get("build_year")
        if year is not None and (not isinstance(year, int) or not 1990 <= year <= 2200):
            errors.append("build_year: integer year expected")
        if errors:
            raise Invalid("invalid project", details=errors)
        if code and self._q1("SELECT 1 FROM projects WHERE customer_id=? AND code=?", (customer_id, code)):
            raise Conflict("project code already exists for customer", code="PROJECT_CODE_EXISTS")
        pid = _new_id("PRJ")
        with self._tx() as c:
            c.execute("INSERT INTO projects(id, customer_id, code, name, build_year, created_at) VALUES (?,?,?,?,?,?)",
                      (pid, customer_id, code, name, year, _now()))
            self.audit(p, "create", "project", pid, customer_id=customer_id, conn=c)
        return _row(self._q1("SELECT * FROM projects WHERE id=?", (pid,)))

    def list_projects(self, p: Principal, customer_id: str) -> list[dict]:
        self._require_customer(p, customer_id)
        return [dict(r) for r in self._q("SELECT * FROM projects WHERE customer_id=? ORDER BY created_at, id", (customer_id,))]

    def create_site(self, p: Principal, customer_id: str, data: dict) -> dict:
        self._require_customer(p, customer_id, write=True)
        errors: list[str] = []
        name = _req_str(data, "name", errors)
        zone = _opt_str(data, "zone", errors)
        if errors:
            raise Invalid("invalid site", details=errors)
        if self._q1("SELECT 1 FROM sites WHERE customer_id=? AND name=?", (customer_id, name)):
            raise Conflict("site name already exists for customer", code="SITE_EXISTS")
        sid = _new_id("SITE")
        with self._tx() as c:
            c.execute("INSERT INTO sites(id, customer_id, name, zone, created_at) VALUES (?,?,?,?,?)",
                      (sid, customer_id, name, zone, _now()))
            self.audit(p, "create", "site", sid, customer_id=customer_id, conn=c)
        return _row(self._q1("SELECT * FROM sites WHERE id=?", (sid,)))

    def list_sites(self, p: Principal, customer_id: str) -> list[dict]:
        self._require_customer(p, customer_id)
        return [dict(r) for r in self._q("SELECT * FROM sites WHERE customer_id=? ORDER BY created_at, id", (customer_id,))]

    def create_service(self, p: Principal, project_id: str, data: dict) -> dict:
        prj = self._scoped(p, "projects", project_id, "project", write=True)
        errors: list[str] = []
        name = _req_str(data, "name", errors)
        env = _opt_str(data, "env", errors, 64)
        if errors:
            raise Invalid("invalid service", details=errors)
        if self._q1("SELECT 1 FROM services WHERE project_id=? AND name=?", (project_id, name)):
            raise Conflict("service name already exists in project", code="SERVICE_EXISTS")
        sid = _new_id("SVC")
        with self._tx() as c:
            c.execute("INSERT INTO services(id, project_id, customer_id, name, env, created_at) VALUES (?,?,?,?,?,?)",
                      (sid, project_id, prj["customer_id"], name, env, _now()))
            self.audit(p, "create", "service", sid, customer_id=prj["customer_id"], conn=c)
        return _row(self._q1("SELECT * FROM services WHERE id=?", (sid,)))

    def list_services(self, p: Principal, project_id: str) -> list[dict]:
        self._scoped(p, "projects", project_id, "project")
        return [dict(r) for r in self._q("SELECT * FROM services WHERE project_id=? ORDER BY created_at, id", (project_id,))]

    # ----------------------------------------------------------------- bastion
    def create_bastion(self, p: Principal, site_id: str, data: dict) -> dict:
        site = self._scoped(p, "sites", site_id, "site", write=True)
        bad = sorted(FORBIDDEN_BASTION_FIELDS & set(data))
        errors: list[str] = []
        if bad:
            errors.append(f"Bastion does not take NIC/VLAN topology fields: {', '.join(bad)}")
        name = _req_str(data, "name", errors)
        host = _opt_str(data, "host_fqdn", errors)
        purpose = _opt_str(data, "purpose", errors, 64) or "install-upgrade-kubectl"
        nfs_export = _opt_str(data, "nfs_export", errors) or DEFAULT_NFS_EXPORT
        ext = _opt_str(data, "external_ref", errors, 128)
        nfs_validation = bool(data.get("nfs_validation", False))
        if errors:
            raise Invalid("invalid bastion", details=errors)
        bid = _new_id("BST")
        with self._tx() as c:
            c.execute(
                "INSERT INTO bastions(id, customer_id, site_id, name, host_fqdn, purpose, nfs_validation, nfs_export, external_ref, created_at) VALUES (?,?,?,?,?,?,?,?,?,?)",
                (bid, site["customer_id"], site_id, name, host, purpose, int(nfs_validation), nfs_export, ext, _now()))
            self.audit(p, "create", "bastion", bid, customer_id=site["customer_id"], conn=c)
        return self.get_bastion(p, bid)

    def get_bastion(self, p: Principal, bastion_id: str) -> dict:
        b = self._scoped(p, "bastions", bastion_id, "bastion")
        b["nfs_validation"] = bool(b["nfs_validation"])
        b["referenced_by_clusters"] = [r[0] for r in self._q("SELECT id FROM clusters WHERE bastion_id=? ORDER BY id", (bastion_id,))]
        b["role_note"] = "management path only (install/upgrade/kubectl); never on workload data path"
        return b

    def list_bastions(self, p: Principal, site_id: str) -> list[dict]:
        self._scoped(p, "sites", site_id, "site")
        return [self.get_bastion(p, r[0]) for r in self._q("SELECT id FROM bastions WHERE site_id=? ORDER BY created_at, id", (site_id,))]

    # ----------------------------------------------------------------- cluster
    def _check_bastion_ref(self, p: Principal, bastion_id, customer_id: str, site_id: str) -> None:
        if bastion_id is None:
            return
        b = _row(self._q1("SELECT * FROM bastions WHERE id=?", (bastion_id,)))
        if b is None:
            raise Invalid("bastion_id does not exist", code="BASTION_NOT_FOUND")
        if b["customer_id"] != customer_id:
            # Always refused, even if the principal can see both customers.
            self.audit(p, "reference", "bastion", bastion_id, "denied", customer_id,
                       {"reason": "cross-customer bastion reference"})
            raise Invalid("cross-customer Bastion reference is blocked", code="CROSS_CUSTOMER_REFERENCE")
        if b["site_id"] != site_id:
            raise Invalid("Bastion belongs to a different site; share eligibility requires same site", code="CROSS_SITE_REFERENCE")

    def create_cluster(self, p: Principal, service_id: str, data: dict) -> dict:
        svc = self._scoped(p, "services", service_id, "service", write=True)
        errors: list[str] = []
        name = _req_str(data, "name", errors, 63)
        site_id = _req_str(data, "site_id", errors)
        engine = data.get("engine", "kubespray")
        context = _opt_str(data, "context", errors, 253)
        bastion_id = data.get("bastion_id")
        if engine not in ALLOWED_ENGINES:
            errors.append("engine: must be kubespray, kubeadm or capi")
        if errors:
            raise Invalid("invalid cluster", details=errors)
        site = _row(self._q1("SELECT * FROM sites WHERE id=?", (site_id,)))
        if site is None or site["customer_id"] != svc["customer_id"]:
            raise Invalid("site_id must belong to the same customer as the service", code="CROSS_CUSTOMER_REFERENCE")
        self._check_bastion_ref(p, bastion_id, svc["customer_id"], site_id)
        if self._q1("SELECT 1 FROM clusters WHERE service_id=? AND name=?", (service_id, name)):
            raise Conflict("cluster name already exists in service", code="CLUSTER_EXISTS")
        cid = _new_id("CLU")
        with self._tx() as c:
            c.execute(
                "INSERT INTO clusters(id, customer_id, service_id, site_id, bastion_id, name, context, engine, created_at) VALUES (?,?,?,?,?,?,?,?,?)",
                (cid, svc["customer_id"], service_id, site_id, bastion_id, name, context, engine, _now()))
            self.audit(p, "create", "cluster", cid, customer_id=svc["customer_id"], conn=c,
                       detail={"bastion_id": bastion_id})
        return self.get_cluster(p, cid)

    def update_cluster(self, p: Principal, cluster_id: str, data: dict) -> dict:
        cl = self._scoped(p, "clusters", cluster_id, "cluster", write=True)
        sets, args = [], []
        if "bastion_id" in data:
            self._check_bastion_ref(p, data["bastion_id"], cl["customer_id"], cl["site_id"])
            sets.append("bastion_id=?"); args.append(data["bastion_id"])
        if "context" in data:
            sets.append("context=?"); args.append(data["context"] or None)
        if "engine" in data:
            if data["engine"] not in ALLOWED_ENGINES:
                raise Invalid("engine: must be kubespray, kubeadm or capi")
            sets.append("engine=?"); args.append(data["engine"])
        if sets:
            with self._tx() as c:
                c.execute(f"UPDATE clusters SET {', '.join(sets)} WHERE id=?", (*args, cluster_id))
                self.audit(p, "update", "cluster", cluster_id, customer_id=cl["customer_id"], conn=c,
                           detail={k: data[k] for k in ("bastion_id", "context", "engine") if k in data})
        return self.get_cluster(p, cluster_id)

    def get_cluster(self, p: Principal, cluster_id: str) -> dict:
        cl = self._scoped(p, "clusters", cluster_id, "cluster")
        svc = _row(self._q1("SELECT * FROM services WHERE id=?", (cl["service_id"],)))
        cl["hierarchy"] = {
            "customer_id": cl["customer_id"],
            "project_id": svc["project_id"],
            "site_id": cl["site_id"],
            "service_id": cl["service_id"],
            "cluster_id": cl["id"],
        }
        latest = self._q1("SELECT revision, confirmed FROM draft_revisions WHERE cluster_id=? ORDER BY revision DESC LIMIT 1", (cluster_id,))
        cl["latest_revision"] = latest["revision"] if latest else 0
        cl["latest_confirmed"] = bool(latest["confirmed"]) if latest else False
        return cl

    def list_clusters(self, p: Principal, service_id: str) -> list[dict]:
        self._scoped(p, "services", service_id, "service")
        return [self.get_cluster(p, r[0]) for r in self._q("SELECT id FROM clusters WHERE service_id=? ORDER BY created_at, id", (service_id,))]

    # ------------------------------------------------------------------ drafts
    @staticmethod
    def _design_structure_errors(design) -> list[str]:
        """Shape checks for saving. Unresolved values (IP, VIP, CSI) are allowed in drafts."""
        errors: list[str] = []
        if not isinstance(design, dict):
            return ["design: must be an object"]
        secrets = find_secret_like_keys(design)
        if secrets:
            errors.append("design must not contain credential material: " + ", ".join(secrets))
        nets = design.get("networks", [])
        if not isinstance(nets, list):
            return errors + ["networks: must be a list"]
        seen = set()
        for i, n in enumerate(nets):
            if not isinstance(n, dict):
                errors.append(f"networks[{i}]: must be object"); continue
            nid = n.get("id")
            if not isinstance(nid, str) or not nid:
                errors.append(f"networks[{i}].id: required")
            elif nid in seen:
                errors.append(f"networks[{i}].id: duplicate {nid}")
            seen.add(nid)
            if n.get("vlan_mode", "untagged") not in ALLOWED_VLAN:
                errors.append(f"networks[{i}].vlan_mode: tagged or untagged")
            vid = n.get("vlan_id")
            if vid is not None and (not isinstance(vid, int) or not 1 <= vid <= 4094):
                errors.append(f"networks[{i}].vlan_id: integer 1..4094 or null")
            if n.get("subnet"):
                try:
                    ip_network(n["subnet"], strict=False)
                except (ValueError, TypeError):
                    errors.append(f"networks[{i}].subnet: invalid CIDR")
            atts = n.get("attachments", [])
            if not isinstance(atts, list):
                errors.append(f"networks[{i}].attachments: must be list"); continue
            for j, a in enumerate(atts):
                if not isinstance(a, dict):
                    errors.append(f"networks[{i}].attachments[{j}]: must be object"); continue
                if not isinstance(a.get("node_id"), str) or not a["node_id"].strip():
                    errors.append(f"networks[{i}].attachments[{j}].node_id: required")
                for fld in ("interface", "bond", "vlan_interface"):
                    v = a.get(fld)
                    if v is not None and not isinstance(v, str):
                        errors.append(f"networks[{i}].attachments[{j}].{fld}: string or null")
                    elif isinstance(v, str) and "/" in v:
                        errors.append(f"networks[{i}].attachments[{j}].{fld}: compound '/' value; use separate fields")
                if a.get("ip_cidr"):
                    try:
                        ip_interface(a["ip_cidr"])
                    except (ValueError, TypeError):
                        errors.append(f"networks[{i}].attachments[{j}].ip_cidr: invalid")
        nodes = design.get("nodes", {})
        if nodes is not None and not isinstance(nodes, dict):
            errors.append("nodes: must be object")
        engine = design.get("engine")
        if engine not in (None, "") and engine not in ALLOWED_ENGINES:
            errors.append("engine: must be kubespray, kubeadm or capi")
        return errors

    def save_draft(self, p: Principal, cluster_id: str, body: dict) -> dict:
        cl = self._scoped(p, "clusters", cluster_id, "cluster", write=True)
        if not isinstance(body, dict):
            raise Invalid("body must be object")
        notices: list[str] = []
        if "mockup_spec" in body:
            if body.get("format", MOCKUP_FORMAT) != MOCKUP_FORMAT:
                raise Invalid(f"unsupported mockup format; expected {MOCKUP_FORMAT}")
            secrets = find_secret_like_keys(body["mockup_spec"])
            if secrets:
                raise Invalid("mockup spec contains credential-like fields", details=secrets)
            try:
                design, notices = from_mockup_v08(body["mockup_spec"])
            except ValueError as exc:
                raise Invalid(str(exc))
        else:
            design = body.get("design")
        errors = self._design_structure_errors(design)
        if errors:
            raise Invalid("invalid design", details=errors)
        base = body.get("base_revision")
        if not isinstance(base, int) or isinstance(base, bool) or base < 0:
            raise Invalid("base_revision: non-negative integer required (0 for first revision)", code="BASE_REVISION_REQUIRED")
        confirmed = bool(body.get("confirmed", False))
        step = body.get("wizard_step")
        if step is not None and (not isinstance(step, int) or not 1 <= step <= 12):
            raise Invalid("wizard_step: 1..12")
        if confirmed and step not in (None, 12):
            raise Invalid("confirmed=true requires wizard_step 12 (Step 12 confirmation)")
        source = body.get("source") if isinstance(body.get("source"), str) else ("mockup-v0.8" if "mockup_spec" in body else "api")
        ui_state = body.get("ui_state")
        if ui_state is not None:
            done, ustep = (ui_state.get("done"), ui_state.get("step")) if isinstance(ui_state, dict) else (None, None)
            if (not isinstance(done, list) or not all(isinstance(i, int) and 0 <= i <= 11 for i in done)
                    or not isinstance(ustep, int) or not 0 <= ustep <= 11):
                raise Invalid("ui_state: {done: [0..11], step: 0..11}")
            ui_state = {"done": sorted(set(done)), "step": ustep}
        ui_text = stable_json(ui_state) if ui_state is not None else None
        source_doc = stable_json(body["mockup_spec"]) if "mockup_spec" in body else None
        design_text = stable_json(design)
        sha = hashlib.sha256(design_text.encode("utf-8")).hexdigest()
        with self._tx() as c:
            last = c.execute("SELECT revision, design_sha256, confirmed, ui_state_json, source_document_json FROM draft_revisions "
                             "WHERE cluster_id=? ORDER BY revision DESC LIMIT 1", (cluster_id,)).fetchone()
            cur = last["revision"] if last else 0
            if base != cur:
                raise Conflict("draft was changed by someone else; reload and merge", code="REVISION_CONFLICT",
                               details={"current_revision": cur, "base_revision": base})
            unchanged = bool(last) and (last["design_sha256"], bool(last["confirmed"]), last["ui_state_json"], last["source_document_json"]) == \
                (sha, confirmed, ui_text, source_doc)
        if unchanged:
            out = self.get_draft(p, cluster_id, cur)
            out["unchanged"] = True
            out["converter_notices"] = notices
            return out
        with self._tx() as c:
            cur2 = c.execute("SELECT COALESCE(MAX(revision),0) FROM draft_revisions WHERE cluster_id=?", (cluster_id,)).fetchone()[0]
            if cur2 != cur:
                raise Conflict("draft was changed by someone else; reload and merge", code="REVISION_CONFLICT",
                               details={"current_revision": cur2, "base_revision": base})
            rev = cur + 1
            rid = c.execute(
                "INSERT INTO draft_revisions(cluster_id, revision, design_json, design_sha256, confirmed, wizard_step, source, created_by, created_at, ui_state_json, source_document_json) VALUES (?,?,?,?,?,?,?,?,?,?,?)",
                (cluster_id, rev, design_text, sha, int(confirmed), step if step else (12 if confirmed else None), source, p.id, _now(), ui_text, source_doc),
            ).lastrowid
            for pos, n in enumerate(design.get("networks", [])):
                sid = c.execute(
                    "INSERT INTO network_segments(draft_revision_id, cluster_id, segment_key, purpose, name, vlan_mode, vlan_id, subnet, gateway, mtu, switch, routing, position) VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?)",
                    (rid, cluster_id, n["id"], n.get("purpose"), n.get("name"), n.get("vlan_mode", "untagged"), n.get("vlan_id"),
                     n.get("subnet"), n.get("gateway"), n.get("mtu") if isinstance(n.get("mtu"), int) else None,
                     n.get("switch"), n.get("routing"), pos),
                ).lastrowid
                for apos, a in enumerate(n.get("attachments", [])):
                    c.execute(
                        "INSERT INTO network_attachments(segment_id, node_id, interface, bond, vlan_interface, ip_cidr, mtu, switch, port, position) VALUES (?,?,?,?,?,?,?,?,?,?)",
                        (sid, a["node_id"], a.get("interface"), a.get("bond"), a.get("vlan_interface"), a.get("ip_cidr"),
                         a.get("mtu") if isinstance(a.get("mtu"), int) else None, a.get("switch"), a.get("port"), apos),
                    )
            engine = design.get("engine")
            if engine in ALLOWED_ENGINES and engine != cl["engine"]:
                c.execute("UPDATE clusters SET engine=? WHERE id=?", (engine, cluster_id))
            if design.get("context") and design.get("context") != cl["context"]:
                c.execute("UPDATE clusters SET context=? WHERE id=?", (design["context"], cluster_id))
            self.audit(p, "save_draft", "cluster", cluster_id, customer_id=cl["customer_id"], conn=c,
                       detail={"revision": rev, "confirmed": confirmed, "sha256": sha})
        out = self.get_draft(p, cluster_id, rev)
        out["unchanged"] = False
        out["converter_notices"] = notices
        return out

    def _networks_from_tables(self, draft_row_id: int) -> list[dict]:
        nets = []
        for s in self._q("SELECT * FROM network_segments WHERE draft_revision_id=? ORDER BY position", (draft_row_id,)):
            atts = [
                {k: a[k] for k in ("node_id", "interface", "bond", "vlan_interface", "ip_cidr", "mtu", "switch", "port")}
                for a in self._q("SELECT * FROM network_attachments WHERE segment_id=? ORDER BY position", (s["id"],))
            ]
            nets.append({
                "id": s["segment_key"], "purpose": s["purpose"], "name": s["name"], "vlan_mode": s["vlan_mode"],
                "vlan_id": s["vlan_id"], "subnet": s["subnet"], "gateway": s["gateway"], "mtu": s["mtu"],
                "switch": s["switch"], "routing": s["routing"], "attachments": atts,
            })
        return nets

    def get_draft(self, p: Principal, cluster_id: str, revision: int | None = None) -> dict:
        self._scoped(p, "clusters", cluster_id, "cluster")
        if revision is None:
            r = self._q1("SELECT * FROM draft_revisions WHERE cluster_id=? ORDER BY revision DESC LIMIT 1", (cluster_id,))
        else:
            r = self._q1("SELECT * FROM draft_revisions WHERE cluster_id=? AND revision=?", (cluster_id, revision))
        if r is None:
            raise NotFound("no draft revision", code="DRAFT_NOT_FOUND")
        return {
            "cluster_id": cluster_id,
            "revision": r["revision"],
            "etag": f'"{r["revision"]}"',
            "confirmed": bool(r["confirmed"]),
            "wizard_step": r["wizard_step"],
            "source": r["source"],
            "design_sha256": r["design_sha256"],
            "created_by": r["created_by"],
            "created_at": r["created_at"],
            "design": json.loads(r["design_json"]),
            "networks_normalized": self._networks_from_tables(r["id"]),
            "ui_state": json.loads(r["ui_state_json"]) if r["ui_state_json"] else None,
            "has_source_document": r["source_document_json"] is not None,
            "kind": "planned",
        }

    def list_revisions(self, p: Principal, cluster_id: str) -> dict:
        cl = self._scoped(p, "clusters", cluster_id, "cluster")
        planned = [
            {"revision": r["revision"], "confirmed": bool(r["confirmed"]), "design_sha256": r["design_sha256"],
             "created_by": r["created_by"], "created_at": r["created_at"], "source": r["source"]}
            for r in self._q("SELECT * FROM draft_revisions WHERE cluster_id=? ORDER BY revision", (cluster_id,))
        ]
        return {
            "cluster_id": cluster_id,
            "planned": planned,
            "applied": cl["applied_revision"],          # Sprint 01: always null (nothing deployed)
            "observed": cl["observed_snapshot_id"],     # Sprint 01: always null (no discovery)
            "note": "planned / applied / observed are kept separate; none overwrites another",
        }

    # ------------------------------------------------------------- build plan
    def compose_spec(self, cluster_id: str, design: dict) -> dict:
        cl = _row(self._q1("SELECT * FROM clusters WHERE id=?", (cluster_id,)))
        cu = _row(self._q1("SELECT * FROM customers WHERE id=?", (cl["customer_id"],)))
        svc = _row(self._q1("SELECT * FROM services WHERE id=?", (cl["service_id"],)))
        prj = _row(self._q1("SELECT * FROM projects WHERE id=?", (svc["project_id"],)))
        site = _row(self._q1("SELECT * FROM sites WHERE id=?", (cl["site_id"],)))
        b = _row(self._q1("SELECT * FROM bastions WHERE id=?", (cl["bastion_id"],))) if cl["bastion_id"] else None
        nfs = bool(design.get("bastion_nfs_validation"))
        bastion = {}
        if b:
            bastion = {"id": b["id"], "customer_id": b["customer_id"], "site_id": b["site_id"], "host": b["host_fqdn"],
                       "nfs_validation": nfs, "nfs_export": b["nfs_export"] if nfs else None}
        cluster = {k: design.get(k) for k in (
            "mode", "os", "os_release", "arch", "kubernetes_version", "api_endpoint", "gateway_endpoint", "cni", "csi",
            "nodes", "networks", "addons", "validation", "management_cluster", "pod_cidr", "service_cidr")}
        cluster.update({"id": cl["id"], "name": cl["name"], "context": cl["context"], "bastion_id": cl["bastion_id"],
                        "engine": design.get("engine") or cl["engine"]})
        cluster["networks"] = cluster.get("networks") or []
        cluster["addons"] = cluster.get("addons") or []
        cluster["nodes"] = cluster.get("nodes") or {}
        return {
            "schema_version": "0.9",
            "customer": {"id": cu["id"], "code": cu["code"], "name": cu["name"]},
            "project": {"id": prj["id"], "code": prj["code"], "name": prj["name"], "build_year": prj["build_year"]},
            "site": {"id": site["id"], "name": site["name"]},
            "service": {"id": svc["id"], "name": svc["name"]},
            "bastion": bastion,
            "cluster": cluster,
        }

    @staticmethod
    def storage_source(spec: dict) -> dict:
        c = spec["cluster"]
        csi = (c.get("csi") or "unknown").lower()
        if csi in ("unknown", "none", ""):
            if spec.get("bastion", {}).get("nfs_validation"):
                return {"label": BASTION_NFS_LABEL, "kind": "BASTION_NFS_VALIDATION_ONLY",
                        "path": spec["bastion"].get("nfs_export") or DEFAULT_NFS_EXPORT, "production": False}
            return {"label": "미정 (외부 CSI 확정 필요)", "kind": "UNRESOLVED", "path": None, "production": False}
        return {"label": f"외부 CSI: {c.get('csi')}", "kind": "CUSTOMER_STORAGE", "path": None, "production": True}

    def _install_blockers(self, spec: dict, cap: dict, engine_release: dict | None = None) -> list[dict]:
        c = spec["cluster"]
        nodes = c.get("nodes") or {}
        out: list[dict] = []

        def add(code, msg):
            out.append({"code": code, "message": msg, "phase": "before-install"})

        if cap["status"] != SUPPORTED:
            add("CAPABILITY_UNCONFIRMED", "Engine/OS/arch combination is not in a release-pinned Playce verified catalog: " + "; ".join(cap["reasons"]))
        if not c.get("os_release"):
            add("OS_RELEASE_UNRESOLVED", "Exact OS release is not fixed")
        if not c.get("kubernetes_version"):
            hint = f" (release {engine_release['tag']} default: {engine_release.get('kubernetes_default')})" if engine_release and engine_release.get("tag") else ""
            add("KUBERNETES_VERSION_NOT_PINNED", "Kubernetes version is not pinned" + hint)
        if engine_release and engine_release.get("resolved") and not engine_release.get("playce_verified"):
            add("ENGINE_RELEASE_NOT_VERIFIED", f"{engine_release['engine']} {engine_release['tag']} ({engine_release['role']}) is upstream metadata only; Playce verification pending")
        add("ARTIFACTS_NOT_RESOLVED", "OCI image digests, OS repository closure, Helm charts and checksums have not been resolved or verified")
        try:
            cp = int(nodes.get("control_plane", 0))
        except (TypeError, ValueError):
            cp = 0
        if cp > 1 and not c.get("api_endpoint"):
            add("HA_API_VIP_UNRESOLVED", f"Control Plane {cp} nodes: HA API VIP/LB must be fixed before deployment preflight")
        if not spec.get("bastion"):
            add("BASTION_UNASSIGNED", "No shared Bastion is referenced")
        elif not spec["bastion"].get("host"):
            add("BASTION_HOST_UNRESOLVED", "Shared Bastion IP/FQDN unresolved; SSH/API reachability is checked in preflight")
        if (c.get("csi") or "unknown").lower() in ("unknown", "none", ""):
            add("EXTERNAL_CSI_UNRESOLVED", "Customer storage (external CSI) unresolved; Bastion NFS is validation-only")
        missing_ip = sum(1 for n in c.get("networks", []) for a in n.get("attachments", []) if not a.get("ip_cidr"))
        if missing_ip:
            add("NODE_ADDRESS_UNRESOLVED", f"{missing_ip} node NIC attachment(s) have no IP/CIDR")
        if not c.get("networks"):
            add("NETWORK_SEGMENTS_UNDEFINED", "No physical network segments defined")
        if c.get("engine") == "capi" and not c.get("management_cluster"):
            add("CAPI_MANAGEMENT_UNRESOLVED", "CAPI management cluster/infrastructure provider not confirmed")
        return out

    def create_build_plan(self, p: Principal, body: dict) -> dict:
        if not isinstance(body, dict):
            raise Invalid("body must be object")
        cluster_id = body.get("cluster_id")
        if not isinstance(cluster_id, str):
            raise Invalid("cluster_id required")
        cl = self._scoped(p, "clusters", cluster_id, "cluster", write=True)
        operation = body.get("operation", "install")
        if operation != "install":
            raise Invalid("only operation=install planning is available; upgrades require read-only discovery first",
                          code="OPERATION_NOT_AVAILABLE")
        if body.get("dry_run", True) is not True:
            raise Invalid("dry_run must be true; live execution is not implemented", code="LIVE_EXECUTION_REFUSED")
        bundle_mode = body.get("bundle_mode", "selected")
        if bundle_mode not in ("selected", "full"):
            raise Invalid("bundle_mode: selected or full")
        rev = body.get("spec_revision")
        if isinstance(rev, str) and rev.upper().startswith("REV-"):
            rev = int(rev[4:]) if rev[4:].isdigit() else None
        draft = self.get_draft(p, cluster_id, rev if isinstance(rev, int) else None)
        if not draft["confirmed"]:
            raise Conflict("draft revision is not Step 12 confirmed", code="DRAFT_NOT_CONFIRMED",
                           details={"revision": draft["revision"]})
        job_id = "JOB-" + uuid.uuid4().hex[:16].upper()
        history = [{"state": "DRAFT", "at": _now()}, {"state": "VALIDATING", "at": _now()}]
        spec = self.compose_spec(cluster_id, draft["design"])
        result = validate(spec)
        c = spec["cluster"]
        cap = self.catalog.evaluate(c.get("engine"), c.get("os"), c.get("os_release"), c.get("arch"),
                                    c.get("kubernetes_version")).as_dict()
        errors = list(result["errors"])
        if cap["status"] == UNSUPPORTED:
            errors.append("capability: " + "; ".join(cap["reasons"]))
        engine_release = None
        rel_cat = self.releases.get(c.get("engine"))
        if rel_cat:
            res = rel_cat.resolve(draft["design"].get("engine_release"))
            engine_release = res.as_dict(rel_cat)
            if not res.ok:
                errors.append("engine_release: " + res.error)
            else:
                kv = (c.get("kubernetes_version") or "").lstrip("v")
                minors = res.line.get("kubernetes_minors")
                if kv and minors and ".".join(kv.split(".")[:2]) not in minors:
                    errors.append(f"kubernetes_version {c['kubernetes_version']} is not provided by {res.line['tag']} (supports {', '.join(minors)})")
            spec["cluster"]["engine_release"] = engine_release
        blockers = self._install_blockers(spec, cap, engine_release)
        storage = self.storage_source(spec)
        plan = reqs = None
        if errors:
            state = "BLOCKED"
        else:
            plan, reqs, _ = make_plan(spec)
            plan["capability"] = cap
            plan["install_blockers"] = blockers
            plan["storage_source"] = storage
            plan["performance_note"] = PERFORMANCE_NOTE
            plan["spec_revision"] = draft["revision"]
            plan["engine_release"] = engine_release
            if rel_cat:
                reqs["retention"] = {
                    "policy": rel_cat.policy_summary(),
                    "requirement": "Package Builder must keep offline assets for every retained release line, not only the pinned one",
                }
            plan["job_id"] = job_id
            state = PLAN_ONLY_STATE
        history.append({"state": state, "at": _now()})
        payload = {
            "errors": errors,
            "warnings": result["warnings"],
            "install_blockers": blockers,
            "capability": cap,
            "engine_release": engine_release,
            "storage_source": storage,
            "performance_note": PERFORMANCE_NOTE,
            "required_assets": {
                "resolved": reqs["assets"] if reqs else [],
                "unresolved": reqs["unresolved_requirements"] if reqs else [],
                "note": "Empty resolved list means NOT resolved; this is not an empty successful installer",
            },
            "plan": plan,
            "requirements": reqs,
            "approved_spec_snapshot": spec,
        }
        with self._tx() as conn:
            conn.execute(
                "INSERT INTO build_plan_jobs(id, cluster_id, customer_id, spec_revision, operation, bundle_mode, state, package_kind, bundle_installable, result_json, history_json, created_by, created_at, updated_at) VALUES (?,?,?,?,?,?,?,?,0,?,?,?,?,?)",
                (job_id, cluster_id, cl["customer_id"], draft["revision"], operation, bundle_mode, state, "PLAN_ONLY",
                 json.dumps(payload, ensure_ascii=False, sort_keys=True), json.dumps(history), p.id, _now(), _now()))
            self.audit(p, "build_plan", "cluster", cluster_id, customer_id=cl["customer_id"], conn=conn,
                       detail={"job_id": job_id, "state": state, "revision": draft["revision"]})
        return self.get_build_plan(p, job_id)

    def _job(self, p: Principal, job_id: str) -> dict:
        j = _row(self._q1("SELECT * FROM build_plan_jobs WHERE id=?", (job_id,)))
        if j is None or not self._granted(p, j["customer_id"]):
            raise NotFound("build plan job not found")
        return j

    def get_build_plan(self, p: Principal, job_id: str) -> dict:
        j = self._job(p, job_id)
        payload = json.loads(j["result_json"] or "{}")
        return {
            "job_id": j["id"],
            "cluster_id": j["cluster_id"],
            "customer_id": j["customer_id"],
            "spec_revision": j["spec_revision"],
            "operation": j["operation"],
            "bundle_mode": j["bundle_mode"],
            "state": j["state"],
            "package_kind": j["package_kind"],
            "planning_only": True,
            "bundle_installable": False,
            "history": json.loads(j["history_json"]),
            "errors": payload.get("errors", []),
            "warnings": payload.get("warnings", []),
            "install_blockers": payload.get("install_blockers", []),
            "capability": payload.get("capability"),
            "engine_release": payload.get("engine_release"),
            "storage_source": payload.get("storage_source"),
            "required_assets": payload.get("required_assets"),
            "performance_note": payload.get("performance_note"),
            "created_at": j["created_at"],
            "links": {"self": f"/v1/build-plans/{j['id']}", "download": f"/v1/build-plans/{j['id']}/download"},
        }

    def download_build_plan(self, p: Principal, job_id: str) -> dict:
        j = self._job(p, job_id)
        payload = json.loads(j["result_json"] or "{}")
        self.audit(p, "download", "build_plan", job_id, customer_id=j["customer_id"])
        return {
            "schema": "playce.superbuildtiger.build-plan-download/v0.9",
            "package_kind": "PLAN_ONLY",
            "planning_only": True,
            "bundle_installable": False,
            "state": j["state"],
            "notice": README_TEXT,
            "job": self.get_build_plan(p, job_id),
            "plan": payload.get("plan"),
            "requirements": payload.get("requirements"),
            "approved_spec_snapshot": payload.get("approved_spec_snapshot"),
        }

    # ------------------------------------------------------- installer bundles (ADR 0006)
    def _bundle_inputs(self, p: Principal, cluster_id: str, revision, mode, accept: bool):
        self._scoped(p, "clusters", cluster_id, "cluster")
        if isinstance(revision, str) and revision.upper().startswith("REV-"):
            revision = int(revision[4:]) if revision[4:].isdigit() else None
        draft = self.get_draft(p, cluster_id, revision if isinstance(revision, int) else None)
        design = draft["design"]
        spec = self.compose_spec(cluster_id, design)
        # kubeadm bundles use the same Kubespray asset sets (binaries + images), so the Kubespray release catalog applies
        eng = spec["cluster"].get("engine")
        rel_cat = self.releases.get("kubespray" if eng == "kubeadm" else eng)
        line, err, verified = None, "no release catalog for engine", False
        if rel_cat:
            res = rel_cat.resolve(design.get("engine_release"))
            line, err, verified = (res.line if res.ok else None), res.error, bool(rel_cat.data.get("playce_verified"))
        if mode not in (None, "airgap", "online"):
            raise Invalid("mode: airgap or online")
        rd = bundle_mod.check_readiness(spec, design, confirmed=draft["confirmed"], release_line=line,
                                        release_error=err, playce_verified=verified, assets=self.assets,
                                        mode=mode, accept_unverified_release=accept)
        return draft, design, spec, line, rd

    def bundle_readiness(self, p: Principal, cluster_id: str, revision=None, mode=None) -> dict:
        draft, _, _, line, rd = self._bundle_inputs(p, cluster_id, revision, mode, accept=True)
        out = rd.as_dict()
        out.update({"cluster_id": cluster_id, "spec_revision": draft["revision"],
                    "engine_release": line["tag"] if line else None,
                    "note": "RELEASE_ACK is evaluated as accepted here; POST /v1/bundles must send accept_unverified_release=true"})
        return out

    def create_bundle(self, p: Principal, body: dict) -> dict:
        """One installer bundle for one or more clusters of the same site/Bastion (ADR 0006/0007)."""
        if not isinstance(body, dict):
            raise Invalid("body must be object")
        ids = body.get("cluster_ids") or ([body["cluster_id"]] if isinstance(body.get("cluster_id"), str) else [])
        if not ids or not all(isinstance(x, str) for x in ids) or len(set(ids)) != len(ids) or len(ids) > 20:
            raise Invalid("cluster_id or cluster_ids (unique, max 20) required")
        if self.bundles_dir is None:
            raise Invalid("bundle output directory not configured", code="BUNDLES_NOT_CONFIGURED")
        accept = body.get("accept_unverified_release") is True
        mode = body.get("mode")
        rows, items, failing = [], [], {}
        for i, cid in enumerate(ids):
            cl = self._scoped(p, "clusters", cid, "cluster", write=True)
            rev = body.get("spec_revision") if len(ids) == 1 else (body.get("spec_revisions") or {}).get(cid)
            draft, design, spec, line, rd = self._bundle_inputs(p, cid, rev, mode, accept)
            mode = mode or rd.mode
            rows.append(cl)
            if not rd.ready:
                failing[cid] = rd.as_dict()
            else:
                items.append(bundle_mod.ClusterInput(spec, design, draft["revision"], rd, line))
        bastion_os = body.get("bastion_os") or (items[0].readiness.os_key if items else None)
        if bastion_os is not None and bastion_os not in bundle_mod.OS_TARGETS:
            raise Invalid(f"bastion_os must be one of {', '.join(bundle_mod.OS_TARGETS)}")
        bchecks = bundle_mod.check_bundle(items, mode, bastion_os, self.assets) if items else []
        bfail = [c.as_dict() for c in bchecks if c.severity == "blocker" and not c.ok]
        if failing or bfail:
            raise Conflict("bundle readiness checks failed", code="BUNDLE_NOT_READY",
                           details={"clusters": failing, "bundle_checks": [c.as_dict() for c in bchecks],
                                    "blockers": bfail + [b for d in failing.values() for b in d["blockers"]]})
        bid = "BND-" + uuid.uuid4().hex[:12].upper()
        bastion_repo = self.assets.find_os_repo(bastion_os, items[0].spec["cluster"].get("arch") or "amd64") \
            if mode == "airgap" and bastion_os else None
        args = dict(p=p, bid=bid, ids=ids, rows=rows, items=items, mode=mode, bastion_os=bastion_os, accept=accept,
                    label=body.get("label"), bastion_repo=bastion_repo, bchecks=bchecks)
        if body.get("async") is True:
            # long air-gap bundles: build in the background, GET /v1/bundles/{id} reports percent/stage
            with self._jobs_lock:
                self._bundle_jobs[bid] = {"bundle_id": bid, "cluster_id": ids[0], "cluster_ids": ids,
                                          "customer_id": rows[0]["customer_id"], "mode": mode, "state": "BUILDING",
                                          "percent": 0, "stage": "대기", "created_by": p.id, "created_at": _now(),
                                          "error": None}
            threading.Thread(target=self._build_bundle_job, kwargs=args, name="bundle-" + bid, daemon=True).start()
            return self.get_bundle(p, bid)
        return self._build_and_record(**args)

    def _build_bundle_job(self, **args):
        bid = args["bid"]
        try:
            self._build_and_record(**args)
        except Exception as exc:  # pragma: no cover - defensive; recorded below
            with self._jobs_lock:
                self._bundle_jobs[bid].update(state="FAILED", error=f"{type(exc).__name__}: {exc}")
            return
        with self._jobs_lock:
            self._bundle_jobs.pop(bid, None)      # DB row (READY/FAILED) is authoritative from here

    def _job_progress(self, bid: str, pct: int, stage: str):
        with self._jobs_lock:
            j = self._bundle_jobs.get(bid)
            if j is not None:
                j.update(percent=max(j["percent"], int(pct)), stage=stage)

    def _build_and_record(self, *, p, bid, ids, rows, items, mode, bastion_os, accept, label, bastion_repo, bchecks):
        state, err, built = "READY", None, None
        try:
            built = bundle_mod.build_bundle(bundle_id=bid, items=items, mode=mode, bastion_os=bastion_os,
                                            out_dir=self.bundles_dir / bid, created_by=p.id,
                                            accept_unverified_release=accept, label=label,
                                            bastion_repo=bastion_repo,
                                            progress=lambda pct, stage: self._job_progress(bid, pct, stage))
        except (OSError, ValueError, KeyError) as exc:
            state, err = "FAILED", f"{type(exc).__name__}: {exc}"
        first = items[0]
        readiness = {"clusters": {it.spec["cluster"]["id"]: it.readiness.as_dict() for it in items},
                     "bundle_checks": [c.as_dict() for c in bchecks]}
        with self._tx() as conn:
            conn.execute(
                "INSERT INTO installer_bundles(id, cluster_id, customer_id, spec_revision, mode, engine, engine_release, kubernetes_version, state, installable, filename, size, sha256, manifest_json, readiness_json, error, unverified_release_accepted, created_by, created_at) VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
                (bid, ids[0], rows[0]["customer_id"], first.revision, mode, first.spec["cluster"].get("engine") or "kubespray", first.release_line["tag"],
                 first.readiness.kubernetes_version, state, 1 if built else 0, built.filename if built else None,
                 built.size if built else None, built.sha256 if built else None,
                 json.dumps(built.manifest, ensure_ascii=False) if built else None,
                 json.dumps(readiness, ensure_ascii=False), err, 1 if accept else 0, p.id, _now()))
            for cl in rows:
                self.audit(p, "bundle_create", "cluster", cl["id"], customer_id=cl["customer_id"], conn=conn,
                           detail={"bundle_id": bid, "state": state, "mode": mode, "clusters": ids,
                                   "unverified_release_accepted": accept})
        return self.get_bundle(p, bid)

    def _bundle_row(self, p: Principal, bid: str) -> dict:
        b = _row(self._q1("SELECT * FROM installer_bundles WHERE id=?", (bid,)))
        if b is None or not self._granted(p, b["customer_id"]):
            raise NotFound("bundle not found")
        return b

    def _job_view(self, j: dict) -> dict:
        return {"bundle_id": j["bundle_id"], "cluster_id": j["cluster_id"], "customer_id": j["customer_id"],
                "mode": j["mode"], "state": j["state"], "installable": False, "percent": j["percent"],
                "stage": j["stage"], "error": j["error"], "filename": None, "size": None, "file_present": False,
                "clusters": [], "nodes": [], "warnings": [], "created_by": j["created_by"], "created_at": j["created_at"],
                "links": {"self": f"/v1/bundles/{j['bundle_id']}"}}

    def _running_job(self, p: Principal, bid: str) -> dict | None:
        with self._jobs_lock:
            j = dict(self._bundle_jobs[bid]) if bid in self._bundle_jobs else None
        if j is None:
            return None
        if not self._granted(p, j["customer_id"]):
            raise NotFound("bundle not found")
        return j

    def _bundle_view(self, b: dict) -> dict:
        manifest = json.loads(b["manifest_json"]) if b["manifest_json"] else None
        path = (self.bundles_dir / b["id"] / b["filename"]) if (self.bundles_dir and b["filename"]) else None
        return {
            "bundle_id": b["id"], "cluster_id": b["cluster_id"], "customer_id": b["customer_id"],
            "spec_revision": b["spec_revision"], "mode": b["mode"], "engine": b["engine"],
            "engine_release": b["engine_release"], "kubernetes_version": b["kubernetes_version"],
            "state": b["state"], "installable": bool(b["installable"]), "filename": b["filename"],
            "percent": 100 if b["state"] == "READY" else None, "stage": "완료" if b["state"] == "READY" else "실패",
            "size": b["size"], "sha256": b["sha256"], "error": b["error"],
            "unverified_release_accepted": bool(b["unverified_release_accepted"]),
            "server_path": str(path.resolve()) if path else None,
            "file_present": bool(path and path.is_file()),
            "warnings": (manifest or {}).get("warnings", []),
            "clusters": [{"name": c["name"], "cluster_id": c["cluster_id"], "engine_release": c["engine_release"],
                          "kube_version": c.get("kube_version"), "nodes": c["nodes"]} for c in (manifest or {}).get("clusters", [])],
            "nodes": [n for c in (manifest or {}).get("clusters", []) for n in c["nodes"]],
            "created_by": b["created_by"], "created_at": b["created_at"],
            "readme_path": str((path.parent / bundle_mod.readme_name(b["filename"])).resolve()) if path else None,
            "links": {"self": f"/v1/bundles/{b['id']}", "download": f"/v1/bundles/{b['id']}/download",
                      "readme": f"/v1/bundles/{b['id']}/readme"},
        }

    def get_bundle(self, p: Principal, bid: str) -> dict:
        j = self._running_job(p, bid)
        if j is not None and j["state"] == "BUILDING":
            return self._job_view(j)
        try:
            return self._bundle_view(self._bundle_row(p, bid))
        except NotFound:
            if j is not None:          # FAILED before a row could be written
                return self._job_view(j)
            raise

    def list_bundles(self, p: Principal, cluster_id: str) -> list[dict]:
        self._scoped(p, "clusters", cluster_id, "cluster")
        with self._jobs_lock:
            jobs = [dict(j) for j in self._bundle_jobs.values() if cluster_id in j["cluster_ids"] and j["state"] == "BUILDING"]
        return [self._job_view(j) for j in jobs] + [self._bundle_view(dict(r)) for r in
                self._q("SELECT * FROM installer_bundles WHERE cluster_id=? OR manifest_json LIKE ? ORDER BY created_at DESC",
                        (cluster_id, f'%"cluster_id": "{cluster_id}"%'))]

    def list_all_bundles(self, p: Principal) -> list[dict]:
        """Every bundle the principal may see (all customers, all clusters, newest first) — full history."""
        names = {r["id"]: r["name"] for r in self._q("SELECT id, name FROM customers")}
        with self._jobs_lock:
            jobs = [dict(j) for j in self._bundle_jobs.values() if j["state"] == "BUILDING"]
        out = [self._job_view(j) for j in jobs if self._granted(p, j["customer_id"])]
        out += [self._bundle_view(dict(r)) for r in self._q("SELECT * FROM installer_bundles ORDER BY created_at DESC")
                if self._granted(p, r["customer_id"])]
        for b in out:
            b["customer_name"] = names.get(b["customer_id"])
        return out

    def bundle_file(self, p: Principal, bid: str) -> tuple[Path, str]:
        b = self._bundle_row(p, bid)
        if b["state"] != "READY" or not b["filename"] or self.bundles_dir is None:
            raise NotFound("bundle file not available")
        path = (self.bundles_dir / bid / b["filename"]).resolve()
        if self.bundles_dir.resolve() not in path.parents or not path.is_file():
            raise NotFound("bundle file missing on server", code="BUNDLE_FILE_MISSING")
        self.audit(p, "download", "bundle", bid, customer_id=b["customer_id"])
        return path, b["filename"]

    def bundle_readme(self, p: Principal, bid: str) -> tuple[str, str]:
        """The installer manual kept on the build site. Older bundles without the file are re-rendered
        from their stored manifest (same content as README.md inside the archive)."""
        b = self._bundle_row(p, bid)
        if b["state"] != "READY" or not b["filename"] or not b["manifest_json"]:
            raise NotFound("bundle manual not available")
        name = bundle_mod.readme_name(b["filename"])
        path = (self.bundles_dir / bid / name) if self.bundles_dir else None
        if path and path.is_file():
            text = path.read_text(encoding="utf-8")
        else:
            text = bundle_mod.render_readme(json.loads(b["manifest_json"]))
        return text, name

    def list_assets(self, p: Principal) -> dict:
        return self.assets.describe()

    def list_audit(self, p: Principal, customer_id: str, limit: int = 100) -> list[dict]:
        self._require_customer(p, customer_id)
        rows = self._q("SELECT * FROM audit_events WHERE customer_id=? ORDER BY id DESC LIMIT ?", (customer_id, limit))
        return [dict(r) for r in rows]

    # ------------------------------------------------------- mockup import
    def import_mockup(self, p: Principal, body: dict) -> dict:
        """Upsert hierarchy from the v0.8 browser workspace. Server IDs stay authoritative."""
        if not isinstance(body, dict):
            raise Invalid("body must be object")
        secrets = find_secret_like_keys(body)
        if secrets:
            raise Invalid("import contains credential-like fields", details=secrets)
        cu_in = body.get("customer") or {}
        b_in = body.get("bastion") or {}
        spec = body.get("spec") or {}
        errors: list[str] = []
        code = _req_str(cu_in, "code", errors, 64)
        cname = _req_str(cu_in, "name", errors)
        if not isinstance(spec, dict) or not spec.get("cluster"):
            errors.append("spec.cluster: required")
        if errors:
            raise Invalid("invalid mockup import", details=errors)
        site_name = (cu_in.get("site") or spec.get("site") or "미정 현장").strip()
        existing = _row(self._q1("SELECT * FROM customers WHERE tenant_id=? AND code=?", (p.tenant_id, code)))
        if existing:
            customer = self._require_customer(p, existing["id"], write=True)
        else:
            customer = self.create_customer(p, {"code": code, "name": cname})
        cid = customer["id"]
        site = _row(self._q1("SELECT * FROM sites WHERE customer_id=? AND name=?", (cid, site_name))) \
            or self.create_site(p, cid, {"name": site_name})
        pcode = (spec.get("projectCode") or "").strip() or None
        pname = (spec.get("project") or "미정 사업").strip()
        prj = _row(self._q1("SELECT * FROM projects WHERE customer_id=? AND code=?", (cid, pcode))) if pcode else \
            _row(self._q1("SELECT * FROM projects WHERE customer_id=? AND code IS NULL AND name=?", (cid, pname)))
        if not prj:
            year = spec.get("year")
            year = int(year) if isinstance(year, (int, str)) and str(year).isdigit() else None
            prj = self.create_project(p, cid, {"name": pname, "code": pcode, "build_year": year})
        sname = (spec.get("service") or "미정 서비스").strip()
        svc = _row(self._q1("SELECT * FROM services WHERE project_id=? AND name=?", (prj["id"], sname))) \
            or self.create_service(p, prj["id"], {"name": sname, "env": spec.get("environment")})
        bastion_id = None
        if b_in.get("ref") or b_in.get("name"):
            ref = str(b_in.get("ref") or b_in.get("name"))
            b = _row(self._q1("SELECT * FROM bastions WHERE id=? AND customer_id=?", (ref, cid))) \
                or _row(self._q1("SELECT * FROM bastions WHERE customer_id=? AND external_ref=?", (cid, ref)))
            if b is not None and b["site_id"] != site["id"]:
                raise Invalid("Bastion belongs to a different site", code="CROSS_SITE_REFERENCE")
            if b is None:
                b = self.create_bastion(p, site["id"], {
                    "name": b_in.get("name") or ref, "host_fqdn": b_in.get("host") or None, "external_ref": ref,
                    "nfs_export": b_in.get("nfs_export") or DEFAULT_NFS_EXPORT,
                    "nfs_validation": bool(spec.get("bastionNfs"))})
            else:
                host = b_in.get("host") or None
                if host != b["host_fqdn"] or (b_in.get("nfs_export") and b_in["nfs_export"] != b["nfs_export"]):
                    with self._tx() as c:
                        c.execute("UPDATE bastions SET host_fqdn=?, nfs_export=? WHERE id=?",
                                  (host, b_in.get("nfs_export") or b["nfs_export"], b["id"]))
                        self.audit(p, "update", "bastion", b["id"], customer_id=cid, conn=c)
            bastion_id = b["id"]
        clname = str(spec.get("cluster")).strip()
        engine = spec.get("engine") if spec.get("engine") in ALLOWED_ENGINES else "kubespray"
        cl = None
        if body.get("cluster_id"):
            # Browser already holds a server cluster ID: update that cluster (rename / move service) in place.
            cl = self._scoped(p, "clusters", str(body["cluster_id"]), "cluster", write=True)
            if cl["customer_id"] != cid:
                raise Invalid("cluster_id belongs to another customer", code="CROSS_CUSTOMER_REFERENCE")
            if (cl["service_id"], cl["name"], cl["site_id"]) != (svc["id"], clname, site["id"]):
                clash = self._q1("SELECT id FROM clusters WHERE service_id=? AND name=? AND id<>?", (svc["id"], clname, cl["id"]))
                if clash:
                    raise Conflict("another cluster with this name exists in the service", code="CLUSTER_EXISTS")
                if bastion_id:
                    self._check_bastion_ref(p, bastion_id, cid, site["id"])
                with self._tx() as c:
                    c.execute("UPDATE clusters SET service_id=?, name=?, site_id=?, bastion_id=? WHERE id=?",
                              (svc["id"], clname, site["id"], bastion_id, cl["id"]))
                    self.audit(p, "update", "cluster", cl["id"], customer_id=cid, conn=c,
                               detail={"service_id": svc["id"], "name": clname, "site_id": site["id"]})
        else:
            cl = _row(self._q1("SELECT * FROM clusters WHERE service_id=? AND name=?", (svc["id"], clname)))
        if cl is None:
            cl = self.create_cluster(p, svc["id"], {"name": clname, "site_id": site["id"], "engine": engine,
                                                    "context": spec.get("context"), "bastion_id": bastion_id})
        else:
            cl = self.update_cluster(p, cl["id"], {"bastion_id": bastion_id, "context": spec.get("context"), "engine": engine})
        return {
            "customer_id": cid, "project_id": prj["id"], "site_id": site["id"], "service_id": svc["id"],
            "bastion_id": bastion_id, "cluster_id": cl["id"], "latest_revision": cl["latest_revision"],
            "latest_confirmed": cl["latest_confirmed"],
        }

    # ------------------------------------------------------------- bastion edit
    def update_bastion(self, p: Principal, bastion_id: str, data: dict) -> dict:
        b = self._scoped(p, "bastions", bastion_id, "bastion", write=True)
        bad = sorted(FORBIDDEN_BASTION_FIELDS & set(data or {}))
        if bad:
            raise Invalid(f"Bastion does not take NIC/VLAN topology fields: {', '.join(bad)}")
        errors: list[str] = []
        sets, args = [], []
        for key, col in (("name", "name"), ("host_fqdn", "host_fqdn"), ("nfs_export", "nfs_export"), ("purpose", "purpose")):
            if key in data:
                v = _opt_str(data, key, errors)
                if key == "name" and not v:
                    errors.append("name: required")
                if key == "nfs_export" and not v:
                    v = DEFAULT_NFS_EXPORT
                sets.append(f"{col}=?")
                args.append(v)
        if "nfs_validation" in data:
            sets.append("nfs_validation=?"); args.append(int(bool(data["nfs_validation"])))
        if errors:
            raise Invalid("invalid bastion", details=errors)
        if sets:
            with self._tx() as c:
                c.execute(f"UPDATE bastions SET {', '.join(sets)} WHERE id=?", (*args, bastion_id))
                self.audit(p, "update", "bastion", bastion_id, customer_id=b["customer_id"], conn=c,
                           detail={k: data[k] for k in data if k in ("name", "host_fqdn", "nfs_export", "purpose", "nfs_validation")})
        return self.get_bastion(p, bastion_id)

    # -------------------------------------------------------- workspace export
    def workspace_mockup(self, p: Principal) -> dict:
        """Server-authoritative workspace in the v0.8 browser shape (server IDs everywhere)."""
        customers, bastions, clusters = [], [], []
        for cu in self.list_customers(p):
            site = self._q1("SELECT * FROM sites WHERE customer_id=? ORDER BY created_at, id LIMIT 1", (cu["id"],))
            customers.append({"id": cu["id"], "code": cu["code"], "name": cu["name"], "site": site["name"] if site else "",
                              "siteId": site["id"] if site else None,
                              "projects": [{"id": r["id"], "code": r["code"] or "", "name": r["name"], "year": r["build_year"]}
                                           for r in self._q("SELECT * FROM projects WHERE customer_id=? ORDER BY created_at, id", (cu["id"],))],
                              "bundles": self._q1("SELECT COUNT(*) FROM installer_bundles WHERE customer_id=?", (cu["id"],))[0],
                              "description": "", "status": "활성", "access_role": cu.get("access_role")})
            for b in self._q("SELECT * FROM bastions WHERE customer_id=? ORDER BY created_at, id", (cu["id"],)):
                bastions.append({"id": b["id"], "customerId": cu["id"], "siteId": b["site_id"], "name": b["name"],
                                 "host": b["host_fqdn"] or "", "nfsExport": b["nfs_export"], "role": "install-upgrade-kubectl"})
            for cl in self._q(
                "SELECT cl.*, s.name AS svc_name, s.env AS svc_env, pj.name AS prj_name, pj.code AS prj_code, pj.build_year, st.name AS site_name "
                "FROM clusters cl JOIN services s ON s.id=cl.service_id JOIN projects pj ON pj.id=s.project_id JOIN sites st ON st.id=cl.site_id "
                "WHERE cl.customer_id=? ORDER BY cl.created_at, cl.id", (cu["id"],)):
                d = self._q1("SELECT * FROM draft_revisions WHERE cluster_id=? ORDER BY revision DESC LIMIT 1", (cl["id"],))
                spec = json.loads(d["source_document_json"]) if d is not None and d["source_document_json"] else {}
                ui = json.loads(d["ui_state_json"]) if d is not None and d["ui_state_json"] else {"done": [], "step": 0}
                b = self._q1("SELECT * FROM bastions WHERE id=?", (cl["bastion_id"],)) if cl["bastion_id"] else None
                spec.update({  # hierarchy always from server entities
                    "customer": cu["name"], "customerId": cu["id"], "project": cl["prj_name"], "projectCode": cl["prj_code"] or "",
                    "year": str(cl["build_year"] or spec.get("year") or ""), "service": cl["svc_name"], "site": cl["site_name"],
                    "cluster": cl["name"], "context": cl["context"] or spec.get("context") or "", "engine": cl["engine"],
                    "bastionRef": cl["bastion_id"], "bastionHost": (b["host_fqdn"] if b and b["host_fqdn"] else "미정 (추후 변경 가능)"),
                    "bastionExport": b["nfs_export"] if b else DEFAULT_NFS_EXPORT,
                })
                if d is not None and d["confirmed"] and 11 not in ui["done"]:
                    ui["done"] = sorted(set(ui["done"]) | {11})
                clusters.append({"uid": cl["id"], "spec": spec, "done": ui["done"], "step": ui["step"],
                                 "revision": d["revision"] if d is not None else 0,
                                 "confirmed": bool(d["confirmed"]) if d is not None else False,
                                 "has_draft": d is not None})
        return {"schemaVersion": "0.7", "source": "server", "principal": p.id, "role": p.role,
                "customers": customers, "bastions": bastions, "clusters": clusters,
                "notice": "Server is the source of truth; browser localStorage is a cache only."}
