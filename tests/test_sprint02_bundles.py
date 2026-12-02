"""Sprint 02: installable Kubespray bundles (readiness gate, rendering, air-gap assets, API download).

Uses a tiny synthetic asset store (fake tarballs with real SHA-256) — nothing is downloaded and
nothing is executed against any host. `install.sh verify` is run for real inside the extracted
bundle because it only checks checksums.
"""
import hashlib
import http.client
import io
import json
import os
import secrets
import shutil
import subprocess
import sys
import tarfile
import tempfile
import threading
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
# installer code under test must never touch the real /etc/hosts
os.environ["PLAYCE_HOSTS_FILE"] = str(Path(tempfile.mkdtemp(prefix="sbt-hosts-")) / "hosts")
sys.path.insert(0, str(ROOT / "src"))
from superbuildtiger.api import make_server  # noqa: E402
from superbuildtiger.assets import AssetStore  # noqa: E402
from superbuildtiger.auth import Principal  # noqa: E402
from superbuildtiger.bundle import kube_version_value, render_offline, split_endpoint, to_yaml  # noqa: E402
from superbuildtiger.db import connect  # noqa: E402
from superbuildtiger.importers import from_mockup_v08  # noqa: E402
from superbuildtiger.store import Conflict, Forbidden, Store  # noqa: E402

ALICE = Principal("alice", can_create_customers=True)
BOB = Principal("bob")

OFFLINE_SAMPLE = """---
## Global Offline settings
# registry_host: "myprivateregisry.com"
# files_repo: "http://myprivatehttpd"
# ubuntu_repo: "http://myinternalubunturepo"
# kube_image_repo: "{{ registry_host }}"
# quay_image_repo: "{{ registry_host }}"
# kubeadm_download_url: "{{ files_repo }}/dl.k8s.io/release/v{{ kube_version }}/bin/linux/{{ image_arch }}/kubeadm"
# github_url: "https://my_github_proxy"
"""

NODES = [{"name": "cp-01", "ip": "10.0.0.11", "roles": ["control-plane"]},
         {"name": "cp-02", "ip": "10.0.0.12", "roles": ["control-plane"]},
         {"name": "cp-03", "ip": "10.0.0.13", "roles": ["control-plane"]},
         {"name": "wk-01", "ip": "10.0.0.21", "roles": ["worker"]},
         {"name": "wk-02", "ip": "10.0.0.22", "roles": ["worker"]}]


def design(**over):
    d = {"name": "prod-a", "engine": "kubespray", "mode": "airgap", "os": "Ubuntu", "os_release": "24.04", "arch": "amd64",
         "nodes": {"control_plane": 3, "workers": 2}, "csi": "unknown", "cni": "cilium", "addons": ["metrics-server", "monitoring"],
         "pod_cidr": "10.233.64.0/18", "service_cidr": "10.233.0.0/18", "networks": [],
         "inventory": {"ssh_user": "playce", "nodes": NODES}}
    d.update(over)
    return d


def make_asset_set(root: Path, release="v2.31.0", arch="amd64", kube="1.35.4") -> Path:
    d = root / "kubespray" / release / arch / f"k8s-{kube}"
    (d / "images").mkdir(parents=True)
    src = d / f"kubespray-{release}.tar.gz"
    with tarfile.open(src, "w:gz") as tf:
        b = OFFLINE_SAMPLE.encode()
        ti = tarfile.TarInfo(f"kubespray-{release[1:]}/inventory/sample/group_vars/all/offline.yml")
        ti.size = len(b)
        tf.addfile(ti, io.BytesIO(b))
    for rel in ("images/kubespray-runner.tar", "offline-files.tar.gz", "images/container-images.tar.gz", "images/infra-images.tar"):
        (d / rel).write_bytes(secrets.token_bytes(2048))
    kinds = [(src.name, "engine-source"), ("images/kubespray-runner.tar", "runner-image"), ("offline-files.tar.gz", "offline-files"),
             ("images/container-images.tar.gz", "cluster-images"), ("images/infra-images.tar", "infra-images")]
    manifest = {"schema": "playce.superbuildtiger.asset-set/v1", "engine": "kubespray", "release": release, "arch": arch,
                "kubernetes_version": kube, "commit": "x", "runner_image": f"quay.io/kubespray/kubespray:{release}",
                "infra_images": {"registry": "docker.io/library/registry:2", "nginx": "docker.io/library/nginx:1.27-alpine"},
                "images": ["registry.k8s.io/pause:3.10", "quay.io/cilium/cilium:v1.17.0"],
                "files": [{"path": p, "kind": k, "size": (d / p).stat().st_size,
                           "sha256": hashlib.sha256((d / p).read_bytes()).hexdigest()} for p, k in kinds]}
    (d / "asset-manifest.json").write_text(json.dumps(manifest))
    return d


def make_os_repo(root: Path, key="ubuntu-24.04", arch="amd64") -> Path:
    d = root / "os" / key / arch
    d.mkdir(parents=True)
    with tarfile.open(d / "repo.tar.gz", "w:gz") as tf:
        b = b"Package: socat\nVersion: 1\n"
        ti = tarfile.TarInfo(f"os/{key}/Packages")
        ti.size = len(b)
        tf.addfile(ti, io.BytesIO(b))
    fmt = "deb" if key.startswith("ubuntu") else "rpm"
    m = {"schema": "playce.superbuildtiger.os-repo/v1", "os_key": key, "arch": arch, "format": fmt,
         "family": "Debian" if fmt == "deb" else "RedHat", "available_packages": ["socat", "conntrack", "podman"],
         "package_files": 3, "files": [{"path": "repo.tar.gz", "kind": "os-repo", "size": (d / "repo.tar.gz").stat().st_size,
                                        "sha256": hashlib.sha256((d / "repo.tar.gz").read_bytes()).hexdigest()}]}
    (d / "os-repo-manifest.json").write_text(json.dumps(m))
    return d


class BundleCase(unittest.TestCase):
    def setUp(self):
        self.tmp = Path(tempfile.mkdtemp())
        self.addCleanup(lambda: shutil.rmtree(self.tmp, ignore_errors=True))
        self.conn = connect(":memory:")
        self.addCleanup(self.conn.close)
        self.assets_root = self.tmp / "assets"
        self.s = Store(self.conn, assets=AssetStore(self.assets_root), bundles_dir=self.tmp / "bundles")

    def cluster(self, host="10.0.0.5", **over):
        cu = self.s.create_customer(ALICE, {"code": "ACME", "name": "고객 A"})
        site = self.s.create_site(ALICE, cu["id"], {"name": "IDC"})
        prj = self.s.create_project(ALICE, cu["id"], {"name": "P", "code": "ACME-P1"})
        svc = self.s.create_service(ALICE, prj["id"], {"name": "S"})
        b = self.s.create_bastion(ALICE, site["id"], {"name": "B", "host_fqdn": host})
        cl = self.s.create_cluster(ALICE, svc["id"], {"name": "prod-a", "site_id": site["id"], "bastion_id": b["id"]})
        self.s.save_draft(ALICE, cl["id"], {"base_revision": 0, "confirmed": True, "wizard_step": 12, "design": design(**over)})
        return cu, cl

    def extract(self, b) -> Path:
        out = self.tmp / ("x-" + b["bundle_id"])
        with tarfile.open(b["server_path"]) as tf:
            tf.extractall(out, filter="data")
        return next(out.iterdir())


