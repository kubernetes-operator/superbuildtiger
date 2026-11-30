"""Sprint 01 service-layer tests: hierarchy, isolation, shared Bastion, networks, revisions, plans."""
import copy
import json
import sqlite3
import sys
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "src"))
from superbuildtiger.auth import Principal  # noqa: E402
from superbuildtiger.capabilities import (  # noqa: E402
    SUPPORTED, UNCONFIRMED, UNSUPPORTED, CapabilityCatalog,
)
from superbuildtiger.db import connect, migrate  # noqa: E402
from superbuildtiger.importers import from_mockup_v08, split_os  # noqa: E402
from superbuildtiger.store import (  # noqa: E402
    BASTION_NFS_LABEL, PLAN_ONLY_STATE, Conflict, Forbidden, Invalid, NotFound, Store,
)

ALICE = Principal("alice", can_create_customers=True)
BOB = Principal("bob", can_create_customers=True)
VIEWER = Principal("viewer", can_create_customers=False)


def two_nic_design(**over):
    """CP3/W2 HA design; cp-01 has two physical NICs on two tagged VLAN segments."""
    d = {
        "name": "prod-a", "engine": "kubespray", "mode": "airgap", "os": "Ubuntu", "os_release": "24.04",
        "arch": "amd64", "kubernetes_version": "", "api_endpoint": None, "cni": "cilium", "csi": "unknown",
        "nodes": {"control_plane": 3, "workers": 2, "network": 0, "infra": 0},
        "bastion_nfs_validation": True, "addons": ["metrics-server"],
        "networks": [
            {"id": "mgmt", "purpose": "management", "vlan_mode": "tagged", "vlan_id": 110, "subnet": "10.10.10.0/24",
             "gateway": "10.10.10.1", "mtu": 1500, "switch": "TOR-01",
             "attachments": [{"node_id": "cp-01", "interface": "ens192", "bond": None, "vlan_interface": "ens192.110",
                              "ip_cidr": "10.10.10.11/24", "mtu": 1500, "switch": "TOR-01", "port": "Eth1/1"}]},
            {"id": "api", "purpose": "kubernetes-api", "vlan_mode": "tagged", "vlan_id": 120, "subnet": "10.10.20.0/24",
             "gateway": "10.10.20.1", "mtu": 9000, "switch": "TOR-02",
             "attachments": [{"node_id": "cp-01", "interface": "ens224", "bond": None, "vlan_interface": "ens224.120",
                              "ip_cidr": "10.10.20.11/24", "mtu": 9000, "switch": "TOR-02", "port": "Eth1/9"}]},
            {"id": "data", "purpose": "data", "vlan_mode": "untagged", "vlan_id": None, "subnet": "172.16.0.0/24",
             "attachments": [{"node_id": "cp-01", "interface": None, "bond": "bond0", "vlan_interface": None,
                              "ip_cidr": None, "switch": "TOR-03", "port": "Eth2/1"}]},
        ],
    }
    d.update(over)
    return d


class Base(unittest.TestCase):
    def setUp(self):
        self.conn = connect(":memory:")
        self.store = Store(self.conn)
        self.addCleanup(self.conn.close)

    def hierarchy(self, p=ALICE, code="ACME-A", site_name="판교 IDC"):
        s = self.store
        cu = s.create_customer(p, {"code": code, "name": code + " 고객"})
        site = s.create_site(p, cu["id"], {"name": site_name})
        prj = s.create_project(p, cu["id"], {"name": "차세대", "code": code + "-P001", "build_year": 2027})
        svc = s.create_service(p, prj["id"], {"name": "결제", "env": "production"})
        bst = s.create_bastion(p, site["id"], {"name": "공용 Bastion", "nfs_validation": True})
        return cu, site, prj, svc, bst

    def confirmed_cluster(self, design=None, p=ALICE, code="ACME-A"):
        cu, site, prj, svc, bst = self.hierarchy(p, code)
        cl = self.store.create_cluster(p, svc["id"], {"name": "prod-a", "site_id": site["id"], "bastion_id": bst["id"]})
        d = self.store.save_draft(p, cl["id"], {"base_revision": 0, "confirmed": True, "wizard_step": 12,
                                                "design": design or two_nic_design()})
        return cl, d


