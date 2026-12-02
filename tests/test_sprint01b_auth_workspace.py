"""Sprint 01b: password-file login, roles/grants, Kubespray release policy, server-authoritative workspace.

Passwords used here are random per run (secrets.token_urlsafe) and exist only in temp dirs.
"""
import http.client
import io
import json
import os
import secrets
import stat
import sys
import tempfile
import threading
import unittest
from contextlib import redirect_stderr, redirect_stdout
from pathlib import Path
from unittest import mock

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "src"))
from superbuildtiger.api import make_server, serve  # noqa: E402
from superbuildtiger.auth import (  # noqa: E402
    USERS_SCHEMA, AuthError, PasswordFileAuth, PolicyError, Principal, UsersFile,
    check_password_policy, hash_password, verify_password,
)
from superbuildtiger.cli import main as cli_main  # noqa: E402
from superbuildtiger.db import connect  # noqa: E402
from superbuildtiger.releases import EngineReleaseCatalog  # noqa: E402
from superbuildtiger.store import Conflict, Forbidden, Invalid, NotFound, Store  # noqa: E402

FAST_POLICY = {"pbkdf2_iterations": 1000}


def strong_pw() -> str:
    return "Aa1!" + secrets.token_urlsafe(14)


def users_file(tmp: Path, **policy) -> UsersFile:
    uf = UsersFile(tmp / "auth" / "users.json")
    uf.save({"schema": USERS_SCHEMA, "policy": {**FAST_POLICY, **policy}, "users": []})
    return uf


class TestPasswordPolicyAndFile(unittest.TestCase):
    def setUp(self):
        self.tmp = Path(tempfile.mkdtemp())
        self.addCleanup(lambda: __import__("shutil").rmtree(self.tmp, ignore_errors=True))

    def test_hash_roundtrip_and_no_plaintext(self):
        pw = strong_pw()
        enc = hash_password(pw, 1000)
        self.assertTrue(enc.startswith("pbkdf2_sha256$1000$"))
        self.assertNotIn(pw, enc)
        self.assertTrue(verify_password(pw, enc))
        self.assertFalse(verify_password(pw + "x", enc))
        self.assertFalse(verify_password(pw, "garbage"))

    def test_policy_rules(self):
        self.assertTrue(check_password_policy("alice", "shrt1A!", {}))   # 7 chars: too short
        self.assertFalse(check_password_policy("alice", "Abcd123!", {}))  # 8 chars, 4 classes: ok
        self.assertTrue(check_password_policy("alice", "alllowercaseletters", {}))
        self.assertFalse(check_password_policy("alice", "qwertyui52", {}))   # letters + digits, 10 chars: ok
        self.assertTrue(check_password_policy("alice", "Xalice-Strong-99", {}))
        self.assertFalse(check_password_policy("alice", strong_pw(), {}))

    def test_users_file_mode_0600_history_and_refusals(self):
        uf = users_file(self.tmp)
        pw = strong_pw()
        info = uf.add_user("alice", pw, role="admin")
        self.assertNotIn("password_hash", info)
        mode = uf.path.stat().st_mode
        self.assertEqual(mode & 0o777, 0o600)
        raw = uf.path.read_text()
        self.assertNotIn(pw, raw)
        with self.assertRaises(PolicyError):
            uf.add_user("alice", strong_pw())
        with self.assertRaises(PolicyError):
            uf.add_user("Bad Name", strong_pw())
        with self.assertRaises(PolicyError):
            uf.add_user("bob", "weak")
        with self.assertRaises(PolicyError):
            uf.set_password("alice", pw)  # reuse refused
        uf.set_password("alice", strong_pw())
        self.assertEqual(uf.set_policy(min_character_classes=3, history=5)["min_character_classes"], 3)
        with self.assertRaises(PolicyError):
            uf.set_policy(min_length=6)
        os.chmod(uf.path, 0o644)
        with self.assertRaises(PermissionError):
            UsersFile(uf.path).load()

    def test_cli_user_add_reads_password_from_stdin_not_argv(self):
        path = self.tmp / "auth" / "users.json"
        users_file(self.tmp)
        pw = strong_pw()
        out = io.StringIO()
        with mock.patch("sys.stdin", io.StringIO(pw + "\n")), redirect_stdout(out):
            rc = cli_main(["user", "add", "opsadmin", "--role", "admin", "--password-stdin", "--users-file", str(path)])
        self.assertEqual(rc, 0)
        self.assertNotIn(pw, out.getvalue())
        self.assertEqual(UsersFile(path).get("opsadmin")["role"], "admin")
        err = io.StringIO()
        with mock.patch("sys.stdin", io.StringIO("weak\n")), redirect_stderr(err):
            self.assertEqual(cli_main(["user", "add", "weakling", "--password-stdin", "--users-file", str(path)]), 3)
        with redirect_stdout(io.StringIO()):
            self.assertEqual(cli_main(["user", "disable", "opsadmin", "--users-file", str(path)]), 0)
        self.assertTrue(UsersFile(path).get("opsadmin")["disabled"])

    def test_serve_refuses_without_users_file_or_external_bind(self):
        with self.assertRaises(SystemExit) as ctx:
            serve(str(self.tmp / "db.sqlite3"), str(self.tmp / "missing.json"), port=0)
        self.assertIn("user add", str(ctx.exception))
        users_file(self.tmp)
        with self.assertRaises(SystemExit):
            serve(str(self.tmp / "db.sqlite3"), str(self.tmp / "auth" / "users.json"), port=0)  # no users yet
        with self.assertRaises(SystemExit):
            serve(str(self.tmp / "db.sqlite3"), str(self.tmp / "auth" / "users.json"), host="0.0.0.0", port=0)


