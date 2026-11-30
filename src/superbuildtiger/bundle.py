"""Installable Kubespray bundle generator (ADR 0006).

Produces a self-contained archive the operator downloads (or copies) to the customer site and runs
there: generated Kubespray inventory + group_vars, `install.sh`, a Korean install guide, SHA256SUMS,
and — for air-gap mode — the pre-fetched, checksum-verified offline assets from the AssetStore.

This module only reads/writes local files. It never runs SSH, ansible, container runtimes or
downloads; the generated `install.sh` does that at the site, under the operator's control.

A bundle is only produced when every readiness check passes (`check_readiness`). Anything else
is refused with the failing checks, so a placeholder is never labelled installable.
"""
from __future__ import annotations

import hashlib
import io
import ipaddress
import json
import os
import re
import shlex
import tarfile
import time
from dataclasses import dataclass, field
from datetime import datetime, timezone
from pathlib import Path

from .assets import AssetSet, AssetStore, norm_kube

BUNDLE_SCHEMA = "playce.superbuildtiger.installer-bundle/v1"
TEMPLATES = Path(__file__).resolve().parent / "bundle_templates"
RUNNER_IMAGE = "quay.io/kubespray/kubespray:{tag}"
REGISTRY_PORT = 5000
FILES_PORT = 8080

# design value -> kubespray kube_network_plugin
CNI_MAP = {"calico": "calico", "cilium": "cilium", "flannel": "flannel", "kube-ovn": "kube-ovn",
           "kube-router": "kube-router", "macvlan": "macvlan", "cni": "cni"}
NODE_ROLES = ("control-plane", "worker", "infra", "network")
_HOSTNAME = re.compile(r"^[a-z0-9]([a-z0-9-]{0,61}[a-z0-9])?$")
_FQDN = re.compile(r"^(?=.{1,253}$)([A-Za-z0-9]([A-Za-z0-9-]{0,61}[A-Za-z0-9])?)(\.[A-Za-z0-9]([A-Za-z0-9-]{0,61}[A-Za-z0-9])?)*$")
_USER = re.compile(r"^[a-z_][a-z0-9_-]{0,31}$")
_KUBE = re.compile(r"^v?\d+\.\d+\.\d+$")
_CIDR_KEYS = (("pod_cidr", "kube_pods_subnet"), ("service_cidr", "kube_service_addresses"))


# ----------------------------------------------------------------------------- helpers
def is_ip(v: str) -> bool:
    try:
        ipaddress.ip_address(v)
        return True
    except (ValueError, TypeError):
        return False


def is_host(v) -> bool:
    return isinstance(v, str) and (is_ip(v) or bool(_FQDN.match(v)))


def split_endpoint(v: str | None) -> tuple[str | None, int]:
    """'10.0.0.10', '10.0.0.10:6443', 'api.example.com:8443', 'https://x:6443' -> (host, port)."""
    if not v or not isinstance(v, str):
        return None, 6443
    s = re.sub(r"^https?://", "", v.strip()).rstrip("/")
    m = re.match(r"^\[?([^\]]+?)\]?(?::(\d{1,5}))?$", s)
    if not m:
        return None, 6443
    return m.group(1), int(m.group(2) or 6443)


def kube_version_value(tag: str, version: str) -> str:
    """Kubespray < v2.28 expects `kube_version: v1.x.y`; v2.28+ expects `1.x.y` (verified upstream)."""
    m = re.match(r"^v?(\d+)\.(\d+)", tag or "")
    old = bool(m) and (int(m.group(1)), int(m.group(2))) < (2, 28)
    v = norm_kube(version)
    return ("v" + v) if old else v