class TestRendering(unittest.TestCase):
    def test_kube_version_format_follows_release(self):
        self.assertEqual(kube_version_value("v2.27.1", "1.31.9"), "v1.31.9")
        self.assertEqual(kube_version_value("v2.28.1", "v1.32.8"), "1.32.8")
        self.assertEqual(kube_version_value("v2.31.0", "1.35.4"), "1.35.4")

    def test_offline_overrides_enabled_from_release_sample(self):
        y = render_offline(OFFLINE_SAMPLE)
        self.assertIn('registry_host: "PLAYCE_REGISTRY"', y)   # endpoints are decided on site
        self.assertIn('files_repo: "PLAYCE_FILES_URL"', y)
        self.assertIn('prefix: "PLAYCE_REGISTRY_HOSTPORT"', y)
        self.assertIn('kubeadm_download_url: "{{ files_repo }}/dl.k8s.io/release/v{{ kube_version }}', y)
        self.assertIn('kube_image_repo: "{{ registry_host }}"', y)
        self.assertNotIn("ubuntu_repo", y)      # OS mirrors are not ours to override
        self.assertNotIn("github_url", y)
        self.assertNotIn("myprivateregisry", y)
        with self.assertRaises(ValueError):
            render_offline(None)

    def test_endpoint_and_yaml(self):
        self.assertEqual(split_endpoint("https://api.example.com:8443/"), ("api.example.com", 8443))
        self.assertEqual(split_endpoint("10.0.0.10"), ("10.0.0.10", 6443))
        self.assertEqual(to_yaml({"a": [{"b": 1, "c": "x"}], "d": {}}), 'a:\n  - b: 1\n    c: "x"\nd: {}\n')

    def test_importer_maps_install_nodes(self):
        d, _ = from_mockup_v08({"cluster": "c", "engine": "kubespray", "sshUser": "ops",
                                "installNodes": [{"name": "cp-01", "ip": "10.0.0.1", "roles": "control-plane, worker"}]})
        self.assertEqual(d["inventory"], {"ssh_user": "ops", "nodes": [{"name": "cp-01", "ip": "10.0.0.1", "roles": ["control-plane", "worker"]}]})
        self.assertNotIn("installNodes", d["ui_extra"])


class TestReadiness(BundleCase):
    def codes(self, r):
        return {c["code"] for c in r["blockers"]}

    def test_missing_inputs_block_and_no_bundle_is_written(self):
        _, cl = self.cluster(host=None, inventory={"ssh_user": "", "nodes": NODES[:2]}, cni="other")
        r = self.s.bundle_readiness(ALICE, cl["id"])
        self.assertFalse(r["ready"])
        self.assertTrue({"CNI", "OFFLINE_ASSETS"} <= self.codes(r), r["blockers"])
        self.assertIn("NODE_COUNT", {c["code"] for c in r["checks"] if c["severity"] == "warning"})   # 2 of 5 nodes: warning only
        # SSH user / Bastion address left blank are site inputs (asked by install.sh), not blockers
        self.assertFalse({"SSH_USER", "BASTION_HOST"} & self.codes(r))
        site = next(c for c in r["checks"] if c["code"] == "SITE_INPUT")
        self.assertEqual(site["severity"], "warning")
        self.assertIn("SSH 사용자", site["message"])
        self.assertIn("Bastion 주소", site["message"])
        with self.assertRaises(Conflict) as cm:
            self.s.create_bundle(ALICE, {"cluster_id": cl["id"], "accept_unverified_release": True})
        self.assertEqual(cm.exception.code, "BUNDLE_NOT_READY")
        self.assertFalse((self.tmp / "bundles").exists())

    def test_even_control_plane_warns_and_duplicate_ip_rejected(self):
        bad = [dict(NODES[0]), dict(NODES[1]), {"name": "wk-01", "ip": "10.0.0.11", "roles": ["worker"]}]
        _, cl = self.cluster(nodes={"control_plane": 2, "workers": 1}, inventory={"ssh_user": "playce", "nodes": bad})
        r = self.s.bundle_readiness(ALICE, cl["id"])
        msg = next(c["message"] for c in r["blockers"] if c["code"] == "INVENTORY")
        self.assertIn("IP 중복", msg)
        odd = next(c for c in r["checks"] if c["code"] == "ETCD_ODD")
        self.assertEqual((odd["severity"], odd["ok"]), ("warning", True))

    def test_node_count_differing_from_design_is_a_warning_not_a_blocker(self):
        nodes = [dict(NODES[0]), {"name": "wk-01", "ip": "10.0.0.21", "roles": ["worker"]}]
        _, cl = self.cluster(nodes={"control_plane": 3, "workers": 2}, inventory={"ssh_user": "playce", "nodes": nodes})
        r = self.s.bundle_readiness(ALICE, cl["id"])
        self.assertNotIn("INVENTORY", {c["code"] for c in r["blockers"]}, r["blockers"])
        cnt = next(c for c in r["checks"] if c["code"] == "NODE_COUNT")
        self.assertEqual(cnt["severity"], "warning")
        self.assertIn("설계 3대 → 입력 1대", cnt["message"])

    def test_unconfirmed_draft_and_non_kubespray_blocked(self):
        _, cl = self.cluster(engine="capi")
        self.assertIn("ENGINE_SUPPORTED", self.codes(self.s.bundle_readiness(ALICE, cl["id"], mode="online")))

    def test_kubeadm_bundle_is_air_gap_only(self):
        _, cl = self.cluster(engine="kubeadm")
        self.assertEqual(self.codes(self.s.bundle_readiness(ALICE, cl["id"], mode="online")), {"KUBEADM_MODE"})

    def test_unverified_release_requires_ack(self):
        _, cl = self.cluster()
        r = self.s.bundle_readiness(ALICE, cl["id"], mode="online")
        self.assertTrue(r["ready"] and r["requires_unverified_release_ack"])
        with self.assertRaises(Conflict) as cm:
            self.s.create_bundle(ALICE, {"cluster_id": cl["id"], "mode": "online"})
        self.assertIn("RELEASE_ACK", {c["code"] for c in cm.exception.details["blockers"]})

    def test_tampered_asset_fails_checksum(self):
        d = make_asset_set(self.assets_root)
        make_os_repo(self.assets_root)
        _, cl = self.cluster()
        self.assertTrue(self.s.bundle_readiness(ALICE, cl["id"])["ready"])
        p = d / "offline-files.tar.gz"
        p.write_bytes(secrets.token_bytes(2048))  # same size, different content
        os.utime(p, ns=(1, 1))
        r = self.s.bundle_readiness(ALICE, cl["id"])
        self.assertIn("OFFLINE_ASSETS", self.codes(r))
        self.assertIn("SHA-256 mismatch", json.dumps(r, ensure_ascii=False))

    def test_k8s_version_without_matching_asset_set(self):
        make_asset_set(self.assets_root, kube="1.35.4")
        _, cl = self.cluster(kubernetes_version="1.34.2")
        msg = next(c["message"] for c in self.s.bundle_readiness(ALICE, cl["id"])["blockers"] if c["code"] == "OFFLINE_ASSETS")
        self.assertIn("보유: 1.35.4", msg)
        self.assertIn("--kube-version 1.34.2", msg)