class TestPasswordFileAuth(unittest.TestCase):
    def setUp(self):
        self.tmp = Path(tempfile.mkdtemp())
        self.addCleanup(lambda: __import__("shutil").rmtree(self.tmp, ignore_errors=True))
        self.uf = users_file(self.tmp, lockout_threshold=3, lockout_minutes=15, session_idle_minutes=30, session_max_hours=8)
        self.pw = strong_pw()
        self.uf.add_user("alice", self.pw, role="user", can_create_customers=True)
        self.now = [__import__("time").time()]
        self.auth = PasswordFileAuth(self.uf, clock=lambda: self.now[0])

    def hdr(self, token):
        return {"Cookie": f"sbt_session={token}"}

    def test_login_session_logout(self):
        token, p = self.auth.login("alice", self.pw)
        self.assertEqual((p.id, p.role, p.authenticated_by), ("alice", "user", "password-file"))
        self.assertEqual(self.auth(self.hdr(token)).id, "alice")
        self.assertIsNone(self.auth({"Cookie": "sbt_session=forged"}))
        self.assertIsNone(self.auth({}))
        self.assertIn("HttpOnly", self.auth.cookie_header(token))
        self.assertIn("SameSite=Strict", self.auth.cookie_header(token))
        self.auth.logout(token)
        self.assertIsNone(self.auth(self.hdr(token)))

    def test_wrong_password_unknown_user_and_lockout(self):
        for _ in range(2):
            with self.assertRaises(AuthError) as ctx:
                self.auth.login("alice", "Wrong-Password-1!")
            self.assertEqual(ctx.exception.code, "INVALID_CREDENTIALS")
        with self.assertRaises(AuthError):
            self.auth.login("nobody", self.pw)
        with self.assertRaises(AuthError):
            self.auth.login("alice", "Wrong-Password-1!")  # 3rd failure -> locked
        with self.assertRaises(AuthError) as ctx:
            self.auth.login("alice", self.pw)
        self.assertEqual(ctx.exception.code, "ACCOUNT_LOCKED")
        self.now[0] += 16 * 60
        self.auth.login("alice", self.pw)

    def test_idle_and_max_session_expiry(self):
        token, _ = self.auth.login("alice", self.pw)
        self.now[0] += 29 * 60
        self.assertIsNotNone(self.auth(self.hdr(token)))
        self.now[0] += 31 * 60
        self.assertIsNone(self.auth(self.hdr(token)))
        token, _ = self.auth.login("alice", self.pw)
        for _ in range(20):  # keep active, but exceed max lifetime (8h)
            self.now[0] += 25 * 60
            self.auth(self.hdr(token))
        self.assertIsNone(self.auth(self.hdr(token)))

    def test_disabled_and_expired_password(self):
        token, _ = self.auth.login("alice", self.pw)
        self.uf.set_disabled("alice", True)
        self.assertIsNone(self.auth(self.hdr(token)))
        with self.assertRaises(AuthError):
            self.auth.login("alice", self.pw)
        self.uf.set_disabled("alice", False)
        self.now[0] = 4_000_000_000.0  # far beyond max_age_days
        with self.assertRaises(AuthError) as ctx:
            self.auth.login("alice", self.pw)
        self.assertEqual(ctx.exception.code, "PASSWORD_EXPIRED")