def to_yaml(value, indent: int = 0) -> str:
    """Tiny YAML emitter: strings are JSON-quoted (valid YAML), keys plain when safe."""
    pad = "  " * indent

    def key(k):
        return k if re.match(r"^[A-Za-z0-9_.-]+$", str(k)) else json.dumps(str(k), ensure_ascii=False)

    def scalar(v):
        if v is None:
            return "null"
        if isinstance(v, bool):
            return "true" if v else "false"
        if isinstance(v, (int, float)):
            return str(v)
        return json.dumps(str(v), ensure_ascii=False)

    lines: list[str] = []
    if isinstance(value, dict):
        if not value:
            return pad + "{}\n"
        for k, v in value.items():
            if isinstance(v, (dict, list)) and v:
                lines.append(f"{pad}{key(k)}:\n{to_yaml(v, indent + 1)}")
            elif isinstance(v, dict):
                lines.append(f"{pad}{key(k)}: {{}}\n")
            elif isinstance(v, list):
                lines.append(f"{pad}{key(k)}: []\n")
            else:
                lines.append(f"{pad}{key(k)}: {scalar(v)}\n")
    elif isinstance(value, list):
        for v in value:
            if isinstance(v, (dict, list)) and v:
                body = to_yaml(v, indent + 1)
                lines.append(f"{pad}- {body.lstrip()}")
            else:
                lines.append(f"{pad}- {scalar(v)}\n")
    else:
        lines.append(pad + scalar(value) + "\n")
    return "".join(lines)


def safe_name(v: str) -> str:
    s = re.sub(r"[^a-z0-9-]+", "-", (v or "cluster").lower()).strip("-")
    return (s or "cluster")[:40]


# ----------------------------------------------------------------------------- readiness
@dataclass
class Check:
    code: str
    ok: bool
    message: str
    severity: str = "blocker"  # blocker | warning | info

    def as_dict(self):
        return {"code": self.code, "ok": self.ok, "message": self.message, "severity": self.severity}


@dataclass
class Readiness:
    mode: str
    checks: list[Check] = field(default_factory=list)
    asset_set: AssetSet | None = None
    asset_candidates: list[AssetSet] = field(default_factory=list)
    kubernetes_version: str | None = None
    needs_ack: bool = False

    @property
    def ready(self) -> bool:
        return all(c.ok for c in self.checks if c.severity == "blocker")

    def add(self, code, ok, message, severity="blocker"):
        self.checks.append(Check(code, bool(ok), message, severity))

    def as_dict(self) -> dict:
        return {
            "mode": self.mode, "ready": self.ready,
            "kubernetes_version": self.kubernetes_version,
            "requires_unverified_release_ack": self.needs_ack,
            "checks": [c.as_dict() for c in self.checks],
            "blockers": [c.as_dict() for c in self.checks if c.severity == "blocker" and not c.ok],
            "asset_set": self.asset_set.as_dict() if self.asset_set else None,
            "asset_candidates": [{"kubernetes_version": s.kubernetes_version, "verified": s.verified}
                                 for s in self.asset_candidates],
        }


def inventory_of(design: dict) -> dict:
    inv = design.get("inventory") or {}
    return {"ssh_user": inv.get("ssh_user") or "", "nodes": [n for n in inv.get("nodes") or [] if isinstance(n, dict)]}