class TestBuild(BundleCase):
    def extract_bundle(self, b):
        top = self.extract(b)
        self.assertTrue((top / "bundle.json").is_file())
        return top, json.loads((top / "bundle.json").read_text())

    def run_installer(self, top, *args):
        return subprocess.run([sys.executable, "installer/playce_installer.py", *args, "--base", str(self.tmp / "work")],
                              cwd=top, capture_output=True, text=True)

    def test_online_bundle_contents(self):
        _, cl = self.cluster(mode="online", api_endpoint="10.0.0.10:6443")
        b = self.s.create_bundle(ALICE, {"cluster_id": cl["id"], "accept_unverified_release": True})
        self.assertEqual((b["state"], b["installable"], b["mode"], b["engine_release"]), ("READY", True, "online", "v2.31.0"))
        self.assertTrue(b["filename"].endswith(".tar.gz") and b["file_present"])
        self.assertEqual(hashlib.sha256(Path(b["server_path"]).read_bytes()).hexdigest(), b["sha256"])
        top, bj = self.extract_bundle(b)
        inv = (top / "clusters/prod-a/inventory/hosts.yaml").read_text()
        self.assertIn('ansible_host: "10.0.0.21"', inv)
        self.assertIn('ansible_user: "playce"', inv)
        k8s = (top / "clusters/prod-a/inventory/group_vars/k8s_cluster/k8s-cluster.yml").read_text()
        self.assertIn('kube_network_plugin: "cilium"', k8s)
        self.assertNotIn("kube_version", k8s)
        self.assertIn("address", (top / "clusters/prod-a/inventory/group_vars/all/all.yml").read_text())
        self.assertFalse((top / "clusters/prod-a/inventory/group_vars/all/offline.yml").exists())
        for f in ("install.sh", "installer/playce_installer.py"):
            self.assertTrue(os.access(top / f, os.X_OK), f)
        self.assertTrue((top / "installer/playbooks/prepare.yml").is_file())
        self.assertEqual((bj["mode"], bj["clusters"][0]["runner_image"]), ("online", "quay.io/kubespray/kubespray:v2.31.0"))
        readme = (top / "README.md").read_text()
        self.assertIn("Playce 검증 전", readme)
        self.assertIn("kubectl config use-context prod-a", readme)
        self.assertIn("monitoring", readme)
        res = self.run_installer(top, "verify")
        self.assertEqual(res.returncode, 0, res.stdout + res.stderr)
        blob = b"".join(p.read_bytes() for p in top.rglob("*") if p.is_file())
        for needle in (b"BEGIN OPENSSH", b"PRIVATE KEY-----\n", b"client-key-data:"):
            self.assertNotIn(needle, blob)

    def test_airgap_bundle_includes_assets_os_repo_and_tamper_is_detected_at_site(self):
        make_asset_set(self.assets_root)
        make_os_repo(self.assets_root)
        _, cl = self.cluster()
        b = self.s.create_bundle(ALICE, {"cluster_id": cl["id"], "accept_unverified_release": True})
        self.assertEqual((b["state"], b["mode"], b["kubernetes_version"]), ("READY", "airgap", "1.35.4"))
        top, bj = self.extract_bundle(b)
        sd = "assets/kubespray/v2.31.0/amd64/k8s-1.35.4"
        for rel in ("images/kubespray-runner.tar", "offline-files.tar.gz", "images/container-images.tar.gz",
                    "images/infra-images.tar", "kubespray-v2.31.0.tar.gz"):
            self.assertTrue((top / sd / rel).is_file(), rel)
        self.assertTrue((top / "assets/os/ubuntu-24.04/amd64/repo.tar.gz").is_file())
        self.assertEqual(sorted(bj["os_repos"][0]["packages"]), ["conntrack", "socat"])  # podman is Bastion-only
        self.assertEqual(bj["clusters"][0]["os_key"], "ubuntu-24.04")
        self.assertEqual(bj["asset_sets"][0]["images"], ["registry.k8s.io/pause:3.10", "quay.io/cilium/cilium:v1.17.0"])
        off = (top / "clusters/prod-a/inventory/group_vars/all/offline.yml").read_text()
        self.assertIn('files_repo: "PLAYCE_FILES_URL"', off)
        self.assertEqual(bj["base_dir"], "/playcecloud")
        self.assertIn("/playcecloud/srcdata", (top / "README.md").read_text())
        # the manual also stays on the build site, next to the archive
        side = Path(b["readme_path"])
        self.assertTrue(side.is_file() and side.parent == Path(b["server_path"]).parent)
        self.assertEqual(side.read_text(), (top / "README.md").read_text())
        self.assertIn('kube_version: "1.35.4"', (top / "clusters/prod-a/inventory/group_vars/k8s_cluster/k8s-cluster.yml").read_text())
        self.assertEqual(self.run_installer(top, "verify").returncode, 0)
        (top / sd / "offline-files.tar.gz").write_bytes(b"tampered")
        res = self.run_installer(top, "verify")
        self.assertNotEqual(res.returncode, 0)
        self.assertIn("체크섬 불일치", res.stdout)

    def test_cilium_chart_is_bundled_for_offline_install(self):
        d = make_asset_set(self.assets_root)
        make_os_repo(self.assets_root)
        with tarfile.open(d / "helm-charts.tar.gz", "w:gz") as tf:
            b = b"chart"
            ti = tarfile.TarInfo("cilium-1.19.3.tgz")
            ti.size = len(b)
            tf.addfile(ti, io.BytesIO(b))
        m = json.loads((d / "asset-manifest.json").read_text())
        m["charts"] = [{"name": "cilium", "version": "1.19.3", "file": "cilium-1.19.3.tgz"}]
        m["files"].append({"path": "helm-charts.tar.gz", "kind": "helm-charts", "size": (d / "helm-charts.tar.gz").stat().st_size,
                           "sha256": hashlib.sha256((d / "helm-charts.tar.gz").read_bytes()).hexdigest()})
        (d / "asset-manifest.json").write_text(json.dumps(m))
        _, cl = self.cluster()                       # design CNI = cilium
        b = self.s.create_bundle(ALICE, {"cluster_id": cl["id"], "accept_unverified_release": True})
        top, bj = self.extract_bundle(b)
        self.assertEqual(bj["asset_sets"][0]["charts"][0]["file"], "cilium-1.19.3.tgz")
        self.assertTrue((top / bj["asset_sets"][0]["files"]["helm-charts"]).is_file())
        y = (top / "clusters/prod-a/inventory/group_vars/k8s_cluster/playce-airgap.yml").read_text()
        self.assertIn('cilium_install_extra_flags: "--chart-directory /opt/playce/charts/cilium-1.19.3/cilium"', y)
        self.assertIn("useDigest: false", y)
        self.assertIn('override: "{{ cilium_operator_image_repo }}:{{ cilium_operator_image_tag }}"', y)
        self.assertIn("playce_charts", (top / "installer/playbooks/prepare.yml").read_text())

    def test_multi_cluster_bundle_and_bundle_level_checks(self):
        make_asset_set(self.assets_root)
        make_os_repo(self.assets_root)
        cu, cl = self.cluster()
        svc = self.s.list_services(ALICE, self.s.list_projects(ALICE, cu["id"])[0]["id"])[0]
        site = self.s.list_sites(ALICE, cu["id"])[0]
        bst = self.s.list_bastions(ALICE, site["id"])[0]
        cl2 = self.s.create_cluster(ALICE, svc["id"], {"name": "dev-b", "site_id": site["id"], "bastion_id": bst["id"]})
        nodes2 = [{"name": "dev-cp", "ip": "10.0.1.11", "roles": ["control-plane", "worker"]}]
        self.s.save_draft(ALICE, cl2["id"], {"base_revision": 0, "confirmed": True, "wizard_step": 12, "design": design(
            name="dev-b", nodes={"control_plane": 1, "workers": 0}, inventory={"ssh_user": "playce", "nodes": nodes2})})
        b = self.s.create_bundle(ALICE, {"cluster_ids": [cl["id"], cl2["id"]], "accept_unverified_release": True})
        self.assertEqual([c["name"] for c in b["clusters"]], ["prod-a", "dev-b"])
        top, bj = self.extract_bundle(b)
        self.assertEqual(len(bj["asset_sets"]), 1)  # same release/K8s → shared
        self.assertIn('dev-cp:', (top / "clusters/dev-b/inventory/hosts.yaml").read_text())
        self.assertIn(b["bundle_id"], [x["bundle_id"] for x in self.s.list_bundles(ALICE, cl2["id"])])
        # overlapping IPs across clusters are refused
        self.s.save_draft(ALICE, cl2["id"], {"base_revision": 1, "confirmed": True, "wizard_step": 12, "design": design(
            name="dev-b", nodes={"control_plane": 1, "workers": 0},
            inventory={"ssh_user": "playce", "nodes": [{"name": "dev-cp", "ip": "10.0.0.11", "roles": ["control-plane"]}]})})
        with self.assertRaises(Conflict) as cm:
            self.s.create_bundle(ALICE, {"cluster_ids": [cl["id"], cl2["id"]], "accept_unverified_release": True})
        self.assertIn("NODE_IPS_DISJOINT", {x["code"] for x in cm.exception.details["blockers"]})

    def test_viewer_cannot_build_and_other_customer_cannot_see(self):
        cu, cl = self.cluster(mode="online")
        b = self.s.create_bundle(ALICE, {"cluster_id": cl["id"], "accept_unverified_release": True})
        with self.assertRaises(Exception):
            self.s.get_bundle(BOB, b["bundle_id"])
        self.s.set_grant(ALICE, cu["id"], {"principal_id": "bob", "role": "viewer"})
        self.assertEqual(self.s.get_bundle(BOB, b["bundle_id"])["bundle_id"], b["bundle_id"])
        with self.assertRaises(Forbidden):
            self.s.create_bundle(BOB, {"cluster_id": cl["id"], "accept_unverified_release": True})


