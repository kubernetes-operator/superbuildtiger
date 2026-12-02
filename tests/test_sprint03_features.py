"""Sprint 03f: kubeadm bundles, Kubespray-derived OS list, Cilium kube_owner, full bundle history, and the site
installer's menu helpers (case-insensitive answers, skippable node inputs, CP+Worker notes, existing cluster files,
earlier clusters on the same Deploy Node, uninstall/validate wiring). Nothing touches real hosts."""
import hashlib
import io
import json
import os
import secrets
import sys
import tarfile
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
from test_sprint02_bundles import ALICE, BOB, BundleCase, design, make_asset_set, make_os_repo  # noqa: E402

from superbuildtiger.bundle import kubeadm_block, render_k8s_cluster  # noqa: E402
from superbuildtiger.builder import os_key_for  # noqa: E402
from superbuildtiger.osinfo import parse_supported_os  # noqa: E402

README = """# Kubespray
## Supported Linux Distributions

- **Debian** Bookworm, Trixie
- **Ubuntu** 22.04, 24.04
- **CentOS Stream / RHEL** 9, 10
- **Rocky Linux** 9, 10 (experimental in 10: see [Rocky Linux 10 notes](docs/operating_systems/rhel.md#rocky-linux-10))
- **Amazon Linux 2** (experimental: see [amazon linux notes](docs/operating_systems/amazonlinux.md))

## Supported Components
"""
KUBE = "1.35.4"
OFFLINE_FILES = [f"https://dl.k8s.io/release/v{KUBE}/bin/linux/amd64/{b}" for b in ("kubeadm", "kubelet", "kubectl")] + [
    "https://github.com/containerd/containerd/releases/download/v2.2.3/containerd-2.2.3-linux-amd64.tar.gz",
    "https://github.com/opencontainers/runc/releases/download/v1.4.2/runc.amd64",
    "https://github.com/containernetworking/plugins/releases/download/v1.9.1/cni-plugins-linux-amd64-v1.9.1.tgz",
    "https://github.com/kubernetes-sigs/cri-tools/releases/download/v1.35.0/crictl-v1.35.0-linux-amd64.tar.gz",
    "https://get.helm.sh/helm-v3.18.4-linux-amd64.tar.gz"]
IMAGES = ["registry.k8s.io/pause:3.10.1", "registry.k8s.io/coredns/coredns:v1.12.4", "quay.io/coreos/etcd:v3.6.10",
          "quay.io/cilium/cilium:v1.19.3", "quay.io/cilium/operator:v1.19.3", "quay.io/cilium/cilium-envoy:v1.34.10-x",
          "docker.io/library/nginx:1.28.2-alpine"]


def kubeadm_assets(root: Path) -> Path:
    d = make_asset_set(root, kube=KUBE)
    with tarfile.open(d / "helm-charts.tar.gz", "w:gz") as tf:
        ti = tarfile.TarInfo("cilium-1.19.3.tgz"); ti.size = 5
        tf.addfile(ti, io.BytesIO(b"chart"))
    m = json.loads((d / "asset-manifest.json").read_text())
    m.update(offline_files=OFFLINE_FILES, images=IMAGES, charts=[{"name": "cilium", "version": "1.19.3", "file": "cilium-1.19.3.tgz"}])
    m["files"].append({"path": "helm-charts.tar.gz", "kind": "helm-charts", "size": (d / "helm-charts.tar.gz").stat().st_size,
                       "sha256": hashlib.sha256((d / "helm-charts.tar.gz").read_bytes()).hexdigest()})
    (d / "asset-manifest.json").write_text(json.dumps(m))
    return d