class TestHttpLogin(unittest.TestCase):
    def setUp(self):
        self.tmp = Path(tempfile.mkdtemp())
        self.addCleanup(lambda: __import__("shutil").rmtree(self.tmp, ignore_errors=True))
        uf = users_file(self.tmp)
        self.pw = strong_pw()
        uf.add_user("alice", self.pw, can_create_customers=True)
        self.conn = connect(":memory:")
        self.server = make_server(Store(self.conn), port=0, auth=PasswordFileAuth(uf), quiet=True)
        threading.Thread(target=self.server.serve_forever, daemon=True).start()

    def tearDown(self):
        self.server.shutdown()
        self.server.server_close()
        self.conn.close()

    def call(self, method, path, body=None, cookie=None):
        c = http.client.HTTPConnection("127.0.0.1", self.server.server_address[1], timeout=5)
        h = {"Content-Type": "application/json"} if body is not None else {}
        if cookie:
            h["Cookie"] = cookie
        c.request(method, path, body=json.dumps(body) if body is not None else None, headers=h)
        r = c.getresponse()
        data = r.read()
        c.close()
        return r.status, (json.loads(data) if data else None), dict(r.getheaders())

    def test_login_required_then_session_cookie_works(self):
        self.assertEqual(self.call("GET", "/healthz")[0], 200)
        self.assertEqual(self.call("GET", "/v1/customers")[0], 401)
        st, body, _ = self.call("POST", "/v1/auth/login", {"username": "alice", "password": "Nope-Nope-123!"})
        self.assertEqual((st, body["error"]), (401, "INVALID_CREDENTIALS"))
        st, body, h = self.call("POST", "/v1/auth/login", {"username": "alice", "password": self.pw})
        self.assertEqual(st, 200)
        self.assertNotIn(self.pw, json.dumps(body))
        cookie = h["Set-Cookie"].split(";")[0]
        self.assertIn("HttpOnly", h["Set-Cookie"])
        st, s, _ = self.call("GET", "/v1/auth/session", cookie=cookie)
        self.assertEqual((st, s["principal"]), (200, "alice"))
        self.assertEqual(self.call("POST", "/v1/customers", {"code": "A", "name": "A"}, cookie=cookie)[0], 201)
        self.call("POST", "/v1/auth/logout", {}, cookie=cookie)
        self.assertEqual(self.call("GET", "/v1/customers", cookie=cookie)[0], 401)
        rows = self.conn.execute("SELECT principal_id, action, outcome FROM audit_events WHERE target_kind='session' ORDER BY id").fetchall()
        self.assertEqual([tuple(r) for r in rows], [("alice", "login", "INVALID_CREDENTIALS"), ("alice", "login", "ok"), ("alice", "logout", "ok")])
        self.assertFalse(any(self.pw in str(tuple(r)) for r in self.conn.execute("SELECT * FROM audit_events")))

    def test_password_change_self_service(self):
        _, _, h = self.call("POST", "/v1/auth/login", {"username": "alice", "password": self.pw})
        cookie = h["Set-Cookie"].split(";")[0]
        _, _, h2 = self.call("POST", "/v1/auth/login", {"username": "alice", "password": self.pw})
        other = h2["Set-Cookie"].split(";")[0]
        st, s, _ = self.call("GET", "/v1/auth/session", cookie=cookie)
        self.assertEqual(s["password_policy"]["min_length"], 8)
        st, body, _ = self.call("POST", "/v1/auth/password", {"current_password": "Wrong-Pass-1!", "new_password": "Brand-New-9x!"}, cookie=cookie)
        self.assertEqual((st, body["error"]), (403, "INVALID_CREDENTIALS"))   # not 401: the UI must not log out
        st, body, _ = self.call("POST", "/v1/auth/password", {"current_password": self.pw, "new_password": "Ab1!x"}, cookie=cookie)
        self.assertEqual((st, body["error"]), (400, "PASSWORD_POLICY"))
        self.assertTrue(any("8 characters" in x for x in body["problems"]), body)
        st, body, _ = self.call("POST", "/v1/auth/password", {"current_password": self.pw, "new_password": "Brand-New-9x!"}, cookie=cookie)
        self.assertEqual((st, body["changed"]), (200, True))
        self.assertEqual(self.call("GET", "/v1/auth/session", cookie=cookie)[0], 200)      # this session kept
        self.assertEqual(self.call("GET", "/v1/auth/session", cookie=other)[0], 401)       # other sessions ended
        self.assertEqual(self.call("POST", "/v1/auth/login", {"username": "alice", "password": self.pw})[0], 401)
        self.assertEqual(self.call("POST", "/v1/auth/login", {"username": "alice", "password": "Brand-New-9x!"})[0], 200)
        st, body, _ = self.call("POST", "/v1/auth/password", {"current_password": "Brand-New-9x!", "new_password": "Brand-New-9x!"}, cookie=cookie)
        self.assertEqual(st, 400)                                                          # must differ from the current one
        st, body, _ = self.call("POST", "/v1/auth/password", {"current_password": "Brand-New-9x!", "new_password": "qwertyui52"}, cookie=cookie)
        self.assertEqual(st, 200, body)                                                    # 8+ chars, letters + digits is enough
        self.assertFalse(any("Brand-New-9x!" in str(tuple(r)) for r in self.conn.execute("SELECT * FROM audit_events")))

    def test_expired_password_can_be_changed_without_session(self):
        st, body, _ = self.call("POST", "/v1/auth/password", {"username": "alice", "current_password": self.pw, "new_password": "Brand-New-9x!"})
        self.assertEqual(st, 200)
        st, body, _ = self.call("POST", "/v1/auth/password", {"username": "alice", "current_password": "bad", "new_password": "Brand-New-9y!"})
        self.assertEqual(st, 403)

    def test_engine_release_catalog_route(self):
        _, _, h = self.call("POST", "/v1/auth/login", {"username": "alice", "password": self.pw})
        st, cat, _ = self.call("GET", "/v1/catalog/engine-releases/kubespray", cookie=h["Set-Cookie"].split(";")[0])
        self.assertEqual(st, 200)
        self.assertEqual(cat["policy"]["pinned_tag"], "v2.31.0")


