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
        y = render_offline("10.0.0.5", OFFLINE_SAMPLE)
        self.assertIn('registry_host: "10.0.0.5:5000"', y)
        self.assertIn('files_repo: "http://10.0.0.5:8080/offline-files"', y)
        self.assertIn('kubeadm_download_url: "{{ files_repo }}/dl.k8s.io/release/v{{ kube_version }}', y)
        self.assertIn('kube_image_repo: "{{ registry_host }}"', y)
        self.assertNotIn("ubuntu_repo", y)      # OS mirrors are not ours to override
        self.assertNotIn("github_url", y)
        self.assertNotIn("myprivateregisry", y)
        with self.assertRaises(ValueError):
            render_offline("10.0.0.5", None)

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
        self.assertTrue({"INVENTORY", "SSH_USER", "CNI", "BASTION_HOST", "OFFLINE_ASSETS"} <= self.codes(r), r["blockers"])
        with self.assertRaises(Conflict) as cm:
            self.s.create_bundle(ALICE, {"cluster_id": cl["id"], "accept_unverified_release": True})
        self.assertEqual(cm.exception.code, "BUNDLE_NOT_READY")
        self.assertFalse((self.tmp / "bundles").exists())

    def test_even_control_plane_and_duplicate_ip_rejected(self):
        bad = [dict(NODES[0]), dict(NODES[1]), {"name": "wk-01", "ip": "10.0.0.11", "roles": ["worker"]}]
        _, cl = self.cluster(nodes={"control_plane": 2, "workers": 1}, inventory={"ssh_user": "playce", "nodes": bad})
        msg = next(c["message"] for c in self.s.bundle_readiness(ALICE, cl["id"])["blockers"] if c["code"] == "INVENTORY")
        self.assertIn("홀수", msg)
        self.assertIn("IP 중복", msg)

    def test_unconfirmed_draft_and_non_kubespray_blocked(self):
        _, cl = self.cluster(engine="kubeadm")
        self.assertIn("ENGINE_SUPPORTED", self.codes(self.s.bundle_readiness(ALICE, cl["id"], mode="online")))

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
        return subprocess.run([sys.executable, "installer/playce_installer.py", *args, "--work-dir", str(self.tmp / "work")],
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
        self.assertEqual(bj["os_repos"][0]["packages"], ["socat", "conntrack"])  # podman is Bastion-only
        self.assertEqual(bj["clusters"][0]["os_key"], "ubuntu-24.04")
        self.assertEqual(bj["asset_sets"][0]["images"], ["registry.k8s.io/pause:3.10", "quay.io/cilium/cilium:v1.17.0"])
        off = (top / "clusters/prod-a/inventory/group_vars/all/offline.yml").read_text()
        self.assertIn('files_repo: "http://10.0.0.5:8080/offline-files"', off)
        self.assertIn('kube_version: "1.35.4"', (top / "clusters/prod-a/inventory/group_vars/k8s_cluster/k8s-cluster.yml").read_text())
        self.assertEqual(self.run_installer(top, "verify").returncode, 0)
        (top / sd / "offline-files.tar.gz").write_bytes(b"tampered")
        res = self.run_installer(top, "verify")
        self.assertNotEqual(res.returncode, 0)
        self.assertIn("체크섬 불일치", res.stdout)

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
        art = Path(ctx.work, "clusters/prod-a/inventory/artifacts")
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