def check_readiness(spec: dict, design: dict, *, confirmed: bool, release_line: dict | None,
                    release_error: str | None, playce_verified: bool, assets: AssetStore,
                    mode: str | None = None, accept_unverified_release: bool = False) -> Readiness:
    c = spec["cluster"]
    mode = mode or c.get("mode") or "airgap"
    r = Readiness(mode=mode)
    r.add("MODE", mode in ("airgap", "online"), f"설치 방식: {mode}" if mode in ("airgap", "online") else f"알 수 없는 설치 방식 {mode!r}")
    r.add("STEP12_CONFIRMED", confirmed, "12단계 설계 확정" if confirmed else "12단계 설계를 먼저 확정하세요")
    engine = c.get("engine")
    r.add("ENGINE_SUPPORTED", engine == "kubespray",
          "엔진 Kubespray" if engine == "kubespray" else f"{engine}: 설치 번들은 현재 Kubespray만 지원 (kubeadm·CAPI 후속)")

    # release
    tag = release_line["tag"] if release_line else None
    r.add("ENGINE_RELEASE", bool(release_line), f"Kubespray {tag} (commit {release_line['commit'][:12]})" if release_line
          else f"Kubespray 릴리스 해석 실패: {release_error}")
    if release_line and not playce_verified:
        r.needs_ack = True
        r.add("RELEASE_ACK", accept_unverified_release,
              f"{tag}는 upstream 릴리스이며 Playce 검증 전입니다 — 사용 승인 {'완료' if accept_unverified_release else '필요'}")

    # kubernetes version
    kv_in = (c.get("kubernetes_version") or "").strip()
    if kv_in and not _KUBE.match(kv_in):
        r.add("KUBERNETES_VERSION", False, f"Kubernetes 버전 {kv_in!r}: x.y.z 형식이어야 합니다 (비우면 릴리스 기본값)")
    elif release_line:
        minors = release_line.get("kubernetes_minors")
        if kv_in and minors and ".".join(norm_kube(kv_in).split(".")[:2]) not in minors:
            r.add("KUBERNETES_VERSION", False, f"Kubernetes {kv_in}는 {tag}에서 제공하지 않음 (지원 {', '.join(minors)})")
        else:
            r.kubernetes_version = norm_kube(kv_in) or norm_kube(release_line.get("kubernetes_default"))
            r.add("KUBERNETES_VERSION", True, f"Kubernetes {r.kubernetes_version}" + ("" if kv_in else " (릴리스 기본값)"))

    # nodes / inventory
    inv = inventory_of(design)
    nodes = inv["nodes"]
    want = c.get("nodes") or {}
    cp_n = int(want.get("control_plane") or 0)
    errs: list[str] = []
    names, ips = set(), set()
    for i, n in enumerate(nodes):
        nm, ip = str(n.get("name") or "").strip(), str(n.get("ip") or "").strip()
        roles = n.get("roles") or []
        if not _HOSTNAME.match(nm):
            errs.append(f"{i + 1}번 노드 이름 {nm!r}: 소문자·숫자·하이픈(RFC1123)")
        if not is_ip(ip):
            errs.append(f"{nm or i + 1}: IP {ip!r} 형식 오류")
        if not roles or any(x not in NODE_ROLES for x in roles):
            errs.append(f"{nm or i + 1}: 역할 {roles} (허용 {', '.join(NODE_ROLES)})")
        if nm in names:
            errs.append(f"노드 이름 중복 {nm}")
        if ip in ips:
            errs.append(f"IP 중복 {ip}")
        names.add(nm)
        ips.add(ip)
    cps = [n for n in nodes if "control-plane" in (n.get("roles") or [])]
    if not nodes:
        errs.append("설치 대상 노드(이름·IP·역할)를 입력하세요")
    elif not cps:
        errs.append("control-plane 노드가 최소 1대 필요합니다")
    elif len(cps) % 2 == 0:
        errs.append(f"control-plane(etcd) {len(cps)}대: 홀수여야 합니다")
    total_want = sum(int(want.get(k) or 0) for k in ("control_plane", "workers", "network", "infra"))
    if nodes and cp_n and len(cps) != cp_n:
        errs.append(f"설계상 Control Plane {cp_n}대 ≠ 입력 {len(cps)}대")
    if nodes and total_want and len(nodes) != total_want:
        errs.append(f"설계상 노드 {total_want}대 ≠ 입력 {len(nodes)}대 (설계 또는 노드 목록을 맞추세요)")
    r.add("INVENTORY", not errs, "; ".join(errs) if errs else f"노드 {len(nodes)}대 (control-plane {len(cps)})")
    su = inv["ssh_user"]
    r.add("SSH_USER", bool(_USER.match(su or "")), f"SSH 사용자 {su}" if _USER.match(su or "") else "SSH 접속 사용자 이름을 입력하세요 (sudo 권한 필요; 키는 번들에 포함하지 않음)")

    # network values
    cni = (c.get("cni") or "").lower()
    r.add("CNI", cni in CNI_MAP, f"{cni}" if cni in CNI_MAP else f"CNI {cni or '미정'}: Kubespray 지원 플러그인 선택 필요 ({', '.join(CNI_MAP)})")
    for key, _ in _CIDR_KEYS:
        v = c.get(key)
        if v:
            try:
                ipaddress.ip_network(v, strict=False)
                r.add(key.upper(), True, f"{key} {v}", "info")
            except ValueError:
                r.add(key.upper(), False, f"{key} {v!r} 형식 오류")
    api_host, api_port = split_endpoint(c.get("api_endpoint"))
    if c.get("api_endpoint"):
        r.add("API_ENDPOINT", is_host(api_host or ""), f"외부 API LB {api_host}:{api_port} (LB는 현장에서 사전 구성 필요)"
              if is_host(api_host or "") else f"API 주소 {c.get('api_endpoint')!r} 형식 오류")
    elif len(cps) > 1:
        r.add("API_ENDPOINT", True, "외부 VIP 미지정: Kubespray 내장 localhost LB 사용 (노드별 nginx)", "warning")

    # air-gap specifics
    if mode == "airgap":
        bh = (spec.get("bastion") or {}).get("host")
        r.add("BASTION_HOST", is_host(bh or ""), f"Bastion {bh} (이미지 레지스트리 :{REGISTRY_PORT}, 파일 저장소 :{FILES_PORT})"
              if is_host(bh or "") else "Air-gap 설치에는 Bastion IP/FQDN이 필요합니다 (노드가 레지스트리·파일 저장소로 접속)")
        arch = c.get("arch") or "amd64"
        if release_line and r.kubernetes_version:
            s, cands = assets.find("kubespray", tag, arch, r.kubernetes_version)
            r.asset_set, r.asset_candidates = s, cands
            if s is None:
                have = ", ".join(x.kubernetes_version for x in cands) or "없음"
                r.add("OFFLINE_ASSETS", False,
                      f"오프라인 자산 없음: kubespray {tag} / {arch} / K8s {r.kubernetes_version} (보유: {have}). "
                      f"인터넷 가능한 빌드 호스트에서 scripts/fetch-kubespray-assets.sh --release {tag} --arch {arch} "
                      f"--kube-version {r.kubernetes_version} 실행 후 자산 디렉터리로 복사하세요")
            else:
                r.add("OFFLINE_ASSETS", s.verified,
                      f"오프라인 자산 {len(s.files())}개 · SHA-256 검증 완료" if s.verified
                      else "오프라인 자산 검증 실패: " + "; ".join(s.problems))
        r.add("OS_PACKAGE_REPO", True, "노드 OS 패키지(conntrack·socat 등)는 고객 내부 OS 미러에서 설치됩니다 — 현장 Preflight에서 확인", "warning")
    else:
        r.add("ONLINE_ACCESS", True, "Online 모드: 설치 시 노드와 실행 호스트가 인터넷(이미지·바이너리)에 접속 가능해야 합니다", "warning")

    # things deliberately not in the bundle
    skipped = [a for a in (c.get("addons") or []) if a not in ("metrics-server",)]
    if skipped:
        r.add("ADDONS_DEFERRED", True, f"번들 미포함 애드온 (후속 단계): {', '.join(skipped)}", "warning")
    csi = (c.get("csi") or "unknown").lower()
    if csi not in ("local",):
        r.add("STORAGE_DEFERRED", True, f"스토리지 {csi}: CSI 설치는 번들에 포함되지 않음 (클러스터 설치 후 별도)", "warning")
    return r