class TestMigrations(Base):
    def test_migration_idempotent_and_versioned(self):
        self.assertEqual(migrate(self.conn), 3)
        self.assertEqual(migrate(self.conn), 3)
        self.assertEqual([r[0] for r in self.conn.execute("SELECT version FROM schema_migrations ORDER BY version")], [1, 2, 3])

    def test_bastion_table_has_no_nic_columns_and_jobs_cannot_be_installable(self):
        cols = {r[1] for r in self.conn.execute("PRAGMA table_info(bastions)")}
        self.assertFalse(cols & {"nic", "interface", "vlan_id", "bond"})
        cl, _ = self.confirmed_cluster()
        job = self.store.create_build_plan(ALICE, {"cluster_id": cl["id"]})
        with self.assertRaises(sqlite3.IntegrityError):
            self.conn.execute("UPDATE build_plan_jobs SET bundle_installable=1 WHERE id=?", (job["job_id"],))
        with self.assertRaises(sqlite3.IntegrityError):
            self.conn.execute("UPDATE build_plan_jobs SET state='VERIFIED' WHERE id=?", (job["job_id"],))


class TestHierarchyAndIsolation(Base):
    def test_hierarchy_ids_are_stable_and_server_generated(self):
        cu, site, prj, svc, bst = self.hierarchy()
        cl = self.store.create_cluster(ALICE, svc["id"], {"name": "prod-a", "site_id": site["id"], "bastion_id": bst["id"]})
        self.assertEqual(cl["hierarchy"], {"customer_id": cu["id"], "project_id": prj["id"], "site_id": site["id"],
                                           "service_id": svc["id"], "cluster_id": cl["id"]})
        self.assertTrue(cl["id"].startswith("CLU-"))
        self.assertEqual(self.store.get_cluster(ALICE, cl["id"])["id"], cl["id"])

    # Sprint test 2
    def test_two_clusters_same_customer_site_share_one_bastion(self):
        cu, site, prj, svc, bst = self.hierarchy()
        a = self.store.create_cluster(ALICE, svc["id"], {"name": "prod-a", "site_id": site["id"], "bastion_id": bst["id"]})
        b = self.store.create_cluster(ALICE, svc["id"], {"name": "prod-b", "site_id": site["id"], "bastion_id": bst["id"]})
        self.assertEqual(a["bastion_id"], b["bastion_id"])
        got = self.store.get_bastion(ALICE, bst["id"])
        self.assertEqual(sorted(got["referenced_by_clusters"]), sorted([a["id"], b["id"]]))
        self.assertEqual(len(self.store.list_bastions(ALICE, site["id"])), 1)

    # Sprint test 3
    def test_other_customer_bastion_reference_always_refused(self):
        _, site_a, _, svc_a, _ = self.hierarchy(ALICE, "ACME-A")
        _, _, _, _, bst_b_bob = self.hierarchy(BOB, "ACME-B")
        with self.assertRaises(Invalid) as ctx:
            self.store.create_cluster(ALICE, svc_a["id"], {"name": "x", "site_id": site_a["id"], "bastion_id": bst_b_bob["id"]})
        self.assertEqual(ctx.exception.code, "CROSS_CUSTOMER_REFERENCE")
        # Even when the same principal administers both customers it is still refused.
        _, _, _, _, bst_c = self.hierarchy(ALICE, "ACME-C")
        with self.assertRaises(Invalid) as ctx:
            self.store.create_cluster(ALICE, svc_a["id"], {"name": "y", "site_id": site_a["id"], "bastion_id": bst_c["id"]})
        self.assertEqual(ctx.exception.code, "CROSS_CUSTOMER_REFERENCE")
        cl = self.store.create_cluster(ALICE, svc_a["id"], {"name": "z", "site_id": site_a["id"]})
        with self.assertRaises(Invalid):
            self.store.update_cluster(ALICE, cl["id"], {"bastion_id": bst_c["id"]})
        denied = self.conn.execute("SELECT COUNT(*) FROM audit_events WHERE outcome='denied' AND target_kind='bastion'").fetchone()[0]
        self.assertGreaterEqual(denied, 3)

    def test_bastion_other_site_of_same_customer_refused(self):
        cu, site, prj, svc, bst = self.hierarchy()
        site2 = self.store.create_site(ALICE, cu["id"], {"name": "대전 IDC"})
        with self.assertRaises(Invalid) as ctx:
            self.store.create_cluster(ALICE, svc["id"], {"name": "dr", "site_id": site2["id"], "bastion_id": bst["id"]})
        self.assertEqual(ctx.exception.code, "CROSS_SITE_REFERENCE")

    def test_bastion_rejects_nic_vlan_fields_and_defaults_nfs_path(self):
        cu, site, *_ = self.hierarchy()
        with self.assertRaises(Invalid):
            self.store.create_bastion(ALICE, site["id"], {"name": "b2", "nics": [{"interface": "eth0"}]})
        b = self.store.create_bastion(ALICE, site["id"], {"name": "b3"})
        self.assertEqual(b["nfs_export"], "/playcecloud/data/nfsshare")
        self.assertIsNone(b["host_fqdn"])

    # Sprint test 5
    def test_new_customer_invisible_to_other_principals(self):
        self.hierarchy(BOB, "BOB-1")
        cu_a = self.store.create_customer(ALICE, {"code": "NEW-A", "name": "신규 고객"})
        self.assertNotIn(cu_a["id"], [c["id"] for c in self.store.list_customers(BOB)])
        self.assertEqual([c["code"] for c in self.store.list_customers(BOB)], ["BOB-1"])
        for fn in (self.store.get_customer, self.store.list_projects, self.store.list_sites, self.store.list_audit):
            with self.assertRaises(NotFound):
                fn(BOB, cu_a["id"])

    def test_cross_customer_access_to_children_is_not_found(self):
        cl, _ = self.confirmed_cluster()
        job = self.store.create_build_plan(ALICE, {"cluster_id": cl["id"]})
        with self.assertRaises(NotFound):
            self.store.get_cluster(BOB, cl["id"])
        with self.assertRaises(NotFound):
            self.store.get_draft(BOB, cl["id"])
        with self.assertRaises(NotFound):
            self.store.save_draft(BOB, cl["id"], {"base_revision": 1, "design": {}})
        with self.assertRaises(NotFound):
            self.store.create_build_plan(BOB, {"cluster_id": cl["id"]})
        with self.assertRaises(NotFound):
            self.store.get_build_plan(BOB, job["job_id"])
        with self.assertRaises(NotFound):
            self.store.download_build_plan(BOB, job["job_id"])

    def test_customer_creation_requires_permission_and_code_unique(self):
        with self.assertRaises(Forbidden):
            self.store.create_customer(VIEWER, {"code": "X", "name": "x"})
        self.store.create_customer(ALICE, {"code": "DUP", "name": "a"})
        with self.assertRaises(Conflict):
            self.store.create_customer(BOB, {"code": "DUP", "name": "b"})

    def test_same_cluster_name_under_different_customers(self):
        a, _ = self.confirmed_cluster(code="ACME-A")
        b, _ = self.confirmed_cluster(code="ACME-B")
        self.assertEqual(a["name"], b["name"])
        self.assertNotEqual(a["id"], b["id"])
        self.assertNotEqual(a["customer_id"], b["customer_id"])