SITE_NODES = [{"name": "", "ip": "", "roles": ["control-plane"]},
              {"name": "", "ip": "", "roles": ["control-plane"]},
              {"name": "", "ip": "", "roles": ["control-plane"]},
              {"name": "wk-01", "ip": "", "roles": ["worker"]},
              {"name": "", "ip": "", "roles": ["worker"]}]


class TestSiteInputs(BundleCase):
    """Node names/IPs, SSH user and the Bastion address may be left for the site (asked by install.sh)."""

    def site_bundle(self):
        make_asset_set(self.assets_root)
        make_os_repo(self.assets_root)
        _, cl = self.cluster(host=None, inventory={"ssh_user": "", "nodes": SITE_NODES})
        r = self.s.bundle_readiness(ALICE, cl["id"])
        self.assertTrue(r["ready"], r["blockers"])
        b = self.s.create_bundle(ALICE, {"cluster_id": cl["id"], "accept_unverified_release": True})
        return b, self.extract(b)

    def load(self, top, name):
        import importlib.util
        spec = importlib.util.spec_from_file_location(name, top / "installer/playce_installer.py")
        mod = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(mod)
        return mod

    def test_given_values_are_still_validated(self):
        _, cl = self.cluster(inventory={"ssh_user": "Bad User", "nodes": [dict(n, name="", ip="10.0.0.1") for n in NODES]})
        r = self.s.bundle_readiness(ALICE, cl["id"])
        codes = {c["code"] for c in r["blockers"]}
        self.assertIn("SSH_USER", codes)
        self.assertIn("IP 중복", next(c["message"] for c in r["blockers"] if c["code"] == "INVENTORY"))

    def test_bundle_with_site_inputs(self):
        b, top = self.site_bundle()
        bj = json.loads((top / "bundle.json").read_text())
        c = bj["clusters"][0]
        self.assertEqual(bj["bastion"]["host"], "")
        self.assertEqual(c["ssh_user"], "")
        self.assertEqual([n["ip"] for n in c["nodes"]], [""] * 5)
        self.assertEqual(c["nodes"][3]["name"], "wk-01")
        self.assertEqual(c["design_node_counts"]["control_plane"], 3)
        self.assertIn("Bastion 주소", c["site_inputs"])
        self.assertIn("SSH 사용자", c["site_inputs"])
        off = (top / "clusters/prod-a/inventory/group_vars/all/offline.yml").read_text()
        self.assertIn('registry_host: "PLAYCE_REGISTRY"', off)
        readme = (top / "README.md").read_text()
        self.assertIn("현장에서 입력할 값", readme)
        self.assertIn("SSH 사용자", readme)

    def test_installer_asks_for_missing_values_and_substitutes_bastion(self):
        b, top = self.site_bundle()
        mod = self.load(top, "pi_site_" + b["bundle_id"])
        ctx = mod.Ctx(str(self.tmp / "work"))
        key = self.tmp / "id_test"
        key.write_text("dummy")
        ctx.state["clusters"]["prod-a"]["ssh_key"] = str(key)
        answers = iter([
            "10.0.0.5",                                   # Bastion address
            "",                                           # keep the design's node counts
            "cp-01", "10.0.0.11", "cp-02", "10.0.0.12",
            "BAD_NAME", "cp-03", "10.0.0.11", "10.0.0.13",  # invalid name / duplicate IP are re-asked
            "", "10.0.0.21",                              # wk-01 keeps its bundled name
            "wk-02", "10.0.0.22",
            "playce",                                     # SSH user
            "a", "2", "wk-03", "10.0.0.23",              # add a worker on site
            "",                                           # proceed
        ])
        mod.input = lambda prompt="": next(answers)
        import builtins
        orig = builtins.input
        builtins.input = mod.input
        try:
            mod.ask_bastion(ctx, force=True)
            mod.review_settings(ctx, "prod-a")
        finally:
            builtins.input = orig
        st = json.loads(Path(ctx.state_path).read_text())
        nodes = st["clusters"]["prod-a"]["nodes"]
        self.assertEqual([n["name"] for n in nodes], ["cp-01", "cp-02", "cp-03", "wk-01", "wk-02", "wk-03"])
        self.assertEqual(nodes[2]["ip"], "10.0.0.13")
        self.assertEqual((st["bastion_host"], st["clusters"]["prod-a"]["ssh_user"]), ("10.0.0.5", "playce"))
        self.assertIn("현장 변경", st["clusters"]["prod-a"]["site_changed_topology"])
        inv = mod.render_inventory(ctx, "prod-a")
        off = Path(inv, "group_vars/all/offline.yml").read_text()
        self.assertIn('registry_host: "10.0.0.5:5000"', off)
        self.assertNotIn("PLAYCE_", off)
        self.assertIn('files_repo: "http://10.0.0.5:8080/kubernetes"', off)
        self.assertTrue(inv.startswith(str(self.tmp / "work" / "kubespray" / "inventory")))
        doc = json.loads(Path(inv, "hosts.yaml").read_text().split("\n", 1)[1])
        self.assertEqual(doc["all"]["vars"]["ansible_user"], "playce")
        self.assertEqual(doc["all"]["hosts"]["wk-03"]["ansible_host"], "10.0.0.23")

    def test_non_interactive_run_refuses_missing_values(self):
        b, top = self.site_bundle()
        mod = self.load(top, "pi_yes_" + b["bundle_id"])
        mod.ASSUME_YES = True
        ctx = mod.Ctx(str(self.tmp / "work2"))
        ctx.state["bastion_host"] = "10.0.0.5"
        with self.assertRaises(mod.Abort):
            mod.fill_missing(ctx, "prod-a")    # node names have no default under --yes
        self.assertRaises(mod.Abort, mod.secret, "pw")

    def test_become_password_only_lives_in_a_temp_file_during_the_run(self):
        b, top = self.site_bundle()
        mod = self.load(top, "pi_pw_" + b["bundle_id"])
        ctx = mod.Ctx(str(self.tmp / "work3"))
        ctx.state["bastion_host"] = "10.0.0.5"
        st = ctx.state["clusters"]["prod-a"]
        st["ssh_user"] = "playce"
        st["nodes"] = [dict(n, name=f"n{i}", ip=f"10.0.0.{i + 1}") for i, n in enumerate(st["nodes"])]
        st["become_password"] = True
        ctx.secrets["prod-a"] = {"become": "s3cret-pw"}
        ctx.rt = "podman"
        ctx.state["runner_loaded"] = [bj_c["runner_image"] for bj_c in mod.BUNDLE["clusters"]]
        seen = {}

        def fake_sh(args, **kw):
            mounts = [args[i + 1] for i, a in enumerate(args) if a == "-v"]
            sec = next(m.split(":")[0] for m in mounts if m.endswith(":/playce-secret:ro"))
            f = Path(sec, "become.json")
            seen["mode"] = oct(f.stat().st_mode & 0o777)
            seen["content"] = json.loads(f.read_text())
            seen["dir"] = sec
            seen["args"] = args
            return 0
        mod.sh = fake_sh
        mod.image_exists = lambda ctx, ref: True
        mod.runner(ctx, "prod-a", ["cluster.yml"], "deploy")
        self.assertEqual(seen["mode"], "0o600")
        self.assertEqual(seen["content"], {"ansible_become_password": "s3cret-pw"})
        self.assertIn("@/playce-secret/become.json", seen["args"])
        self.assertFalse(Path(seen["dir"]).exists())
        blob = b"".join(p.read_bytes() for p in Path(ctx.work).rglob("*") if p.is_file())
        self.assertNotIn(b"s3cret-pw", blob)