class TestCatalogAndRendering(unittest.TestCase):
    def test_supported_os_from_kubespray_readme(self):
        lst = {o["label"]: o for o in parse_supported_os(README)}
        for label in ("Debian 12", "Debian 13", "Ubuntu 24.04", "RHEL 10", "CentOS Stream 9", "Rocky Linux 10", "Amazon Linux 2"):
            self.assertIn(label, lst)
        self.assertTrue(lst["Rocky Linux 10"]["experimental"])
        self.assertFalse(lst["Rocky Linux 9"]["experimental"])
        self.assertEqual(lst["Rocky Linux 10"]["offline_repo"], "el10")
        self.assertEqual(lst["Debian 13"]["offline_repo"], "debian-13")
        self.assertIsNone(lst["Amazon Linux 2"]["offline_repo"])
        self.assertNotIn("](", lst["Rocky Linux 10"]["note"])

    def test_os_keys_include_latest_releases(self):
        self.assertEqual(os_key_for("Ubuntu", "26.04"), "ubuntu-26.04")
        self.assertEqual(os_key_for("Rocky Linux", "10"), "el10")
        self.assertEqual(os_key_for("Debian", "bookworm"), "debian-12")
        self.assertIsNone(os_key_for("Fedora", "42"))

    def test_cilium_sets_kube_owner_root(self):
        spec = {"cluster": {"cni": "cilium"}}
        self.assertIn('kube_owner: "root"', render_k8s_cluster(spec, "v2.31.0", KUBE, True))
        self.assertNotIn("kube_owner", render_k8s_cluster({"cluster": {"cni": "calico"}}, "v2.31.0", KUBE, True))

    def test_kubeadm_block_from_asset_manifest(self):
        b, miss = kubeadm_block({"offline_files": OFFLINE_FILES, "images": IMAGES,
                                 "charts": [{"name": "cilium", "version": "1.19.3"}]}, KUBE, "amd64")
        self.assertEqual(miss, [])
        self.assertEqual(b["binaries"]["kubeadm"]["path"], f"dl.k8s.io/release/v{KUBE}/bin/linux/amd64/kubeadm")
        self.assertEqual(b["containerd_major"], 2)
        self.assertEqual((b["images"]["etcd_repo"], b["images"]["etcd_tag"]), ("quay.io/coreos", "v3.6.10"))
        self.assertEqual((b["images"]["coredns_repo"], b["images"]["coredns_tag"]), ("registry.k8s.io/coredns", "v1.12.4"))
        self.assertEqual(b["cilium"]["chart_dir"], "/opt/playce/charts/cilium-1.19.3/cilium")
        _, miss = kubeadm_block({"offline_files": OFFLINE_FILES[:2], "images": []}, KUBE, "amd64")
        self.assertIn("kubectl", miss)