class TestDraftsAndNetworks(Base):
    # Sprint test 4
    def test_two_physical_nics_and_two_vlan_segments_roundtrip(self):
        cl, d = self.confirmed_cluster()
        restored = self.store.get_draft(ALICE, cl["id"])
        nets = restored["networks_normalized"]
        seg_keys = ("id", "purpose", "name", "vlan_mode", "vlan_id", "subnet", "gateway", "mtu", "switch", "routing")
        att_keys = ("node_id", "interface", "bond", "vlan_interface", "ip_cidr", "mtu", "switch", "port")
        expected = [{**{k: n.get(k) for k in seg_keys},
                     "attachments": [{k: a.get(k) for k in att_keys} for a in n["attachments"]]}
                    for n in two_nic_design()["networks"]]
        self.assertEqual(nets, expected)
        cp01 = [(n["id"], a["interface"], a["vlan_interface"]) for n in nets for a in n["attachments"] if a["node_id"] == "cp-01"]
        self.assertGreaterEqual(len({i for _, i, _ in cp01 if i}), 2)
        self.assertGreaterEqual(len([n for n in nets if n["vlan_mode"] == "tagged" and n["vlan_id"]]), 2)
        rows = self.conn.execute("SELECT COUNT(*) FROM network_attachments a JOIN network_segments s ON s.id=a.segment_id WHERE s.cluster_id=? AND a.node_id='cp-01'", (cl["id"],)).fetchone()[0]
        self.assertEqual(rows, 3)

    def test_compound_slash_nic_value_rejected(self):
        cu, site, prj, svc, bst = self.hierarchy()
        cl = self.store.create_cluster(ALICE, svc["id"], {"name": "p", "site_id": site["id"]})
        bad = two_nic_design()
        bad["networks"][0]["attachments"][0]["interface"] = "ens192/110"
        with self.assertRaises(Invalid):
            self.store.save_draft(ALICE, cl["id"], {"base_revision": 0, "design": bad})

    def test_revisions_and_optimistic_locking(self):
        cl, d1 = self.confirmed_cluster()
        self.assertEqual(d1["revision"], 1)
        d2 = self.store.save_draft(ALICE, cl["id"], {"base_revision": 1, "design": two_nic_design(workers=3)})
        self.assertEqual(d2["revision"], 2)
        self.assertFalse(d2["confirmed"])
        with self.assertRaises(Conflict) as ctx:
            self.store.save_draft(ALICE, cl["id"], {"base_revision": 1, "design": two_nic_design(workers=4)})
        self.assertEqual(ctx.exception.code, "REVISION_CONFLICT")
        self.assertEqual(ctx.exception.details["current_revision"], 2)
        self.assertEqual(self.store.get_draft(ALICE, cl["id"], 1)["design"]["nodes"]["workers"], 2)
        revs = self.store.list_revisions(ALICE, cl["id"])
        self.assertEqual([r["revision"] for r in revs["planned"]], [1, 2])
        self.assertIsNone(revs["applied"])
        self.assertIsNone(revs["observed"])
        with self.assertRaises(Invalid):
            self.store.save_draft(ALICE, cl["id"], {"design": two_nic_design()})

    def test_confirmed_requires_step_12(self):
        cu, site, prj, svc, bst = self.hierarchy()
        cl = self.store.create_cluster(ALICE, svc["id"], {"name": "p", "site_id": site["id"]})
        with self.assertRaises(Invalid):
            self.store.save_draft(ALICE, cl["id"], {"base_revision": 0, "confirmed": True, "wizard_step": 5, "design": two_nic_design()})

    def test_credentials_are_refused(self):
        cu, site, prj, svc, bst = self.hierarchy()
        cl = self.store.create_cluster(ALICE, svc["id"], {"name": "p", "site_id": site["id"]})
        for key in ("ssh_private_key", "kubeconfig", "admin_password", "api_token"):
            with self.subTest(key=key), self.assertRaises(Invalid):
                self.store.save_draft(ALICE, cl["id"], {"base_revision": 0, "design": two_nic_design(**{key: "x"})})
        self.assertEqual(self.store.get_cluster(ALICE, cl["id"])["latest_revision"], 0)


