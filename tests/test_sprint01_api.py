"""Sprint 01 HTTP tests (loopback only), UI bridge static checks and no-live-operation guards."""
import http.client
import json
import os
import re
import shutil
import socket
import subprocess
import sys
import tempfile
import threading
import unittest
from pathlib import Path
from unittest import mock

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "src"))
from superbuildtiger.api import make_server, openapi_document  # noqa: E402
from superbuildtiger.auth import Principal  # noqa: E402
from superbuildtiger.db import connect  # noqa: E402
from superbuildtiger.store import Store  # noqa: E402

MOCKUP = ROOT / "mockups/playce-installer-mockup-v0.8.html"

# Test-only fake principal injection (explicit dependency; NOT part of the product server).
FAKE = {"alice": Principal("alice", can_create_customers=True), "bob": Principal("bob", can_create_customers=True)}


def fake_provider(headers):
    return FAKE.get(headers.get("X-Test-Principal", "alice"))


MOCKUP_SPEC = {
    "customer": "고객사 A", "customerId": "CUST-0001", "project": "차세대 인프라 구축", "projectCode": "ACME-A-P001",
    "service": "플랫폼 서비스", "year": "2027", "cluster": "prod-a", "context": "acme-a-prod-a", "engine": "kubespray",
    "installMode": "airgap", "os": "Ubuntu 24.04", "arch": "amd64", "cp": 3, "workers": 2, "networkNodes": 0,
    "infraNodes": 0, "apiEndpoint": "", "storage": "unknown", "bastionNfs": True, "monitor": "full", "metrics": True,
    "gateway": True, "bundle": "selected", "bastionRef": "BST-001", "cpCpu": 8,
    "physicalNetworks": [
        {"id": "v7-n1", "role": "management", "name": "Management Network", "cidr": "10.10.10.0/24", "gateway": "10.10.10.1",
         "mtu": 1500, "vlanMode": "tagged", "vlan": "110", "switchName": "TOR-01",
         "nodeAttachments": [{"node": "cp-01", "interface": "ens192", "bond": "", "vlanInterface": "ens192.110",
                              "ip": "10.10.10.11/24", "switchPort": "Eth1/1"}]},
        {"id": "v7-n2", "role": "api", "name": "API Network", "cidr": "10.10.20.0/24", "gateway": "10.10.20.1",
         "mtu": 1500, "vlanMode": "tagged", "vlan": "120", "switchName": "TOR-02",
         "nodeAttachments": [{"node": "cp-01", "interface": "ens224", "bond": "", "vlanInterface": "ens224.120",
                              "ip": "10.10.20.11/24", "switchPort": "Eth1/9"}]},
    ],
}
IMPORT = {"customer": {"code": "ACME-A", "name": "고객사 A", "site": "판교 IDC"},
          "bastion": {"ref": "BST-001", "name": "공용 Bastion A", "host": None, "nfs_export": "/playcecloud/data/nfsshare"},
          "spec": MOCKUP_SPEC}


class ApiCase(unittest.TestCase):
    def setUp(self):
        self.conn = connect(":memory:")
        self.server = make_server(Store(self.conn), port=0, provider=fake_provider, quiet=True)
        self.port = self.server.server_address[1]
        self.thread = threading.Thread(target=self.server.serve_forever, daemon=True)
        self.thread.start()

    def tearDown(self):
        self.server.shutdown()
        self.server.server_close()
        self.conn.close()

    def call(self, method, path, body=None, who="alice", headers=None, raw=None):
        c = http.client.HTTPConnection("127.0.0.1", self.port, timeout=5)
        h = {"X-Test-Principal": who}
        data = None
        if body is not None or raw is not None:
            data = raw if raw is not None else json.dumps(body).encode("utf-8")
            h["Content-Type"] = "application/json"
        h.update(headers or {})
        c.request(method, path, body=data, headers=h)
        r = c.getresponse()
        payload = r.read()
        c.close()
        try:
            parsed = json.loads(payload.decode("utf-8")) if payload else None
        except (UnicodeDecodeError, json.JSONDecodeError):
            parsed = payload
        return r.status, parsed, dict(r.getheaders())