class TestDeployNode(BundleCase):
    """/playcecloud layout, endpoints chosen on site, existing registry/repository reuse, env check.
    Uses --base under a temp dir; nothing touches system repositories or packages."""

    def setUp(self):
        super().setUp()
        make_asset_set(self.assets_root)
        make_os_repo(self.assets_root)
        _, cl = self.cluster()
        self.b = self.s.create_bundle(ALICE, {"cluster_id": cl["id"], "accept_unverified_release": True})
        self.top = self.extract(self.b)
        import importlib.util
        spec = importlib.util.spec_from_file_location("pi_dn_" + secrets.token_hex(4), self.top / "installer/playce_installer.py")
        self.mod = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(self.mod)
        self.base = self.tmp / "pc"
        self.ctx = self.mod.Ctx(str(self.base))

    def answer(self, *values):
        it = iter(values)
        import builtins
        orig = builtins.input
        builtins.input = lambda prompt="": next(it)
        self.addCleanup(setattr, builtins, "input", orig)

    def test_layout_script_and_asset_extraction(self):
        m, ctx = self.mod, self.ctx
        m.install_layout(ctx)
        for rel in ("conf/registry", "conf/repository", "data/registry/docker", "data/repositories/kubernetes",
                    "data/repositories/helm-chart", "data/repositories/os", "data/repositories/certs", "data/nfsshare",
                    "playcekube/script", "playcekube/installer", "playcekube/playbooks", "srcdata"):
            self.assertTrue((self.base / rel).is_dir(), rel)
        script = (self.base / "playcekube/script/install_playcekube").read_text()
        self.assertIn("PLAYCE_BUNDLE_DIR", script)
        self.assertIn("--base " + str(self.base), script)
        self.assertTrue((self.base / "playcekube/playbooks/prepare.yml").is_file())
        self.assertTrue(Path(ctx.state_path).is_file() and Path(ctx.state_path).parent == self.base / "playcekube/state")
        # real offline-files layout: offline-files/<host>/<path> → data/repositories/kubernetes/<host>/<path>
        s = m.BUNDLE["asset_sets"][0]
        with tarfile.open(self.top / s["files"]["offline-files"], "w:gz") as tf:
            data = b"kubectl-binary"
            ti = tarfile.TarInfo("offline-files/dl.k8s.io/release/v1.35.4/bin/linux/amd64/kubectl")
            ti.size = len(data)
            tf.addfile(ti, io.BytesIO(data))
            ti = tarfile.TarInfo("offline-files/../../escape")
            ti.size = 1
        m.extract_assets(ctx)
        self.assertEqual((self.base / "data/repositories/kubernetes/dl.k8s.io/release/v1.35.4/bin/linux/amd64/kubectl").read_bytes(), b"kubectl-binary")
        self.assertTrue((self.base / "data/repositories/os/ubuntu-24.04/Packages").is_file())
        self.assertEqual((self.base / "data/repositories/healthz").read_text(), "playce-repo-ok\n")
        self.assertIn(self.b["bundle_id"], (self.base / "data/repositories/playce-repo.json").read_text())

    def test_unsafe_archive_member_refused(self):
        bad = self.tmp / "bad.tar"
        with tarfile.open(bad, "w") as tf:
            ti = tarfile.TarInfo("../escape.txt")
            ti.size = 1
            tf.addfile(ti, io.BytesIO(b"x"))
        with self.assertRaises(self.mod.Abort):
            self.mod.safe_extract(str(bad), str(self.tmp / "dest"))

    def test_external_registry_and_repository_endpoints_in_offline_settings(self):
        m, ctx = self.mod, self.ctx
        ctx.state["bastion_host"] = "10.0.0.5"
        ctx.ep.update(repo_mode="external", files_base="http://repo.example.com/pc", registry_mode="external",
                      registry="harbor.example.com:443", registry_scheme="https", registry_project="playce")
        inv = m.render_inventory(ctx, "prod-a")
        off = Path(inv, "group_vars/all/offline.yml").read_text()
        self.assertIn('registry_host: "harbor.example.com:443/playce"', off)
        self.assertIn('files_repo: "http://repo.example.com/pc/kubernetes"', off)
        self.assertIn('prefix: "harbor.example.com:443"', off)
        self.assertIn('host: "https://harbor.example.com:443"', off)
        self.assertNotIn("PLAYCE_", off)
        self.assertEqual(Path(inv), self.base / "kubespray/inventory/prod-a")

    def test_kubespray_is_placed_at_base_and_inventories_survive_release_change(self):
        m, ctx = self.mod, self.ctx
        ctx.state["bastion_host"] = "10.0.0.5"
        c = m.cluster_def("prod-a")
        ks = Path(m.ensure_kubespray(ctx, c))
        self.assertEqual(ks, self.base / "kubespray")
        self.assertTrue((ks / "inventory/sample/group_vars/all/offline.yml").is_file())
        self.assertEqual((ks / ".playce-release").read_text().strip(), "v2.31.0")
        m.render_inventory(ctx, "prod-a")
        self.assertEqual(m.ensure_kubespray(ctx, c), str(ks))            # same release → untouched
        (ks / ".playce-release").write_text("v2.30.0\n")                # pretend an older release was last used
        m.ensure_kubespray(ctx, c)
        self.assertTrue((ks / "inventory/prod-a/hosts.yaml").is_file())   # cluster inventory carried over
        self.assertTrue(list(self.base.glob("kubespray-v2.30.0-*")))      # previous release kept

    def test_env_check_writes_report(self):
        m, ctx = self.mod, self.ctx
        m.yes = lambda *a, **k: True
        ctx.state["clusters"]["prod-a"]["nodes"][0]["ip"] = "127.0.0.1"
        m.cmd_env(ctx)
        rep = json.loads(next((self.base / "playcekube/logs").glob("*env-check.json")).read_text())
        cats = {r["category"] for r in rep["results"]}
        self.assertTrue({"OS", "자원", "네트워크", "DNS", "시간", "포트", "런타임", "도구"} <= cats, cats)
        items = {r["item"] for r in rep["results"]}
        self.assertTrue({"CPU 코어", "메모리", "기본 경로", "nameserver", "NTP 동기화"} <= items, items)
        self.assertIn("노드 경로 127.0.0.1", items)
        self.assertTrue(ctx.state["steps"]["env"])

    def serve(self, routes):
        import http.server
        class H(http.server.BaseHTTPRequestHandler):
            def do_GET(self):
                body = routes.get(self.path)
                self.send_response(200 if body is not None else 404)
                self.end_headers()
                self.wfile.write((body or "").encode())
            def log_message(self, *a):
                pass
        srv = http.server.ThreadingHTTPServer(("127.0.0.1", 0), H)
        threading.Thread(target=srv.serve_forever, daemon=True).start()
        self.addCleanup(srv.shutdown)
        return srv.server_address[1]

    def test_existing_registry_and_repository_on_ports_are_reused(self):
        if not shutil.which("curl"):
            self.skipTest("curl not available")
        m, ctx = self.mod, self.ctx
        m.yes = lambda *a, **k: True
        m.running = lambda ctx, name: False
        ctx.rt = "podman"
        ctx.state["bastion_host"] = "127.0.0.1"
        rport = self.serve({"/v2/": "{}"})
        fport = self.serve({"/healthz": "playce-repo-ok", "/playce-repo.json": json.dumps({"bundles": [self.b["bundle_id"]]})})
        ctx.ep.update(registry_port=rport, files_port=fport)
        self.answer("1", "1")                      # "this Deploy Node" for registry and repository
        m.setup_registry(ctx)
        self.assertEqual((ctx.ep["registry_mode"], ctx.ep["push_host"]), ("existing-local", f"localhost:{rport}"))
        self.assertTrue(m.setup_repository(ctx))
        self.assertEqual((ctx.ep["repo_mode"], ctx.files_base()), ("existing-local", f"http://127.0.0.1:{fport}"))

    def test_second_run_reuses_configured_repository_and_registry(self):
        """install_playcekube after install.sh: already configured endpoints are reused, nothing is recreated."""
        if not shutil.which("curl"):
            self.skipTest("curl not available")
        m, ctx = self.mod, self.ctx
        ctx.rt = "podman"
        m.running = lambda ctx, name: True

        def no_rt(*a, **k):
            raise AssertionError("container must not be recreated: %r" % (a,))
        m.rt = no_rt
        ctx.state["bastion_host"] = "127.0.0.1"
        rport = self.serve({"/v2/": "{}"})
        fport = self.serve({"/healthz": "playce-repo-ok", "/playce-repo.json": json.dumps({"bundles": [self.b["bundle_id"]]})})
        ctx.ep.update(registry_mode="local", registry=f"127.0.0.1:{rport}", registry_port=rport, push_host=f"localhost:{rport}",
                      repo_mode="local", files_base=f"http://127.0.0.1:{fport}", files_port=fport)
        self.answer("", "")                        # "reconfigure?" → default no
        self.assertTrue(m.setup_repository(ctx))
        self.assertTrue(m.setup_registry(ctx))
        self.assertEqual((ctx.ep["repo_mode"], ctx.ep["registry_mode"]), ("local", "local"))

    def test_new_bundle_inherits_configured_deploy_node(self):
        m = self.mod
        prev = self.base / "playcekube/state/BND-OLDOLDOLD01.json"
        prev.write_text(json.dumps({"bundle_id": "BND-OLDOLDOLD01", "bastion_host": "10.0.0.5", "steps": {"repo": True},
                                    "endpoints": {"repo_mode": "local", "files_port": 8080, "registry_mode": "local",
                                                  "registry": "10.0.0.5:5000", "registry_port": 5000},
                                    "local_repo": {"key": "ubuntu-24.04"}, "pushed": {"localhost:5000": ["a:1"]}}))
        Path(self.ctx.state_path).unlink()
        ctx = m.Ctx(str(self.base))
        self.assertEqual(ctx.state["inherited_from"], "BND-OLDOLDOLD01")
        self.assertEqual((ctx.bastion, ctx.ep["registry"], ctx.state["local_repo"]["key"]), ("10.0.0.5", "10.0.0.5:5000", "ubuntu-24.04"))
        self.assertNotIn("repo", ctx.state.get("steps", {}))     # assets of the new bundle are still added

    def test_hosts_file_gets_deploy_node_and_cluster_nodes(self):
        m, ctx = self.mod, self.ctx
        hosts = self.tmp / "hosts"
        hosts.write_text("127.0.0.1 localhost\n")
        ctx.state["bastion_host"] = "10.0.0.5"
        ctx.state["clusters"]["prod-a"]["nodes"] = [{"name": "cp-01", "ip": "10.0.0.11", "roles": ["control-plane"]}]
        m.ensure_hosts_entry(ctx, str(hosts))
        m.ensure_hosts_entry(ctx, str(hosts))         # idempotent
        text = hosts.read_text()
        self.assertEqual(text.count(m.HOSTS_BEGIN), 1)
        self.assertIn("10.0.0.5 " + m.deploy_node_names()[0], text)
        self.assertIn("10.0.0.11 cp-01", text)
        self.assertTrue(text.startswith("127.0.0.1 localhost\n"))
        self.assertEqual(m.deploy_node_hostvars(ctx)["ip"], "10.0.0.5")

    def test_node_counts_can_change_on_site_and_ntp_defaults_to_deploy_node(self):
        m, ctx = self.mod, self.ctx
        st = ctx.state["clusters"]["prod-a"]
        st["nodes"] = [{"name": "cp-01", "ip": "10.0.0.11", "roles": ["control-plane"]},
                       {"name": "", "ip": "", "roles": ["control-plane"]}, {"name": "", "ip": "", "roles": ["control-plane"]},
                       {"name": "wk-01", "ip": "10.0.0.21", "roles": ["worker"]}, {"name": "", "ip": "", "roles": ["worker"]}]
        self.answer("1", "1")                          # control-plane 1, worker 1 (site has 2 servers, design 5)
        m.ask_counts(ctx, "prod-a", st)
        self.assertEqual([(n["name"], n["roles"]) for n in st["nodes"]], [("cp-01", ["control-plane"]), ("wk-01", ["worker"])])
        st["ssh_user"] = "playce"
        self.assertEqual(m.node_errors(ctx, "prod-a"), [])
        self.assertIn("다릅니다", m.design_diff(m.cluster_def("prod-a"), st))
        st["nodes"].append({"name": "cp-02", "ip": "10.0.0.12", "roles": ["control-plane"]})
        self.assertEqual(m.node_errors(ctx, "prod-a"), [])                       # even etcd: warning only
        self.assertTrue(m.node_warnings(ctx, "prod-a"))
        self.assertEqual(m.suggest_name(st, {"roles": ["worker"]}, {"wk-01"}), "wk-02")
        ctx.state["bastion_host"] = "10.0.0.5"
        self.answer("")
        self.assertEqual(m.ask_node_ntp(ctx), ["10.0.0.5"])
        self.answer("-")
        self.assertEqual(m.ask_node_ntp(ctx), [])

    def test_existing_external_repository_is_verified_by_bundle_id(self):
        if not shutil.which("curl"):
            self.skipTest("curl not available")
        m, ctx = self.mod, self.ctx
        port = self.serve({"/pc/playce-repo.json": json.dumps({"bundles": [self.b["bundle_id"]]})})
        self.answer("2", f"http://127.0.0.1:{port}/pc")
        self.assertTrue(m.setup_repository(ctx))
        self.assertEqual(ctx.ep["repo_mode"], "external")
        self.assertEqual(ctx.token_values()["PLAYCE_FILES_URL"], f"http://127.0.0.1:{port}/pc/kubernetes")