ALICE = Principal("alice", can_create_customers=True)
BOB = Principal("bob", can_create_customers=True)
ADMIN = Principal("root", role="admin", can_create_customers=True)


def design(**over):
    d = {"name": "prod-a", "engine": "kubespray", "os": "Ubuntu", "os_release": "24.04", "arch": "amd64",
         "nodes": {"control_plane": 3, "workers": 2}, "csi": "unknown", "bastion_nfs_validation": True,
         "networks": [{"id": "mgmt", "purpose": "management", "vlan_mode": "tagged", "vlan_id": 110, "subnet": "10.0.0.0/24",
                       "attachments": [{"node_id": "cp-01", "interface": "ens192", "ip_cidr": "10.0.0.11/24"}]}]}
    d.update(over)
    return d


class StoreCase(unittest.TestCase):
    def setUp(self):
        self.conn = connect(":memory:")
        self.addCleanup(self.conn.close)
        self.s = Store(self.conn)

    def cluster(self, p=ALICE, code="ACME"):
        cu = self.s.create_customer(p, {"code": code, "name": code})
        site = self.s.create_site(p, cu["id"], {"name": "IDC"})
        prj = self.s.create_project(p, cu["id"], {"name": "P", "code": code + "-P1"})
        svc = self.s.create_service(p, prj["id"], {"name": "S"})
        b = self.s.create_bastion(p, site["id"], {"name": "B"})
        cl = self.s.create_cluster(p, svc["id"], {"name": "prod-a", "site_id": site["id"], "bastion_id": b["id"]})
        return cu, cl, b