class TestHttpApi(ApiCase):
    def test_healthz_and_openapi(self):
        st, body, _ = self.call("GET", "/healthz")
        self.assertEqual(st, 200)
        self.assertEqual(body["mode"], "PLAN_AND_BUNDLE")
        self.assertEqual(body["bind"], "loopback-only")
        st, doc, _ = self.call("GET", "/openapi.json")
        self.assertEqual(st, 200)
        self.assertIn("/v1/build-plans/{jobId}/download", doc["paths"])

    def test_crud_hierarchy_and_validation(self):
        st, cu, _ = self.call("POST", "/v1/customers", {"code": "C1", "name": "고객1"})
        self.assertEqual(st, 201)
        self.assertEqual(self.call("POST", "/v1/customers", {"code": "C1", "name": "dup"})[0], 409)
        self.assertEqual(self.call("POST", "/v1/customers", {"name": "no code"})[0], 422)
        st, site, _ = self.call("POST", f"/v1/customers/{cu['id']}/sites", {"name": "판교"})
        st, prj, _ = self.call("POST", f"/v1/customers/{cu['id']}/projects", {"name": "사업", "code": "P1", "build_year": 2027})
        st, svc, _ = self.call("POST", f"/v1/projects/{prj['id']}/services", {"name": "결제"})
        st, bst, _ = self.call("POST", f"/v1/sites/{site['id']}/bastions", {"name": "공용"})
        self.assertEqual(st, 201)
        self.assertEqual(self.call("POST", f"/v1/sites/{site['id']}/bastions", {"name": "x", "vlan_id": 10})[0], 422)
        ids = []
        for name in ("prod-a", "prod-b"):
            st, cl, _ = self.call("POST", f"/v1/services/{svc['id']}/clusters",
                                  {"name": name, "site_id": site["id"], "bastion_id": bst["id"]})
            self.assertEqual(st, 201)
            ids.append(cl["id"])
        st, b, _ = self.call("GET", f"/v1/bastions/{bst['id']}")
        self.assertEqual(sorted(b["referenced_by_clusters"]), sorted(ids))
        self.assertEqual(len(self.call("GET", f"/v1/services/{svc['id']}/clusters")[1]["items"]), 2)
        st, audit, _ = self.call("GET", f"/v1/customers/{cu['id']}/audit-events")
        self.assertGreaterEqual(len(audit["items"]), 7)

    def test_customer_isolation_over_http(self):
        st, a, _ = self.call("POST", "/v1/customers", {"code": "A", "name": "A"}, who="alice")
        self.call("POST", "/v1/customers", {"code": "B", "name": "B"}, who="bob")
        st, lst, _ = self.call("GET", "/v1/customers", who="bob")
        self.assertEqual([c["code"] for c in lst["items"]], ["B"])
        self.assertEqual(self.call("GET", f"/v1/customers/{a['id']}", who="bob")[0], 404)
        self.assertEqual(self.call("POST", f"/v1/customers/{a['id']}/sites", {"name": "x"}, who="bob")[0], 404)

    def test_draft_etag_if_match_and_conflict(self):
        st, imp, _ = self.call("POST", "/v1/imports/mockup-v0.8", IMPORT)
        self.assertEqual(st, 200)
        path = f"/v1/clusters/{imp['cluster_id']}/draft"
        self.assertEqual(self.call("GET", path)[0], 404)
        st, d1, h = self.call("PUT", path, {"format": "mockup-v0.8", "mockup_spec": MOCKUP_SPEC}, headers={"If-Match": '"0"'})
        self.assertEqual(st, 201)
        self.assertEqual(h["ETag"], '"1"')
        st, same, _ = self.call("POST", path, {"base_revision": 1, "format": "mockup-v0.8", "mockup_spec": MOCKUP_SPEC})
        self.assertEqual((same["revision"], same["unchanged"]), (1, True))  # identical content is deduplicated
        st, d2, _ = self.call("POST", path, {"base_revision": 1, "format": "mockup-v0.8", "mockup_spec": {**MOCKUP_SPEC, "workers": 3}})
        self.assertEqual((d2["revision"], d2["unchanged"]), (2, False))
        st, err, _ = self.call("PUT", path, {"format": "mockup-v0.8", "mockup_spec": {**MOCKUP_SPEC, "workers": 4}}, headers={"If-Match": '"1"'})
        self.assertEqual(st, 409)
        self.assertEqual(err["error"], "REVISION_CONFLICT")
        self.assertEqual(err["details"]["current_revision"], 2)
        st, got, h = self.call("GET", path + "?revision=1")
        self.assertEqual((st, got["revision"], h["ETag"]), (200, 1, '"1"'))
        st, revs, _ = self.call("GET", f"/v1/clusters/{imp['cluster_id']}/revisions")
        self.assertEqual(len(revs["planned"]), 2)
        self.assertIsNone(revs["applied"])

    def test_import_is_idempotent_and_reuses_shared_bastion(self):
        st, a, _ = self.call("POST", "/v1/imports/mockup-v0.8", IMPORT)
        st, a2, _ = self.call("POST", "/v1/imports/mockup-v0.8", IMPORT)
        self.assertEqual(a, a2)
        second = json.loads(json.dumps(IMPORT))
        second["spec"]["cluster"] = "prod-b"
        st, b, _ = self.call("POST", "/v1/imports/mockup-v0.8", second)
        self.assertEqual(b["bastion_id"], a["bastion_id"])
        self.assertNotEqual(b["cluster_id"], a["cluster_id"])
        # Another principal cannot hijack an existing customer code.
        self.assertEqual(self.call("POST", "/v1/imports/mockup-v0.8", IMPORT, who="bob")[0], 404)

    # Sprint test 8 (API half; browser half in scripts/e2e_build_plan_ui.mjs)
    def test_step12_confirm_build_plan_and_download(self):
        st, imp, _ = self.call("POST", "/v1/imports/mockup-v0.8", IMPORT)
        path = f"/v1/clusters/{imp['cluster_id']}/draft"
        self.call("POST", path, {"base_revision": 0, "confirmed": False, "wizard_step": 6, "format": "mockup-v0.8", "mockup_spec": MOCKUP_SPEC})
        st, err, _ = self.call("POST", "/v1/build-plans", {"cluster_id": imp["cluster_id"]})
        self.assertEqual((st, err["error"]), (409, "DRAFT_NOT_CONFIRMED"))
        st, d, _ = self.call("POST", path, {"base_revision": 1, "confirmed": True, "wizard_step": 12, "format": "mockup-v0.8", "mockup_spec": MOCKUP_SPEC})
        self.assertTrue(d["confirmed"])
        st, job, h = self.call("POST", "/v1/build-plans", {"cluster_id": imp["cluster_id"], "spec_revision": d["revision"],
                                                           "operation": "install", "bundle_mode": "selected", "dry_run": True})
        self.assertEqual(st, 202)
        self.assertEqual(h["Location"], f"/v1/build-plans/{job['job_id']}")
        self.assertEqual(job["state"], "PLAN_ONLY_NOT_READY_FOR_INSTALL")
        self.assertFalse(job["bundle_installable"])
        self.assertEqual(job["storage_source"]["label"], "Bastion NFS (검증 전용)")
        self.assertIn("HA_API_VIP_UNRESOLVED", [b["code"] for b in job["install_blockers"]])
        st, again, _ = self.call("GET", job["links"]["self"])
        self.assertEqual(again["job_id"], job["job_id"])
        st, dl, h = self.call("GET", job["links"]["download"])
        self.assertEqual(st, 200)
        self.assertIn("attachment", h["Content-Disposition"])
        self.assertIn("PLAN-ONLY", h["Content-Disposition"])
        self.assertEqual(dl["package_kind"], "PLAN_ONLY")
        self.assertFalse(dl["bundle_installable"])
        self.assertEqual(len(dl["approved_spec_snapshot"]["cluster"]["networks"]), 2)
        self.assertEqual(self.call("GET", job["links"]["self"], who="bob")[0], 404)
        self.assertEqual(self.call("GET", job["links"]["download"], who="bob")[0], 404)

    def test_request_hardening(self):
        st, _, _ = self.call("POST", "/v1/customers", raw=b"code=x", headers={"Content-Type": "application/x-www-form-urlencoded"})
        self.assertEqual(st, 415)
        st, _, _ = self.call("POST", "/v1/customers", {"code": "X", "name": "x"}, headers={"Origin": "http://evil.example"})
        self.assertEqual(st, 403)
        st, _, _ = self.call("GET", "/healthz", headers={"Host": "attacker.example:8765"})
        self.assertEqual(st, 421)
        st, _, _ = self.call("POST", "/v1/customers", raw=b"{not json")
        self.assertEqual(st, 400)
        st, _, h = self.call("GET", "/v1/customers")
        self.assertNotIn("Access-Control-Allow-Origin", h)
        st, _, _ = self.call("GET", "/../../etc/passwd")
        self.assertEqual(st, 404)
        st, _, _ = self.call("GET", "/mockups/../src/superbuildtiger/api.py")
        self.assertEqual(st, 404)
        st, _, _ = self.call("POST", "/v1/build-plans", {"cluster_id": "CLU-NOPE"}, who="nobody")
        self.assertEqual(st, 401)

    def test_ui_served_from_same_origin(self):
        st, _, h = self.call("GET", "/")
        self.assertEqual(st, 302)
        c = http.client.HTTPConnection("127.0.0.1", self.port, timeout=5)
        c.request("GET", h["Location"])
        r = c.getresponse()
        html = r.read().decode("utf-8")
        c.close()
        self.assertEqual(r.status, 200)
        self.assertIn("window.PlayceBuilder", html)                       # v0.9 builder is the default page
        c = http.client.HTTPConnection("127.0.0.1", self.port, timeout=5)
        c.request("GET", "/mockups/playce-installer-mockup-v0.8.html")    # v0.8 baseline still served
        r = c.getresponse()
        self.assertIn("v9-api-panel", r.read().decode("utf-8"))
        c.close()