# ----------------------------------------------------------------------------- rendering
def render_inventory(cluster_name: str, design: dict) -> str:
    inv = inventory_of(design)
    hosts, cp, node, labels = {}, [], [], {}
    for n in inv["nodes"]:
        nm, ip, roles = n["name"].strip(), n["ip"].strip(), n.get("roles") or []
        h = {"ansible_host": ip, "ip": ip, "access_ip": ip}
        extra = [r for r in roles if r in ("infra", "network")]
        if extra:
            h["node_labels"] = {f"node-role.kubernetes.io/{r}": "" for r in extra}
        hosts[nm] = h
        if "control-plane" in roles:
            cp.append(nm)
        if any(r in roles for r in ("worker", "infra", "network")):
            node.append(nm)
    if not node:  # single-node / converged: control planes schedule workloads
        node = list(cp)
    doc = {"all": {
        "vars": {"ansible_user": inv["ssh_user"], "ansible_become": True},
        "hosts": hosts,
        "children": {
            "kube_control_plane": {"hosts": {h: None for h in cp}},
            "etcd": {"hosts": {h: None for h in cp}},
            "kube_node": {"hosts": {h: None for h in node}},
            "k8s_cluster": {"children": {"kube_control_plane": None, "kube_node": None}},
            "calico_rr": {"hosts": {}},
        },
    }}
    return f"# Generated by SuperBuildTiger for cluster {cluster_name}. No credentials are stored here.\n" + to_yaml(doc)


