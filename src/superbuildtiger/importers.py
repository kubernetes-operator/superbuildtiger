"""Explicit, versioned converters from the browser mockup model to the normalized design.

The v0.8 HTML mockup keeps a flat camelCase `spec` per cluster (localStorage model).
It is NOT API-compatible; this module maps known fields and preserves every other
field under `ui_extra` with a converter notice, so nothing is silently dropped.
"""
from __future__ import annotations

import re

MOCKUP_FORMAT = "mockup-v0.8"

# Fields mapped into the normalized design.
_MAPPED = {
    "cluster", "context", "engine", "installMode", "os", "arch", "apiEndpoint", "gatewayAddress",
    "cni", "storage", "externalCsiName", "cp", "workers", "networkNodes", "infraNodes", "monitor",
    "metrics", "gateway", "podCidr", "svcCidr", "validation", "bundle", "policy", "bastionNfs",
    "physicalNetworks", "routing", "physicalMtu", "kubernetesVersion", "kubesprayVersion",
    "installNodes", "sshUser",
}
# Hierarchy fields: authoritative copies live in server entities, not in the design.
_HIERARCHY = {
    "customer", "customerId", "project", "projectCode", "service", "year", "site", "bastionRef",
    "bastionHost", "bastionExport",
}
# Known UI/planning hints carried as-is (not yet normalized in Sprint 01).
_KNOWN_UI = {
    "environment", "provider", "management", "runner", "profile", "cpCpu", "cpMem",
    "workerCpu", "workerMem", "nic", "nfsServer", "pvcSize", "networkIsolation", "tuning", "apiTiming",
    "gatewayTiming", "bastionUsage", "nfsPath",
}

_SECRET_KEY = re.compile(
    r"(password|passwd|secret|token|private[_-]?key|ssh[_-]?key|kubeconfig|client[_-]?key|credential)",
    re.IGNORECASE,
)


def find_secret_like_keys(value, path: str = "$") -> list[str]:
    """Return JSON paths whose key names look like credential material."""
    hits: list[str] = []
    if isinstance(value, dict):
        for k, v in value.items():
            p = f"{path}.{k}"
            if isinstance(k, str) and _SECRET_KEY.search(k) and v not in (None, "", [], {}):
                hits.append(p)
            hits.extend(find_secret_like_keys(v, p))
    elif isinstance(value, list):
        for i, v in enumerate(value):
            hits.extend(find_secret_like_keys(v, f"{path}[{i}]"))
    return hits


def _blank(v):
    return v is None or (isinstance(v, str) and not v.strip())


def _int_or_none(v):
    if _blank(v):
        return None
    try:
        return int(v)
    except (TypeError, ValueError):
        return v  # keep as-is so validation reports it


def split_os(value: str | None) -> tuple[str, str]:
    if _blank(value) or value == "other":
        return "", ""
    parts = str(value).strip().split()
    if len(parts) >= 2 and re.match(r"^\d", parts[-1]):
        return " ".join(parts[:-1]), parts[-1]
    return str(value).strip(), ""


def _network(n: dict, idx: int) -> dict:
    vlan_mode = n.get("vlanMode") or ("tagged" if not _blank(n.get("vlan")) else "untagged")
    attachments = []
    for a in n.get("nodeAttachments") or []:
        if not isinstance(a, dict):
            continue
        attachments.append({
            "node_id": a.get("node") or a.get("node_id") or "",
            "interface": a.get("interface") or None,
            "bond": a.get("bond") or None,
            "vlan_interface": a.get("vlanInterface") or a.get("vlan_interface") or None,
            "ip_cidr": a.get("ip") or a.get("ip_cidr") or None,
            "mtu": _int_or_none(a.get("mtu")),
            "switch": a.get("switch") or n.get("switchName") or None,
            "port": a.get("switchPort") or a.get("port") or None,
        })
    return {
        "id": str(n.get("id") or f"net-{idx + 1}"),
        "purpose": n.get("role") or n.get("purpose") or "custom",
        "name": n.get("name") or None,
        "vlan_mode": vlan_mode,
        "vlan_id": _int_or_none(n.get("vlan")) if vlan_mode == "tagged" else None,
        "subnet": n.get("cidr") or n.get("subnet") or None,
        "gateway": n.get("gateway") or None,
        "mtu": _int_or_none(n.get("mtu")),
        "switch": n.get("switchName") or None,
        "routing": n.get("routing") or None,
        "attachments": attachments,
    }