class TestBindAndLiveOperations(unittest.TestCase):
    def test_non_loopback_bind_refused(self):
        conn = connect(":memory:")
        self.addCleanup(conn.close)
        for host in ("0.0.0.0", "192.168.0.10", "::"):
            with self.subTest(host=host), self.assertRaises(SystemExit):
                make_server(Store(conn), host=host, port=0)

    # Sprint test 9
    def test_full_flow_spawns_no_process_and_opens_no_outbound_socket(self):
        boom = mock.Mock(side_effect=AssertionError("live process/network operation attempted"))
        real_create = socket.create_connection
        outbound = []

        def guard_conn(addr, *a, **k):
            if addr[0] not in ("127.0.0.1", "localhost", "::1"):
                outbound.append(addr)
                raise AssertionError(f"outbound connection to {addr}")
            return real_create(addr, *a, **k)

        with mock.patch.object(subprocess, "Popen", boom), mock.patch.object(subprocess, "run", boom), \
                mock.patch.object(os, "system", boom), mock.patch.object(socket, "create_connection", guard_conn):
            case = TestHttpApi("test_step12_confirm_build_plan_and_download")
            result = unittest.TestResult()
            case.run(result)
        self.assertTrue(result.wasSuccessful(), result.errors + result.failures)
        boom.assert_not_called()
        self.assertEqual(outbound, [])

    def test_source_has_no_live_execution_primitives(self):
        forbidden = re.compile(r"\b(subprocess|paramiko|fabric|os\.system|os\.popen|pty\.spawn|urllib\.request|requests\.|ansible_runner|kubernetes\.client)\b")
        # ADR 0007 allowlist: the internet build-host tool and the installer that runs on the site Bastion.
        allowed = {ROOT / "src/superbuildtiger/builder.py", ROOT / "src/superbuildtiger/imagefetch.py",
                   ROOT / "src/superbuildtiger/bundle_templates/installer/playce_installer.py"}
        for f in sorted((ROOT / "src/superbuildtiger").rglob("*.py")):
            if f in allowed:
                continue
            text = f.read_text(encoding="utf-8")
            with self.subTest(file=f.name):
                self.assertIsNone(forbidden.search(text), f"{f}: {forbidden.search(text)}")

    def test_cli_install_upgrade_still_refused(self):
        from superbuildtiger.cli import main
        self.assertEqual(main(["install"]), 5)
        self.assertEqual(main(["upgrade"]), 5)