class TestBuildPlans(Base):
    # Sprint test 6
    def test_unresolved_os_release_and_digests_plan_but_not_installable(self):
        cl, _ = self.confirmed_cluster(two_nic_design(os_release=""))
        job = self.store.create_build_plan(ALICE, {"cluster_id": cl["id"]})
        self.assertEqual(job["state"], PLAN_ONLY_STATE)
        self.assertFalse(job["bundle_installable"])
        self.assertEqual(job["package_kind"], "PLAN_ONLY")
        codes = {b["code"] for b in job["install_blockers"]}
        self.assertTrue({"OS_RELEASE_UNRESOLVED", "ARTIFACTS_NOT_RESOLVED", "CAPABILITY_UNCONFIRMED"} <= codes)
        self.assertEqual(job["capability"]["status"], UNCONFIRMED)
        self.assertEqual(job["required_assets"]["resolved"], [])
        self.assertEqual([h["state"] for h in job["history"]], ["DRAFT", "VALIDATING", PLAN_ONLY_STATE])
        dl = self.store.download_build_plan(ALICE, job["job_id"])
        self.assertFalse(dl["bundle_installable"])
        self.assertFalse(dl["plan"]["bundle_installable"])
        self.assertNotIn("VERIFIED", json.dumps({k: v for k, v in dl.items() if k != "approved_spec_snapshot"}).replace("NOT_VERIFIED", ""))

    # Sprint test 7
    def test_ha_without_vip_saves_but_blocks_install(self):
        cl, d = self.confirmed_cluster(two_nic_design(api_endpoint=None))
        self.assertEqual(d["revision"], 1)
        job = self.store.create_build_plan(ALICE, {"cluster_id": cl["id"]})
        self.assertEqual(job["state"], PLAN_ONLY_STATE)
        self.assertIn("HA_API_VIP_UNRESOLVED", {b["code"] for b in job["install_blockers"]})
        cl2, _ = self.confirmed_cluster(two_nic_design(api_endpoint="10.10.20.10"), code="ACME-VIP")
        job2 = self.store.create_build_plan(ALICE, {"cluster_id": cl2["id"]})
        self.assertNotIn("HA_API_VIP_UNRESOLVED", {b["code"] for b in job2["install_blockers"]})

    def test_unconfirmed_draft_cannot_be_planned(self):
        cl, _ = self.confirmed_cluster()
        self.store.save_draft(ALICE, cl["id"], {"base_revision": 1, "confirmed": False, "design": two_nic_design()})
        with self.assertRaises(Conflict) as ctx:
            self.store.create_build_plan(ALICE, {"cluster_id": cl["id"]})
        self.assertEqual(ctx.exception.code, "DRAFT_NOT_CONFIRMED")
        self.assertEqual(self.store.create_build_plan(ALICE, {"cluster_id": cl["id"], "spec_revision": 1})["state"], PLAN_ONLY_STATE)

    def test_invalid_design_is_blocked_not_planned(self):
        bad = two_nic_design()
        bad["networks"][0]["vlan_id"] = None  # tagged without VLAN ID
        cl, _ = self.confirmed_cluster(bad)
        job = self.store.create_build_plan(ALICE, {"cluster_id": cl["id"]})
        self.assertEqual(job["state"], "BLOCKED")
        self.assertTrue(job["errors"])
        self.assertIsNone(self.store.download_build_plan(ALICE, job["job_id"])["plan"])

    def test_bastion_nfs_validation_source_label(self):
        cl, _ = self.confirmed_cluster(two_nic_design(csi="unknown", bastion_nfs_validation=True))
        job = self.store.create_build_plan(ALICE, {"cluster_id": cl["id"]})
        self.assertEqual(job["storage_source"]["label"], BASTION_NFS_LABEL)
        self.assertEqual(job["storage_source"]["path"], "/playcecloud/data/nfsshare")
        self.assertFalse(job["storage_source"]["production"])
        self.assertIn("기본 예시이며 실제 장비 성능에 맞춰 튜닝됩니다", job["performance_note"])
        cl2, _ = self.confirmed_cluster(two_nic_design(csi="ceph-csi", bastion_nfs_validation=False), code="ACME-CSI")
        self.assertEqual(self.store.create_build_plan(ALICE, {"cluster_id": cl2["id"]})["storage_source"]["kind"], "CUSTOMER_STORAGE")

    def test_live_operations_and_upgrade_refused(self):
        cl, _ = self.confirmed_cluster()
        with self.assertRaises(Invalid) as ctx:
            self.store.create_build_plan(ALICE, {"cluster_id": cl["id"], "dry_run": False})
        self.assertEqual(ctx.exception.code, "LIVE_EXECUTION_REFUSED")
        with self.assertRaises(Invalid) as ctx:
            self.store.create_build_plan(ALICE, {"cluster_id": cl["id"], "operation": "upgrade"})
        self.assertEqual(ctx.exception.code, "OPERATION_NOT_AVAILABLE")

    def test_plan_uses_server_hierarchy_not_client_ids(self):
        design = two_nic_design()
        design["customer_id"] = "CUST-SPOOF"
        cl, _ = self.confirmed_cluster(design)
        job = self.store.create_build_plan(ALICE, {"cluster_id": cl["id"]})
        snap = self.store.download_build_plan(ALICE, job["job_id"])["approved_spec_snapshot"]
        self.assertEqual(snap["customer"]["id"], cl["customer_id"])
        self.assertEqual(snap["bastion"]["customer_id"], cl["customer_id"])