class TestKubeadmBundleAndHistory(BundleCase):
    def test_kubeadm_airgap_bundle_carries_kubeadm_plan(self):
        kubeadm_assets(self.assets_root)
        make_os_repo(self.assets_root)
        _, cl = self.cluster(engine="kubeadm", kubernetes_version=KUBE)
        r = self.s.bundle_readiness(ALICE, cl["id"], mode="airgap")
        self.assertTrue(r["ready"], r["blockers"])
        self.assertIn("KUBEADM_ASSETS", {c["code"] for c in r["checks"]})
        b = self.s.create_bundle(ALICE, {"cluster_id": cl["id"], "accept_unverified_release": True})
        self.assertEqual(b["engine"], "kubeadm")
        top = self.extract(b)
        c = json.loads((top / "bundle.json").read_text())["clusters"][0]
        self.assertEqual(c["engine"], "kubeadm")
        self.assertEqual(sorted(c["kubeadm"]["binaries"]), ["cni", "containerd", "crictl", "helm", "kubeadm", "kubectl", "kubelet", "runc"])
        for f in ("kubeadm.yml", "kubeadm-reset.yml", "unprepare.yml"):
            self.assertTrue((top / "installer/playbooks" / f).is_file(), f)

    def test_kubeadm_requires_cilium(self):
        kubeadm_assets(self.assets_root)
        _, cl = self.cluster(engine="kubeadm", cni="calico", kubernetes_version=KUBE)
        r = self.s.bundle_readiness(ALICE, cl["id"], mode="airgap")
        self.assertIn("KUBEADM_CNI", {c["code"] for c in r["blockers"]})

    def test_full_history_lists_every_visible_bundle(self):
        make_asset_set(self.assets_root)
        make_os_repo(self.assets_root)
        _, cl = self.cluster()
        b1 = self.s.create_bundle(ALICE, {"cluster_id": cl["id"], "accept_unverified_release": True})
        b2 = self.s.create_bundle(ALICE, {"cluster_id": cl["id"], "accept_unverified_release": True})
        items = self.s.list_all_bundles(ALICE)
        self.assertEqual({b1["bundle_id"], b2["bundle_id"]}, {i["bundle_id"] for i in items})
        self.assertEqual(items[0]["customer_name"], "고객 A")
        self.assertEqual(self.s.list_all_bundles(BOB), [])          # other principals see nothing

    def test_workspace_exposes_site_projects_for_the_builder(self):
        _, cl = self.cluster()
        ws = self.s.workspace_mockup(ALICE)
        cu = ws["customers"][0]
        self.assertTrue(cu["siteId"].startswith("SITE-"))
        self.assertEqual(cu["projects"][0]["code"], "ACME-P1")
        self.assertTrue(ws["bastions"][0]["siteId"].startswith("SITE-"))