class TestRolesAndGrants(StoreCase):
    def test_viewer_is_read_only_editor_can_write(self):
        cu, cl, b = self.cluster()
        self.s.set_grant(ALICE, cu["id"], {"principal_id": "bob", "role": "viewer"})
        self.assertEqual(self.s.get_cluster(BOB, cl["id"])["id"], cl["id"])
        self.assertEqual([c["access_role"] for c in self.s.list_customers(BOB)], ["viewer"])
        with self.assertRaises(Forbidden):
            self.s.save_draft(BOB, cl["id"], {"base_revision": 0, "design": design()})
        with self.assertRaises(Forbidden):
            self.s.update_bastion(BOB, b["id"], {"host_fqdn": "10.0.0.5"})
        with self.assertRaises(Forbidden):
            self.s.set_grant(BOB, cu["id"], {"principal_id": "bob", "role": "owner"})
        self.s.set_grant(ALICE, cu["id"], {"principal_id": "bob", "role": "editor"})
        self.assertEqual(self.s.save_draft(BOB, cl["id"], {"base_revision": 0, "design": design()})["revision"], 1)
        with self.assertRaises(Conflict):
            self.s.set_grant(ALICE, cu["id"], {"principal_id": "alice", "role": None})  # last owner
        self.s.set_grant(ALICE, cu["id"], {"principal_id": "bob", "role": None})
        with self.assertRaises(NotFound):
            self.s.get_cluster(BOB, cl["id"])

    def test_admin_sees_every_customer_but_bastion_isolation_still_holds(self):
        cu_a, cl_a, b_a = self.cluster(ALICE, "A")
        cu_b, cl_b, b_b = self.cluster(BOB, "B")
        self.assertEqual({c["code"] for c in self.s.list_customers(ADMIN)}, {"A", "B"})
        with self.assertRaises(Invalid):
            self.s.update_cluster(ADMIN, cl_a["id"], {"bastion_id": b_b["id"]})

    def test_bastion_patch(self):
        cu, cl, b = self.cluster()
        got = self.s.update_bastion(ALICE, b["id"], {"host_fqdn": "bastion.example.internal", "nfs_export": ""})
        self.assertEqual((got["host_fqdn"], got["nfs_export"]), ("bastion.example.internal", "/playcecloud/data/nfsshare"))
        with self.assertRaises(Invalid):
            self.s.update_bastion(ALICE, b["id"], {"vlan_id": 10})


