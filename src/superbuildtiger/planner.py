"""Deterministic, metadata-only bundle planning; no network or OS side effects."""
from __future__ import annotations
import hashlib
import json
from pathlib import Path
from datetime import datetime, timezone
from .adapters import ADAPTERS
from .validation import validate


def stable_json(v: object) -> str:
    return json.dumps(v, ensure_ascii=False, indent=2, sort_keys=True) + "\n"


def make_plan(spec: dict) -> tuple[dict, dict, bytes]:
    """Pure function: (plan, requirements, spec_snapshot_bytes). No files written."""
    result = validate(spec)
    if not result["valid"]:
        raise ValueError("Cannot plan invalid spec:\n" + "\n".join(result["errors"]))
    c = spec["cluster"]
    adapter = ADAPTERS[c["engine"]]
    spec_bytes = stable_json(spec).encode("utf-8")
    sha = hashlib.sha256(spec_bytes).hexdigest()
    plan = {
        "schema": "playce.superbuildtiger.build-plan/v0.8",
        "planning_only": True,
        "bundle_installable": False,
        "source_spec_sha256": sha,
        "customer_id": spec["customer"]["id"],
        "project_id": spec["project"]["id"],
        "site_id": spec["site"]["id"],
        "service_id": spec["service"]["id"],
        "cluster_id": c["id"],
        "bastion_id": c.get("bastion_id"),
        "target_arch": c["arch"],
        "mode": c.get("mode", "airgap"),
        "engine": adapter.describe(spec),
        "status": "PLAN_ONLY_NOT_READY_FOR_INSTALL",
        "deferred_install_blockers": [w for w in result["warnings"] if w.startswith("DEFERRED")],
        "warnings": result["warnings"],
        "topology_diagrams_planned": ["big-picture", "hardware", "network", "software", "interfaces"],
        "addons_selected": c.get("addons", []),
        "validation_storage": (
            "BASTION_NFS_VALIDATION_ONLY" if spec.get("bastion", {}).get("nfs_validation")
            else "CUSTOMER_STORAGE_OR_UNRESOLVED"
        ),
        "estimated_bundle_size": None,
        "verified_artifacts": 0,
        "security_note": "No credentials, kubeconfig, SSH key or cluster token included"
    }
    reqs = {
        "schema": "playce.superbuildtiger.dependencies/v0.8",
        "planning_only": True,
        "assets": [],
        "unresolved_requirements": [
            "Pin an exact compatible Kubespray/engine release",
            "Fetch OS repository metadata and dependency closure for selected OS/architecture",
            "Resolve OCI images by sha256 digest (all arches and init/hook images)",
            "Resolve Helm chart versions and every transitive image",
            "Verify download SHA256, licensing and signatures",
            "Package tested offline Runner, OS baseline, validation tool suite",
        ],
        "note": "EMPTY assets list means NOT resolved; not an empty successful installer",
    }
    return plan, reqs, spec_bytes


README_TEXT = (
    "Playce Kube planning prototype v0.8\n"
    "THIS IS NOT AN INSTALLABLE BUNDLE. No images, binaries, Helm charts or offline packages have been downloaded.\n"
    "No Kubernetes cluster, OS or Bastion system was changed.\n"
)


def build_plan(spec: dict, output: Path) -> dict:
    plan, reqs, spec_bytes = make_plan(spec)
    output.mkdir(parents=True, exist_ok=True)
    (output / "package-plan.json").write_text(stable_json(plan), encoding="utf-8")
    (output / "requirements.json").write_text(stable_json(reqs), encoding="utf-8")
    (output / "approved-spec-snapshot.json").write_bytes(spec_bytes)
    (output / "README.txt").write_text(README_TEXT, encoding="utf-8")
    return plan