def render_k8s_cluster(spec: dict, tag: str, kube_version: str | None, set_version: bool) -> str:
    c = spec["cluster"]
    out: dict = {}
    if set_version and kube_version:
        out["kube_version"] = kube_version_value(tag, kube_version)
    out["kube_network_plugin"] = CNI_MAP[(c.get("cni") or "").lower()]
    for key, var in _CIDR_KEYS:
        if c.get(key):
            out[var] = c[key]
    out["kubeconfig_localhost"] = True
    out["kubectl_localhost"] = False
    api_host, _ = split_endpoint(c.get("api_endpoint"))
    if api_host:
        out["supplementary_addresses_in_ssl_keys"] = [api_host]
    return "# Generated by SuperBuildTiger (Playce Kube). Values come from the confirmed design revision.\n" + to_yaml(out)


def render_addons(spec: dict) -> str:
    c = spec["cluster"]
    out = {"metrics_server_enabled": "metrics-server" in (c.get("addons") or []),
           "local_path_provisioner_enabled": (c.get("csi") or "").lower() == "local",
           "helm_enabled": False}
    return "# Generated by SuperBuildTiger. Add-ons not listed here are installed in a later stage.\n" + to_yaml(out)


def render_all(spec: dict) -> str:
    c = spec["cluster"]
    out: dict = {}
    api_host, api_port = split_endpoint(c.get("api_endpoint"))
    if api_host:
        out["loadbalancer_apiserver"] = {"address": api_host, "port": api_port} if is_ip(api_host) \
            else {"port": api_port}
        if not is_ip(api_host):
            out["apiserver_loadbalancer_domain_name"] = api_host
        out["loadbalancer_apiserver_localhost"] = False
    return "# Generated by SuperBuildTiger.\n" + (to_yaml(out) if out else "{}\n")


def render_offline(bastion_host: str, sample_text: str | None) -> str:
    """Enable every commented override in the release's own offline.yml sample that points at
    files_repo/registry_host, so URL layouts always match the pinned Kubespray release."""
    reg = f"{bastion_host}:{REGISTRY_PORT}"
    files = f"http://{bastion_host}:{FILES_PORT}"
    head = {
        "registry_host": reg,
        "files_repo": files,
        "containerd_registries_mirrors": [{
            "prefix": reg,
            "mirrors": [{"host": f"http://{reg}", "capabilities": ["pull", "resolve"], "skip_verify": True}],
        }],
    }
    lines = ["# Generated by SuperBuildTiger: air-gap overrides served from the Bastion (install.sh repo).",
             to_yaml(head).rstrip("\n"), "", "# Overrides enabled from this release's inventory/sample/group_vars/all/offline.yml"]
    enabled = 0
    for raw in (sample_text or "").splitlines():
        m = re.match(r"^#\s?([a-z0-9_]+):\s+(.*)$", raw)
        if m and m.group(1) not in ("registry_host", "files_repo") and \
                ("files_repo" in m.group(2) or "registry_host" in m.group(2)):
            lines.append(f"{m.group(1)}: {m.group(2)}")
            enabled += 1
    if not enabled:
        raise ValueError("release offline.yml sample not found or has no files_repo/registry_host overrides")
    return "\n".join(lines) + "\n"


def offline_sample_from_tar(path: Path) -> str | None:
    with tarfile.open(path, "r:*") as tf:
        for m in tf:
            if m.isfile() and m.name.endswith("inventory/sample/group_vars/all/offline.yml"):
                f = tf.extractfile(m)
                return f.read().decode("utf-8") if f else None
    return None


def _env_file(values: dict) -> str:
    return "# Generated by SuperBuildTiger — sourced by install.sh. No credentials.\n" + \
        "".join(f"{k}={shlex.quote(str(v))}\n" for k, v in values.items())


# ----------------------------------------------------------------------------- build
@dataclass
class BuiltBundle:
    path: Path
    sha256: str
    size: int
    filename: str
    manifest: dict


class _HashWriter(io.RawIOBase):
    def __init__(self, f):
        self.f, self.h, self.n = f, hashlib.sha256(), 0

    def writable(self):
        return True

    def write(self, b):
        self.f.write(b)
        self.h.update(b)
        self.n += len(b)
        return len(b)