class TestReleasePolicy(StoreCase):
    def test_catalog_policy_latest_minus_one_and_six_retained(self):
        cat = EngineReleaseCatalog.load("kubespray")
        self.assertEqual(cat.latest["tag"], "v2.32.0")
        self.assertEqual(cat.pinned["tag"], "v2.31.0")
        self.assertEqual([r["tag"] for r in cat.retained], ["v2.32.0", "v2.31.0", "v2.30.0", "v2.29.1", "v2.28.1", "v2.27.1"])
        for r in cat.lines:
            self.assertRegex(r["commit"], r"^[0-9a-f]{40}$")
        self.assertEqual(cat.resolve("").role, "pinned-default")
        self.assertEqual(cat.resolve("승인 릴리스 미지정").line["tag"], "v2.31.0")
        self.assertEqual(cat.resolve("v2.27.1").role, "retained")
        self.assertEqual(cat.resolve("2.32").line["tag"], "v2.32.0")
        self.assertFalse(cat.resolve("v2.26.1").ok)
        self.assertFalse(cat.resolve("v2.30.9").ok)
        self.assertFalse(cat.resolve("latest").ok)

    def test_policy_is_data_driven(self):
        data = json.loads((ROOT / "catalog/kubespray-releases.json").read_text())
        data["lines"].insert(0, {"line": "2.33", "tag": "v2.33.0", "commit": "0" * 40, "kubernetes_minors": ["1.37"]})
        cat = EngineReleaseCatalog(data)
        self.assertEqual(cat.pinned["tag"], "v2.32.0")
        self.assertNotIn("v2.27.1", [r["tag"] for r in cat.retained])

    def build(self, **over):
        cu, cl, b = self.cluster()
        self.s.save_draft(ALICE, cl["id"], {"base_revision": 0, "confirmed": True, "wizard_step": 12, "design": design(**over)})
        return self.s.create_build_plan(ALICE, {"cluster_id": cl["id"]})

    def test_build_plan_defaults_to_pinned_release(self):
        job = self.build()
        er = job["engine_release"]
        self.assertEqual((er["tag"], er["role"], er["resolved"]), ("v2.31.0", "pinned-default", True))
        codes = {x["code"] for x in job["install_blockers"]}
        self.assertIn("ENGINE_RELEASE_NOT_VERIFIED", codes)
        self.assertIn("v1.35.4", next(x["message"] for x in job["install_blockers"] if x["code"] == "KUBERNETES_VERSION_NOT_PINNED"))
        dl = self.s.download_build_plan(ALICE, job["job_id"])
        self.assertEqual(len(dl["requirements"]["retention"]["policy"]["retained_tags"]), 6)
        self.assertEqual(dl["plan"]["engine_release"]["commit"], "1c9add48975060f45396b34d8e022c30d7f80dab")

    def test_out_of_window_release_and_k8s_mismatch_block(self):
        self.assertEqual(self.build(engine_release="v2.26.1")["state"], "BLOCKED")
        self.setUp()
        job = self.build(engine_release="v2.31.0", kubernetes_version="v1.36.1")
        self.assertEqual(job["state"], "BLOCKED")
        self.assertTrue(any("not provided by v2.31.0" in e for e in job["errors"]))
        self.setUp()
        self.assertEqual(self.build(engine_release="v2.32.0", kubernetes_version="v1.36.1")["state"], "PLAN_ONLY_NOT_READY_FOR_INSTALL")

    def test_non_kubespray_engine_has_no_release_catalog(self):
        self.assertIsNone(self.build(engine="kubeadm")["engine_release"])


MOCK_SPEC = {"cluster": "prod-a", "customer": "고객사 A", "project": "차세대", "projectCode": "ACME-P001", "service": "플랫폼",
             "year": "2027", "context": "acme-prod-a", "engine": "kubespray", "os": "Ubuntu 24.04", "arch": "amd64", "cp": 3,
             "workers": 2, "storage": "unknown", "bastionNfs": True, "kubesprayVersion": "v2.30.0", "cpCpu": 8,
             "physicalNetworks": [{"id": "n1", "role": "management", "cidr": "10.0.0.0/24", "vlanMode": "tagged", "vlan": "110",
                                   "nodeAttachments": [{"node": "cp-01", "interface": "ens192", "ip": "10.0.0.11/24"}]}]}