class TestBundleProgress(BundleCase):
    def test_async_build_reports_percent_until_ready(self):
        make_asset_set(self.assets_root)
        make_os_repo(self.assets_root)
        _, cl = self.cluster()
        seen = []
        orig = self.s._job_progress
        self.s._job_progress = lambda bid, pct, stage: (seen.append(pct), orig(bid, pct, stage))
        b = self.s.create_bundle(ALICE, {"cluster_id": cl["id"], "accept_unverified_release": True, "async": True})
        self.assertIn(b["state"], ("BUILDING", "READY"))
        self.assertIn(b["bundle_id"], [x["bundle_id"] for x in self.s.list_bundles(ALICE, cl["id"])])
        import time as _t
        for _ in range(200):
            b = self.s.get_bundle(ALICE, b["bundle_id"])
            if b["state"] != "BUILDING":
                break
            self.assertTrue(0 <= b["percent"] <= 100)
            _t.sleep(0.05)
        self.assertEqual((b["state"], b["percent"]), ("READY", 100))
        self.assertTrue(b["file_present"])
        self.assertEqual(seen, sorted(seen))
        self.assertTrue(seen[0] <= 5 and seen[-1] >= 98, seen)
        with self.assertRaises(Exception):
            self.s.get_bundle(Principal("mallory", can_create_customers=True), b["bundle_id"])