def build_bundle(*, bundle_id: str, spec: dict, design: dict, revision: int, readiness: Readiness,
                 release_line: dict, out_dir: Path, created_by: str, accept_unverified_release: bool) -> BuiltBundle:
    if not readiness.ready:
        raise ValueError("readiness checks failed; refusing to build")
    c = spec["cluster"]
    mode, tag = readiness.mode, release_line["tag"]
    name = safe_name(c.get("name") or c["id"])
    top = f"playce-kube-{name}-{tag}"
    files: dict[str, bytes] = {}
    asset_entries: list[tuple[str, Path, dict]] = []
    kube_version = readiness.kubernetes_version
    aset = readiness.asset_set

    inv_dir = f"inventory/{name}"
    files[f"{inv_dir}/hosts.yaml"] = render_inventory(name, design).encode()
    files[f"{inv_dir}/group_vars/all/all.yml"] = render_all(spec).encode()
    files[f"{inv_dir}/group_vars/k8s_cluster/k8s-cluster.yml"] = render_k8s_cluster(
        spec, tag, kube_version, set_version=(mode == "airgap") or bool(c.get("kubernetes_version"))).encode()
    files[f"{inv_dir}/group_vars/k8s_cluster/addons.yml"] = render_addons(spec).encode()
    inv = inventory_of(design)
    files["nodes.list"] = "".join(f"{n['name'].strip()} {n['ip'].strip()} {','.join(n.get('roles') or [])}\n"
                                  for n in inv["nodes"]).encode()
    env = {
        "BUNDLE_ID": bundle_id, "CLUSTER_NAME": name, "CLUSTER_ID": c["id"], "MODE": mode,
        "KUBESPRAY_TAG": tag, "KUBESPRAY_COMMIT": release_line["commit"], "RUNNER_IMAGE": RUNNER_IMAGE.format(tag=tag),
        "KUBE_VERSION": kube_version or "", "ARCH": c.get("arch") or "amd64", "SSH_USER": inv["ssh_user"],
        "BASTION_HOST": (spec.get("bastion") or {}).get("host") or "", "REGISTRY_PORT": REGISTRY_PORT, "FILES_PORT": FILES_PORT,
        "INFRA_REGISTRY_IMAGE": "", "INFRA_NGINX_IMAGE": "",
    }
    if mode == "airgap":
        assert aset is not None
        files[f"{inv_dir}/group_vars/all/offline.yml"] = render_offline(
            env["BASTION_HOST"], offline_sample_from_tar(aset.path_of("engine-source"))).encode()
        infra = aset.manifest.get("infra_images") or {}
        env["INFRA_REGISTRY_IMAGE"] = infra.get("registry", "docker.io/library/registry:2")
        env["INFRA_NGINX_IMAGE"] = infra.get("nginx", "docker.io/library/nginx:alpine")
        env["RUNNER_IMAGE"] = aset.manifest.get("runner_image") or env["RUNNER_IMAGE"]
        files["images.list"] = ("\n".join(aset.manifest.get("images") or []) + "\n").encode()
        for f in aset.files():
            asset_entries.append((f"assets/{f['path']}", aset.root / f["path"], f))
    files["bundle.env"] = _env_file(env).encode()
    files["install.sh"] = (TEMPLATES / "install.sh").read_bytes()

    checks = readiness.as_dict()
    manifest = {
        "schema": BUNDLE_SCHEMA, "bundle_id": bundle_id, "installable": True, "mode": mode,
        "created_at": datetime.now(timezone.utc).isoformat(timespec="seconds"), "created_by": created_by,
        "generator": "superbuildtiger", "customer_id": spec["customer"]["id"], "project_id": spec["project"]["id"],
        "site_id": spec["site"]["id"], "service_id": spec["service"]["id"], "cluster_id": c["id"],
        "cluster_name": name, "spec_revision": revision,
        "engine": {"name": "kubespray", "tag": tag, "commit": release_line["commit"], "runner_image": env["RUNNER_IMAGE"],
                   "playce_verified": False, "unverified_release_accepted": bool(accept_unverified_release)},
        "kubernetes_version": kube_version, "arch": env["ARCH"],
        "nodes": [{"name": n["name"], "ip": n["ip"], "roles": n.get("roles")} for n in inv["nodes"]],
        "assets": [{"path": p, "kind": f.get("kind"), "size": f.get("size"), "sha256": f["sha256"]} for p, _, f in asset_entries],
        "warnings": [x for x in checks["checks"] if x["severity"] == "warning"],
        "security": "No SSH keys, passwords, kubeconfigs or tokens are included. Supply SSH_KEY at the site.",
    }
    files["bundle-manifest.json"] = (json.dumps(manifest, ensure_ascii=False, indent=2) + "\n").encode()
    files["approved-design.json"] = (json.dumps({"spec": spec, "design": design}, ensure_ascii=False, indent=2,
                                                sort_keys=True) + "\n").encode()
    files["README.md"] = render_readme(manifest, readiness, env).encode()

    sums = [f"{hashlib.sha256(b).hexdigest()}  {p}" for p, b in sorted(files.items())]
    sums += [f"{f['sha256']}  {p}" for p, _, f in asset_entries]
    files["SHA256SUMS"] = ("\n".join(sums) + "\n").encode()

    out_dir.mkdir(parents=True, exist_ok=True)
    ext = "tar" if mode == "airgap" else "tar.gz"
    filename = f"{top}-{bundle_id}.{ext}"
    final = out_dir / filename
    tmp = out_dir / (filename + ".part")
    now = int(time.time())
    with open(tmp, "wb") as raw:
        hw = _HashWriter(raw)
        with tarfile.open(fileobj=hw, mode="w|" if mode == "airgap" else "w|gz", format=tarfile.PAX_FORMAT) as tf:
            def add_dir(d):
                ti = tarfile.TarInfo(f"{top}/{d}")
                ti.type, ti.mode, ti.mtime = tarfile.DIRTYPE, 0o755, now
                tf.addfile(ti)
            add_dir("")
            for p, b in sorted(files.items()):
                ti = tarfile.TarInfo(f"{top}/{p}")
                ti.size, ti.mtime = len(b), now
                ti.mode = 0o755 if p == "install.sh" else 0o644
                tf.addfile(ti, io.BytesIO(b))
            for p, src, _ in asset_entries:
                ti = tarfile.TarInfo(f"{top}/{p}")
                ti.size, ti.mtime, ti.mode = src.stat().st_size, now, 0o644
                with open(src, "rb") as fh:
                    tf.addfile(ti, fh)
    os.replace(tmp, final)
    sha = hw.h.hexdigest()
    (out_dir / (filename + ".sha256")).write_text(f"{sha}  {filename}\n", encoding="utf-8")
    return BuiltBundle(final, sha, final.stat().st_size, filename, manifest)