class TestCapabilities(unittest.TestCase):
    def test_shipped_catalog_never_claims_support(self):
        cat = CapabilityCatalog.load()
        for engine in ("kubespray", "kubeadm", "capi"):
            self.assertEqual(cat.evaluate(engine, "Ubuntu", "24.04", "amd64", "v1.31.0").status, UNCONFIRMED)
        self.assertEqual(cat.evaluate("rke2", "Ubuntu", "24.04", "amd64").status, UNSUPPORTED)

    def test_release_pinned_fixture_distinguishes_three_states(self):
        engines = {"engines": [{"id": "kubespray"}, {"id": "kubeadm"}]}
        caps = {
            "release_pinned": True, "release": "fixture-0",
            "playce_verified_matrix": [{"engine": "kubespray", "os": "Rocky Linux", "os_release": "9.4", "arch": "amd64",
                                        "kubernetes_versions": ["v1.30.4"]}],
            "unsupported": [{"engine": "kubeadm", "os": "Ubuntu", "os_release": "18.04", "arch": "amd64", "reason": "EOL fixture"}],
        }
        cat = CapabilityCatalog(caps, engines)
        self.assertEqual(cat.evaluate("kubespray", "Rocky Linux", "9.4", "amd64", "v1.30.4").status, SUPPORTED)
        self.assertEqual(cat.evaluate("kubespray", "Rocky Linux", "9.4", "amd64", "v1.31.0").status, UNCONFIRMED)
        self.assertEqual(cat.evaluate("kubeadm", "Ubuntu", "18.04", "amd64", "v1.30.4").status, UNSUPPORTED)
        self.assertEqual(cat.evaluate("kubespray", "Rocky Linux", "", "amd64", "v1.30.4").status, UNCONFIRMED)