class TestBundleReadmeApi(BundleCase):
    def test_readme_served_and_regenerated_when_missing(self):
        _, cl = self.cluster(mode="online")
        b = self.s.create_bundle(ALICE, {"cluster_id": cl["id"], "accept_unverified_release": True})
        self.assertEqual(b["links"]["readme"], f"/v1/bundles/{b['bundle_id']}/readme")
        text, name = self.s.bundle_readme(ALICE, b["bundle_id"])
        self.assertTrue(name.endswith(".README.md"))
        self.assertIn("/playcecloud/srcdata", text)
        self.assertIn("/playcecloud/kubespray", text)
        Path(b["readme_path"]).unlink()
        text2, _ = self.s.bundle_readme(ALICE, b["bundle_id"])     # older bundles: rendered from the manifest
        self.assertIn(b["bundle_id"], text2)
        with self.assertRaises(Exception):
            self.s.bundle_readme(BOB, b["bundle_id"])


FAKE_KUBECTL = r"""#!/usr/bin/env python3
import json, sys
a = sys.argv[1:]
if "get" in a:
    print("NAME STATUS")
    sys.exit(0)
cfg = a[a.index("--kubeconfig") + 1]
print(json.dumps(json.load(open(cfg)), indent=1))
"""

ADMIN_CONF = {"apiVersion": "v1", "kind": "Config", "current-context": "kubernetes-admin@cluster.local",
              "clusters": [{"name": "cluster.local", "cluster": {"server": "https://10.0.0.11:6443", "certificate-authority-data": "Q0E="}}],
              "users": [{"name": "kubernetes-admin", "user": {"client-certificate-data": "Q0VSVA==", "client-key-data": "S0VZ"}}],
              "contexts": [{"name": "kubernetes-admin@cluster.local", "context": {"cluster": "cluster.local", "user": "kubernetes-admin"}}]}