class TestSiteInstallerMenu(BundleCase):
    def setUp(self):
        super().setUp()
        make_asset_set(self.assets_root)
        make_os_repo(self.assets_root)
        _, cl = self.cluster()
        self.b = self.s.create_bundle(ALICE, {"cluster_id": cl["id"], "accept_unverified_release": True})
        self.top = self.extract(self.b)
        self.mod = self.load_mod()
        self.ctx = self.mod.Ctx(str(self.tmp / "pc"))

    def load_mod(self):
        import importlib.util
        spec = importlib.util.spec_from_file_location("pi_f_" + secrets.token_hex(4), self.top / "installer/playce_installer.py")
        m = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(m)
        return m

    def answer(self, *values):
        it = iter(values)
        import builtins
        orig = builtins.input
        builtins.input = lambda prompt="": next(it)
        self.addCleanup(setattr, builtins, "input", orig)

    def test_answers_are_case_insensitive(self):
        self.answer("Y", "N", "Q", "ALL")
        self.assertTrue(self.mod.yes("?", False))
        self.assertFalse(self.mod.yes("?", True))
        self.assertEqual(self.mod.ask("메뉴", "1"), "q")
        self.assertEqual(self.mod.ask("번호", "all"), "all")
        self.answer("UNINSTALL-PROD-A")
        self.mod.confirm_word("uninstall-prod-a", "test")      # no Abort

    def test_node_ip_can_be_skipped_and_filled_later(self):
        st = self.ctx.state["clusters"]["prod-a"]
        n = {"name": "", "ip": "", "roles": ["worker"]}
        self.answer("", "")                                      # Enter: suggested name, IP left blank
        self.mod.ask_node(self.ctx, "prod-a", st, len(st["nodes"]), n, "새 노드")
        self.assertEqual((n["name"], n["ip"]), ("wk-03", ""))
        n2 = dict(st["nodes"][0])
        self.answer("", "")                                      # Enter keeps both existing values
        self.mod.ask_node(self.ctx, "prod-a", st, 0, n2, "1번")
        self.assertEqual((n2["name"], n2["ip"]), (st["nodes"][0]["name"], st["nodes"][0]["ip"]))

    def test_converged_and_single_control_plane_notes(self):
        st = {"nodes": [{"name": "aio", "ip": "10.0.0.1", "roles": ["control-plane", "worker"]}]}
        notes = self.mod.topology_notes(st)
        self.assertTrue(any("통합" in t for t in notes) and any("비HA" in t for t in notes))
        st = {"nodes": [{"name": "cp", "ip": "1", "roles": ["control-plane"]}, {"name": "w", "ip": "2", "roles": ["worker"]}]}
        self.assertFalse(any("통합" in t for t in self.mod.topology_notes(st)))

    def test_existing_cluster_files_can_be_kept_or_overwritten(self):
        m, ctx = self.mod, self.ctx
        ctx.state["bastion_host"] = "10.0.0.5"
        inv = Path(m.render_inventory(ctx, "prod-a"))
        k8s = inv / "group_vars/k8s_cluster/k8s-cluster.yml"
        k8s.write_text(k8s.read_text() + "site_edit: true\n")    # edited on site
        self.answer("2")                                          # keep existing settings
        m.render_inventory(ctx, "prod-a")
        self.assertIn("site_edit: true", k8s.read_text())
        self.assertEqual(ctx.state["clusters"]["prod-a"]["inventory_choice"], "keep")
        ctx.state["clusters"]["prod-a"].pop("inventory_choice")
        self.answer("1")                                          # overwrite with the bundle (backup kept)
        m.render_inventory(ctx, "prod-a")
        self.assertNotIn("site_edit", k8s.read_text())
        self.assertTrue(list(k8s.parent.glob("k8s-cluster.yml.bak-*")))

    def test_earlier_cluster_on_the_deploy_node_is_offered(self):
        m, ctx = self.mod, self.ctx
        st = ctx.state["clusters"]["prod-a"]
        st["steps"]["deployed"] = "2026-12-01"
        st["deployed_nodes"] = [n["name"] for n in st["nodes"]]
        st["nodes"][0]["ip"] = "10.7.7.7"
        ctx.state["bundle_id"] = "BND-OLD000000000"
        ctx.save()
        os.rename(ctx.state_path, ctx.state_path.replace(self.b["bundle_id"], "BND-OLD000000000"))
        ctx2 = m.Ctx(str(self.tmp / "pc"))                         # a new bundle run on the same Deploy Node
        self.assertIn("prod-a", ctx2.state["previous_clusters"])
        self.answer("y")
        m.take_previous(ctx2, "prod-a")
        st2 = ctx2.state["clusters"]["prod-a"]
        self.assertEqual(st2["nodes"][0]["ip"], "10.7.7.7")
        self.assertTrue(st2["steps"]["deployed"])
        self.assertEqual(st2["existing_from"], "BND-OLD000000000")

    def test_kubeadm_vars_and_commands_are_wired(self):
        m, ctx = self.mod, self.ctx
        ctx.state["bastion_host"] = "10.0.0.5"
        v = m.kubeadm_vars(ctx, "prod-a")
        self.assertEqual((v["playce_cp_host"], v["playce_cp_port"], v["playce_kubeadm_api"]), ("10.0.0.11", 6443, "v1beta4"))
        self.assertEqual(v["playce_registry_hostport"], "10.0.0.5:5000")
        for f in ("cmd_uninstall_cluster", "cmd_uninstall_deploy", "cmd_validate", "cmd_config", "cmd_apply", "show_menu"):
            self.assertTrue(callable(getattr(m, f)), f)
        self.assertEqual(m.test_image(ctx, "prod-a").split("/")[0], "10.0.0.5:5000")

    def test_strip_block_removes_managed_entries(self):
        p = self.tmp / "hosts"
        p.write_text("127.0.0.1 localhost\n" + self.mod.HOSTS_BEGIN + "\n10.0.0.5 deploy\n" + self.mod.HOSTS_END + "\n")
        self.assertTrue(self.mod.strip_block(str(p), self.mod.HOSTS_BEGIN, self.mod.HOSTS_END))
        self.assertEqual(p.read_text(), "127.0.0.1 localhost\n")


if __name__ == "__main__":
    unittest.main()