class TestBuilderUiStatic(unittest.TestCase):
    html = (ROOT / "mockups/playce-builder-v0.9.html").read_text(encoding="utf-8")

    def test_no_remote_endpoints_or_browser_credential_storage(self):
        script = self.html.split("<script>", 1)[1]
        self.assertNotRegex(script, r"https?://(?!127\.0\.0\.1|www\.w3\.org/2000/svg)[a-z]")   # SVG namespace is not a request
        self.assertNotRegex(script, r"(localStorage|sessionStorage|document\.cookie)")

    def test_requested_screens_present(self):
        for marker in ("고객사 관리", "고객사 추가", "고객사 없음", "Cluster 상세 정보 선입력", "Installer 생성 이력 (전체)",
                       "클러스터 이름", "kubeconfig context 이름", "구축연도", "Kubernetes Network", "NFS-CSI",
                       "설치 확인·성능 시험 방법", "/v1/bundles", "Deploy Node 추가", "topoSVG", "linesFor"):
            with self.subTest(marker=marker):
                self.assertIn(marker, self.html)
        for gone in ("로컬 Build Plan API", "Installer 제작 절차", "운영환경", "클러스터 ID"):
            with self.subTest(gone=gone):
                self.assertNotIn(gone, self.html)


class TestUiBridgeStatic(unittest.TestCase):
    html = MOCKUP.read_text(encoding="utf-8")

    def test_v08_features_preserved(self):
        for marker in ("v7-customer-select", "v7-bastion-list", "v7-network-card", "v8-builder-nav", "v8-build-now",
                       "v8-export-plan", "v8-runner-after-build", "view-upgrade", "renderDiagrams", "확정 · Installer 생성 화면으로"):
            with self.subTest(marker=marker):
                self.assertIn(marker, self.html)

    def test_bridge_uses_plan_only_api_and_labels(self):
        for marker in ("/v1/imports/mockup-v0.8", "/v1/build-plans", "/draft", "base_revision", "dry_run:true",
                       "PLAN_ONLY_NOT_READY_FOR_INSTALL", "bundle_installable=false", "REAL_BUNDLE_GENERATED=false",
                       "v9-download-plan", "v9-storage-source"):
            with self.subTest(marker=marker):
                self.assertIn(marker, self.html)
        bridge = self.html.split("v0.9 Sprint 01: local Build Plan API bridge", 1)[1]
        self.assertNotRegex(bridge, r"https?://(?!127\.0\.0\.1)[a-z]")  # no remote endpoints
        self.assertNotRegex(bridge, r"localStorage\s*\.")  # bridge never writes browser storage itself
        self.assertNotRegex(bridge, r"(sessionStorage|document\.cookie)")  # session stays in HttpOnly cookie
        for marker in ("/v1/auth/login", "/v1/workspace/mockup-v0.8", "loadWorkspace", "REVISION_CONFLICT",
                       "/v1/catalog/engine-releases/kubespray", "ui_state"):
            self.assertIn(marker, bridge)

    @unittest.skipUnless(shutil.which("node"), "node not installed")
    def test_inline_scripts_parse(self):
        scripts = re.findall(r"<script>(.*?)</script>", self.html, re.S)
        self.assertGreaterEqual(len(scripts), 7)
        with tempfile.TemporaryDirectory() as tmp:
            for i, sc in enumerate(scripts):
                f = Path(tmp) / f"s{i}.js"
                f.write_text(sc, encoding="utf-8")
                r = subprocess.run(["node", "--check", str(f)], capture_output=True, text=True)
                self.assertEqual(r.returncode, 0, f"script {i}: {r.stderr[:400]}")


class TestDocsInSync(unittest.TestCase):
    # Sprint test 10
    def test_api_contract_documents_every_implemented_route(self):
        contract = (ROOT / "docs/11-api-contract.md").read_text(encoding="utf-8")
        for path in openapi_document()["paths"]:
            with self.subTest(path=path):
                self.assertTrue(path in contract, f"{path} missing from docs/11-api-contract.md")
        readme = (ROOT / "README.md").read_text(encoding="utf-8")
        self.assertTrue("superbuildtiger.cli serve" in readme, "README must document the serve command")


if __name__ == "__main__":
    unittest.main()