def render_readme(manifest: dict, readiness: Readiness, env: dict) -> str:
    from string import Template
    nodes = "\n".join(f"| {n['name']} | {n['ip']} | {', '.join(n['roles'] or [])} |" for n in manifest["nodes"])
    warns = "\n".join(f"- {w['message']}" for w in manifest["warnings"]) or "- 없음"
    airgap = manifest["mode"] == "airgap"
    tpl = Template((TEMPLATES / "README.md.tmpl").read_text(encoding="utf-8"))
    return tpl.safe_substitute(
        cluster=manifest["cluster_name"], bundle_id=manifest["bundle_id"], mode=manifest["mode"],
        mode_label="Air-gap (오프라인 자산 포함)" if airgap else "Online (설치 시 인터넷 사용)",
        tag=manifest["engine"]["tag"], commit=manifest["engine"]["commit"], kube=manifest["kubernetes_version"] or "릴리스 기본값",
        arch=manifest["arch"], ssh_user=env["SSH_USER"], bastion=env["BASTION_HOST"] or "-",
        registry=f"{env['BASTION_HOST']}:{REGISTRY_PORT}" if airgap else "-",
        files_repo=f"http://{env['BASTION_HOST']}:{FILES_PORT}" if airgap else "-",
        nodes=nodes, warnings=warns, revision=manifest["spec_revision"], created=manifest["created_at"],
        verified_note=("> ⚠ 이 Kubespray 릴리스는 upstream 릴리스이며 **Playce 검증 전**입니다. 생성자가 사용을 승인했습니다."
                       if manifest["engine"]["unverified_release_accepted"] else ""),
        airgap_ports=(f"- 모든 노드 → Bastion `{env['BASTION_HOST']}` TCP {REGISTRY_PORT}(레지스트리), {FILES_PORT}(파일) 허용"
                      if airgap else "- 노드와 실행 호스트의 인터넷(HTTPS) 접속"),
        step_repo=("./install.sh repo        # Bastion에 레지스트리·파일 저장소 기동, 이미지 등록" if airgap
                   else "# (Online 모드는 repo 단계 없음)"),
    )