IMPORT = {"customer": {"code": "ACME", "name": "고객사 A", "site": "판교 IDC"}, "bastion": {"ref": "BST-001", "name": "공용 Bastion"}, "spec": MOCK_SPEC}


class TestWorkspace(StoreCase):
    def test_roundtrip_server_ids_ui_state_and_dedupe(self):
        imp = self.s.import_mockup(ALICE, IMPORT)
        d1 = self.s.save_draft(ALICE, imp["cluster_id"], {"base_revision": 0, "format": "mockup-v0.8", "mockup_spec": MOCK_SPEC,
                                                          "ui_state": {"done": [0, 1, 2], "step": 3}})
        same = self.s.save_draft(ALICE, imp["cluster_id"], {"base_revision": 1, "format": "mockup-v0.8", "mockup_spec": MOCK_SPEC,
                                                            "ui_state": {"done": [2, 1, 0], "step": 3}})
        self.assertTrue(same["unchanged"])
        self.assertEqual(same["revision"], d1["revision"])
        self.assertEqual(d1["design"]["engine_release"], "v2.30.0")
        ws = self.s.workspace_mockup(ALICE)
        self.assertEqual([c["id"] for c in ws["customers"]], [imp["customer_id"]])
        self.assertEqual(ws["bastions"][0]["id"], imp["bastion_id"])
        c = ws["clusters"][0]
        self.assertEqual(c["uid"], imp["cluster_id"])
        self.assertEqual((c["done"], c["step"], c["revision"]), ([0, 1, 2], 3, 1))
        self.assertEqual(c["spec"]["customerId"], imp["customer_id"])
        self.assertEqual(c["spec"]["bastionRef"], imp["bastion_id"])
        self.assertEqual(c["spec"]["cpCpu"], 8)
        self.assertEqual(self.s.workspace_mockup(BOB)["customers"], [])
        with self.assertRaises(Invalid):
            self.s.save_draft(ALICE, imp["cluster_id"], {"base_revision": 1, "design": design(), "ui_state": {"done": [99], "step": 0}})

    def test_import_with_server_ids_updates_in_place(self):
        imp = self.s.import_mockup(ALICE, IMPORT)
        renamed = json.loads(json.dumps(IMPORT))
        renamed["cluster_id"] = imp["cluster_id"]
        renamed["bastion"]["ref"] = imp["bastion_id"]
        renamed["spec"].update({"cluster": "prod-renamed", "service": "결제"})
        imp2 = self.s.import_mockup(ALICE, renamed)
        self.assertEqual((imp2["cluster_id"], imp2["bastion_id"]), (imp["cluster_id"], imp["bastion_id"]))
        cl = self.s.get_cluster(ALICE, imp["cluster_id"])
        self.assertEqual(cl["name"], "prod-renamed")
        self.assertNotEqual(cl["service_id"], imp["service_id"])
        self.assertEqual(len(self.s.workspace_mockup(ALICE)["clusters"]), 1)
        foreign = json.loads(json.dumps(IMPORT))
        foreign["customer"]["code"] = "OTHER"
        foreign["cluster_id"] = imp["cluster_id"]
        with self.assertRaises(Invalid):
            self.s.import_mockup(ALICE, foreign)

    def test_viewer_cannot_import_into_customer(self):
        imp = self.s.import_mockup(ALICE, IMPORT)
        self.s.set_grant(ALICE, imp["customer_id"], {"principal_id": "bob", "role": "viewer"})
        with self.assertRaises(Forbidden):
            self.s.import_mockup(BOB, IMPORT)


if __name__ == "__main__":
    unittest.main()