class TestMockupConverter(unittest.TestCase):
    def test_converter_maps_networks_and_preserves_unknown(self):
        spec = {"cluster": "prod-a", "engine": "kubespray", "os": "Ubuntu 24.04", "arch": "amd64", "cp": 3, "workers": 2,
                "storage": "unknown", "bastionNfs": True, "cpCpu": 8, "futureField": 1,
                "physicalNetworks": [{"id": "n1", "role": "api", "cidr": "10.0.0.0/24", "vlanMode": "tagged", "vlan": "120",
                                      "switchName": "TOR", "nodeAttachments": [{"node": "cp-01", "interface": "ens224",
                                                                                "vlanInterface": "ens224.120", "ip": "", "switchPort": "Eth1/9"}]}]}
        design, notices = from_mockup_v08(spec)
        self.assertEqual((design["os"], design["os_release"]), ("Ubuntu", "24.04"))
        self.assertEqual(design["networks"][0]["vlan_id"], 120)
        self.assertEqual(design["networks"][0]["attachments"][0]["port"], "Eth1/9")
        self.assertIsNone(design["networks"][0]["attachments"][0]["ip_cidr"])
        self.assertEqual(design["ui_extra"], {"cpCpu": 8, "futureField": 1})
        self.assertTrue(any("futureField" in n for n in notices))
        self.assertEqual(split_os("other"), ("", ""))


if __name__ == "__main__":
    unittest.main()
