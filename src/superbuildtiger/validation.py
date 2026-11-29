"""Simple, intentionally strict validation for demonstrator specs.

Not a substitute for production JSON Schema / release capability validation.
"""
from __future__ import annotations
from ipaddress import ip_network, ip_interface

ALLOWED_ENGINES = {"kubespray", "kubeadm", "capi"}
ALLOWED_VLAN = {"tagged", "untagged"}


def validate(spec: dict) -> dict:
    errors = []
    warnings = []
    required_paths = (
        ("customer", "id"), ("project", "id"), ("site", "id"),
        ("service", "id"), ("cluster", "id"), ("cluster", "os"),
        ("cluster", "arch"), ("cluster", "engine"),
    )
    if not isinstance(spec, dict):
        return {"valid": False, "errors": ["Root must be JSON object"], "warnings": []}
    for parent, key in required_paths:
        v = spec.get(parent)
        if not isinstance(v, dict) or not isinstance(v.get(key), str) or not v[key].strip():
            errors.append(f"{parent}.{key}: required non-empty string")
    c = spec.get("cluster", {})
    if not isinstance(c, dict):
        c = {}
    engine = c.get("engine")
    if engine not in ALLOWED_ENGINES:
        errors.append("cluster.engine: must be kubespray, kubeadm or capi")
    nodes = c.get("nodes", {})
    if not isinstance(nodes, dict):
        nodes = {}
    try:
        cp = int(nodes.get("control_plane", 0))
        worker = int(nodes.get("workers", -1))
        network = int(nodes.get("network", 0))
        infra = int(nodes.get("infra", 0))
        if cp < 1 or worker < 0 or network < 0 or infra < 0:
            errors.append("cluster.nodes: counts must be nonnegative, Control Plane >= 1")
    except (TypeError, ValueError):
        cp = worker = 0
        errors.append("cluster.nodes: invalid node counts")
    if cp == 2 or (cp > 1 and cp % 2 == 0):
        warnings.append("Control Plane/etcd quorum: even CP count is atypical; independently validate HA topology")
    if cp == 1:
        warnings.append("Single Control Plane is not HA; dedicated operational SLA required")
    if cp > 1 and not c.get("api_endpoint"):
        warnings.append("DEFERRED INSTALL BLOCKER: HA API VIP/LB not specified; must be known before deployment preflight")
    if not c.get("kubernetes_version"):
        warnings.append("Target Kubernetes version not pinned; cannot create verified installable bundle")
    if not c.get("os_release"):
        warnings.append("OS release is not release-verified; runtime support matrix validation required")
    if engine == "capi" and not c.get("management_cluster"):
        warnings.append("CAPI management cluster and infrastructure provider must be confirmed before bundle generation")
    cluster_net = c.get("networks", [])
    if not isinstance(cluster_net, list):
        cluster_net = []
        errors.append("cluster.networks: must be list")
    seen = set()
    for i, net in enumerate(cluster_net):
        if not isinstance(net, dict):
            errors.append(f"cluster.networks[{i}]: must be object")
            continue
        nid = net.get("id")
        if not isinstance(nid, str) or not nid:
            errors.append(f"cluster.networks[{i}].id: required")
        elif nid in seen:
            errors.append(f"cluster.networks[{i}].id: duplicate {nid}")
        seen.add(nid)
        vlan_mode = net.get("vlan_mode", "untagged")
        if vlan_mode not in ALLOWED_VLAN:
            errors.append(f"cluster.networks[{i}].vlan_mode: invalid")
        vlan_id = net.get("vlan_id")
        if vlan_mode == "tagged" and (not isinstance(vlan_id, int) or not 1 <= vlan_id <= 4094):
            errors.append(f"cluster.networks[{i}].vlan_id: tagged network requires integer 1..4094")
        if net.get("subnet"):
            try: ip_network(net["subnet"], strict=False)
            except ValueError: errors.append(f"cluster.networks[{i}].subnet: invalid CIDR")
        for j, a in enumerate(net.get("attachments", [])):
            if not isinstance(a, dict):
                errors.append(f"network {nid} attachment {j}: must be object")
                continue
            if a.get("ip_cidr"):
                try: ip_interface(a["ip_cidr"])
                except ValueError: errors.append(f"network {nid} attachment {j}: invalid ip_cidr")
            for fld in ("interface", "bond", "vlan_interface"):
                if isinstance(a.get(fld), str) and "/" in a[fld]:
                    errors.append(f"network {nid} attachment {j}.{fld}: compound '/' value; use separate interface/bond/VLAN fields")
            if a.get("vlan_interface") and not a.get("interface") and not a.get("bond"):
                warnings.append(f"network {nid} attachment {j}: VLAN interface present without physical/bond parent")
    bastion = spec.get("bastion", {})
    if not isinstance(bastion, dict):
        bastion = {}
    if c.get("bastion_id") and bastion.get("id") != c.get("bastion_id"):
        errors.append("cluster.bastion_id does not resolve to bastion.id")
    if bastion.get("customer_id") and spec.get("customer", {}).get("id") != bastion["customer_id"]:
        errors.append("Cross-customer Bastion references blocked by default")
    if bastion.get("nfs_validation") and not bastion.get("nfs_export"):
        warnings.append("Validation-only Bastion NFS selected but export path missing")
    if not bastion.get("host"):
        warnings.append("Bastion IP/FQDN is deferred; runtime connectivity must be checked before install")
    addons = c.get("addons", [])
    if not isinstance(addons, list):
        errors.append("cluster.addons: must be array")
    return {"valid": not errors, "errors": errors, "warnings": warnings}