class TestInstallerLogic(BundleCase):
    """Imports the generated installer and exercises inventory rendering (incl. on-site edits) and
    kubeconfig merging with a fake kubectl. No SSH, no containers."""

    def load(self, multi=False):
        _, cl = self.cluster(mode="online")
        b = self.s.create_bundle(ALICE, {"cluster_id": cl["id"], "accept_unverified_release": True})
        top = self.extract(b)
        import importlib.util
        spec = importlib.util.spec_from_file_location("pi_" + b["bundle_id"], top / "installer/playce_installer.py")
        mod = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(mod)
        mod.ASSUME_YES = True
        return mod, mod.Ctx(str(self.tmp / "work")), top

    def test_render_inventory_uses_site_edits_and_bastion_change(self):
        mod, ctx, top = self.load()
        st = ctx.state["clusters"]["prod-a"]
        st["nodes"][3]["ip"] = "10.9.9.21"
        ctx.state["bastion_host"] = "10.0.0.99"
        ctx.save()
        inv = mod.render_inventory(ctx, "prod-a")
        doc = json.loads(Path(inv, "hosts.yaml").read_text().split("\n", 1)[1])
        self.assertEqual(doc["all"]["hosts"]["wk-01"]["ansible_host"], "10.9.9.21")
        self.assertEqual(sorted(doc["all"]["children"]["kube_control_plane"]["hosts"]), ["cp-01", "cp-02", "cp-03"])
        self.assertEqual(sorted(doc["all"]["children"]["kube_node"]["hosts"]), ["wk-01", "wk-02"])
        self.assertTrue(Path(inv, "group_vars/k8s_cluster/k8s-cluster.yml").is_file())
        # state persisted for resume
        self.assertEqual(json.loads(Path(ctx.state_path).read_text())["bastion_host"], "10.0.0.99")

    def test_kubeconfig_merge_renames_context_and_keeps_others(self):
        mod, ctx, top = self.load()
        fake_bin = self.tmp / "bin"
        fake_bin.mkdir()
        (fake_bin / "kubectl").write_text(FAKE_KUBECTL)
        (fake_bin / "kubectl").chmod(0o755)
        home = self.tmp / "home"
        (home / ".kube").mkdir(parents=True)
        other = dict(ADMIN_CONF, **{"current-context": "other",
                                     "clusters": [{"name": "other", "cluster": {"server": "https://x:6443"}}],
                                     "users": [{"name": "other-admin", "user": {}}],
                                     "contexts": [{"name": "other", "context": {"cluster": "other", "user": "other-admin"}}]})
        (home / ".kube/config").write_text(json.dumps(other))
        art = Path(ctx.inv_dir("prod-a"), "artifacts")
        art.mkdir(parents=True)
        (art / "admin.conf").write_text(json.dumps(ADMIN_CONF))
        old_env = dict(os.environ)
        os.environ["PATH"] = f"{fake_bin}:{os.environ['PATH']}"
        os.environ["HOME"] = str(home)
        os.environ.pop("SUDO_USER", None)
        try:
            mod.cmd_kubeconfig(ctx, "prod-a")
        finally:
            os.environ.clear()
            os.environ.update(old_env)
        merged = json.loads((home / ".kube/config").read_text())
        self.assertEqual(sorted(c["name"] for c in merged["contexts"]), ["other", "prod-a"])
        pa = next(c for c in merged["contexts"] if c["name"] == "prod-a")["context"]
        self.assertEqual(pa, {"cluster": "prod-a", "user": "prod-a-admin"})
        self.assertEqual(merged["current-context"], "other")  # existing selection kept
        self.assertEqual(oct((home / ".kube/config").stat().st_mode & 0o777), "0o600")
        self.assertTrue(list((home / ".kube").glob("config.bak-*")))

    def test_non_root_refused_for_changing_commands(self):
        if os.geteuid() == 0:
            self.skipTest("running as root")
        mod, ctx, top = self.load()
        res = subprocess.run([sys.executable, "installer/playce_installer.py", "repo"], cwd=top, capture_output=True, text=True)
        self.assertEqual(res.returncode, 1)


class TestBuilderService(unittest.TestCase):
    def test_disabled_by_default_and_validation_and_job_lifecycle(self):
        from superbuildtiger.builder import BuilderService, os_key_for, kubespray_packages
        tmp = Path(tempfile.mkdtemp())
        self.addCleanup(lambda: shutil.rmtree(tmp, ignore_errors=True))
        off = BuilderService(tmp / "a", tmp / "logs", enabled=False)
        with self.assertRaises(PermissionError):
            off.start("admin", {"release": "v2.31.0"})
        svc = BuilderService(tmp / "a", tmp / "logs", enabled=True)
        with self.assertRaises(ValueError):
            svc.start("admin", {"os": ["windows"]})
        done = threading.Event()
        def fake(req, log):
            log("fetching " + str(req))
            done.wait(5)
            return {"ok": True}
        j = svc.start("admin", {"release": "v2.31.0", "os": ["ubuntu-24.04"]}, runner=fake)
        with self.assertRaises(RuntimeError):
            svc.start("admin", {"release": "v2.31.0"}, runner=fake)
        done.set()
        for _ in range(50):
            if svc.get(j["job_id"])["state"] != "RUNNING":
                break
            __import__("time").sleep(0.05)
        g = svc.get(j["job_id"])
        self.assertEqual((g["state"], g["result"]), ("SUCCEEDED", {"ok": True}))
        self.assertTrue(any("fetching" in l for l in g["log_tail"]))
        self.assertEqual((os_key_for("Ubuntu", "22.04"), os_key_for("RHEL", "9.4"), os_key_for("Windows", "11")),
                         ("ubuntu-22.04", "el9", None))
        src = tmp / "ks.tar.gz"
        with tarfile.open(src, "w:gz") as tf:
            body = b"---\npkgs_to_remove:\n  x:\n    - y\npkgs:\n  socat: []\n  conntrack:\n    - z\n"
            ti = tarfile.TarInfo("kubespray-2.31.0/roles/system_packages/vars/main.yml")
            ti.size = len(body)
            tf.addfile(ti, io.BytesIO(body))
        self.assertEqual(kubespray_packages(src), ["conntrack", "socat"])


class TestBundleApi(BundleCase):
    def setUp(self):
        super().setUp()
        self.server = make_server(self.s, port=0, provider=lambda h: ALICE if h.get("X-Test") == "1" else None, quiet=True)
        threading.Thread(target=self.server.serve_forever, daemon=True).start()
        self.addCleanup(self.server.server_close)
        self.addCleanup(self.server.shutdown)
        self.port = self.server.server_address[1]

    def req(self, method, path, body=None, auth=True):
        c = http.client.HTTPConnection("127.0.0.1", self.port, timeout=10)
        h = {"X-Test": "1"} if auth else {}
        if body is not None:
            h["Content-Type"] = "application/json"
        c.request(method, path, body=json.dumps(body) if body is not None else None, headers=h)
        r = c.getresponse()
        data = r.read()
        return r.status, dict(r.getheaders()), data

    def test_readiness_create_download(self):
        _, cl = self.cluster(mode="online")
        st, _, data = self.req("GET", f"/v1/clusters/{cl['id']}/bundle-readiness?mode=online")
        self.assertEqual(st, 200)
        self.assertTrue(json.loads(data)["ready"])
        st, _, data = self.req("POST", "/v1/bundles", {"cluster_id": cl["id"]})
        self.assertEqual(st, 409)
        self.assertEqual(json.loads(data)["error"], "BUNDLE_NOT_READY")
        st, _, data = self.req("POST", "/v1/bundles", {"cluster_id": cl["id"], "accept_unverified_release": True})
        self.assertEqual(st, 201)
        b = json.loads(data)
        self.assertEqual(self.req("GET", b["links"]["download"], auth=False)[0], 401)
        st, hdr, blob = self.req("GET", b["links"]["download"])
        self.assertEqual(st, 200)
        self.assertIn(b["filename"], hdr["Content-Disposition"])
        self.assertEqual(hashlib.sha256(blob).hexdigest(), b["sha256"])
        st, _, data = self.req("GET", "/v1/assets")
        self.assertEqual((st, json.loads(data)["sets"]), (200, []))


if __name__ == "__main__":
    unittest.main()