def _site(v) -> str:
    """Blank (or the UI's '미정') means: entered on site by install.sh."""
    v = str(v or "").strip()
    return "" if v in ("미정", "현장 입력", "TBD") else v


def _inv_node(n: dict) -> dict:
    roles = n.get("roles")
    if isinstance(roles, str):
        roles = [r.strip() for r in roles.split(",") if r.strip()]
    return {"name": _site(n.get("name")), "ip": _site(n.get("ip")),
            "roles": [str(r) for r in (roles or [])]}


def from_mockup_v08(spec: dict) -> tuple[dict, list[str]]:
    """Convert a browser `cluster().spec` into a normalized design + converter notices."""
    if not isinstance(spec, dict):
        raise ValueError("mockup spec must be an object")
    notices: list[str] = []
    os_name, os_release = split_os(spec.get("os"))
    addons = []
    if spec.get("metrics"):
        addons.append("metrics-server")
    if spec.get("monitor") and spec.get("monitor") != "none":
        addons.append("monitoring")
    if spec.get("gateway"):
        addons.append("gateway")
    design = {
        "name": spec.get("cluster") or "",
        "context": spec.get("context") or None,
        "engine": spec.get("engine") or "",
        "mode": spec.get("installMode") or "airgap",
        "os": os_name,
        "os_release": os_release,
        "arch": spec.get("arch") or "",
        "kubernetes_version": spec.get("kubernetesVersion") or "",
        # kubeadm bundles are built from a Kubespray asset set too, so the release line applies to both
        "engine_release": spec.get("kubesprayVersion") if spec.get("engine", "kubespray") in ("kubespray", "kubeadm") else None,
        "api_endpoint": None if _blank(spec.get("apiEndpoint")) else spec["apiEndpoint"],
        "gateway_endpoint": None if _blank(spec.get("gatewayAddress")) else spec["gatewayAddress"],
        "cni": spec.get("cni") or None,
        "cni_routing": spec.get("routing") or None,
        "physical_mtu": _int_or_none(spec.get("physicalMtu")),
        "csi": spec.get("storage") or "unknown",
        "external_csi_name": spec.get("externalCsiName") or None,
        "monitoring_profile": spec.get("monitor") or None,
        "nodes": {
            "control_plane": _int_or_none(spec.get("cp")) or 0,
            "workers": _int_or_none(spec.get("workers")) or 0,
            "network": _int_or_none(spec.get("networkNodes")) or 0,
            "infra": _int_or_none(spec.get("infraNodes")) or 0,
        },
        "pod_cidr": spec.get("podCidr") or None,
        "service_cidr": spec.get("svcCidr") or None,
        "networks": [_network(n, i) for i, n in enumerate(spec.get("physicalNetworks") or []) if isinstance(n, dict)],
        "addons": addons,
        "bundle_mode": spec.get("bundle") or "selected",
        "certificate_policy": spec.get("policy") or None,
        "bastion_nfs_validation": bool(spec.get("bastionNfs")),
        "validation": {"profile": spec.get("validation") or None},
        "inventory": {
            "ssh_user": _site(spec.get("sshUser")),
            "nodes": [_inv_node(n) for n in (spec.get("installNodes") or []) if isinstance(n, dict)],
        },
        "ui_extra": {},
    }
    if os_name and not os_release:
        notices.append(f"os '{spec.get('os')}' has no release number; OS release left unresolved")
    for k, v in spec.items():
        if k in _MAPPED or k in _HIERARCHY:
            continue
        design["ui_extra"][k] = v
        if k not in _KNOWN_UI:
            notices.append(f"unknown mockup field '{k}' preserved in ui_extra (not interpreted)")
    return design, notices
