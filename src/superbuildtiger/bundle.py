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
from typing import Callable

from .assets import AssetSet, AssetStore, norm_kube
from .builder import OS_TARGETS, PLAYCE_PACKAGES, os_key_for

# Deploy Node (Bastion) runtime packages that nodes do not need from the Playce list (Kubespray brings containerd).
BASTION_ONLY_PACKAGES = {"podman", "aardvark-dns", "netavark", "crun", "conmon", "uidmap"}

BUNDLE_SCHEMA = "playce.superbuildtiger.installer-bundle/v1"
CHART_DIR = "/opt/playce/charts"   # on control-plane nodes (prepare.yml)
_NODIGEST = {"useDigest": False}
CILIUM_AIRGAP_VALUES = {
    "image": dict(_NODIGEST),
    # the chart builds <repo>-generic; Kubespray collects cilium/operator (all-cloud build) → pin the exact image
    "operator": {"image": {"useDigest": False, "override": "{{ cilium_operator_image_repo }}:{{ cilium_operator_image_tag }}"}},
    "envoy": {"image": dict(_NODIGEST)},
    "preflight": {"image": dict(_NODIGEST)},
    "certgen": {"image": dict(_NODIGEST)},
    "clustermesh": {"apiserver": {"image": dict(_NODIGEST)}},
    "hubble": {"relay": {"image": dict(_NODIGEST)},
               "ui": {"backend": {"image": dict(_NODIGEST)}, "frontend": {"image": dict(_NODIGEST)}}},
}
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
# Deploy-node base directory (Playce standard layout, see README / ADR 0008).
BASE_DIR = "/playcecloud"
# Group-vars placeholders: the registry / file repository endpoints are decided on site (this Deploy Node,
# or an existing registry/repository), so install.sh substitutes them when it renders the inventory.
TOKENS = {
    "registry": "PLAYCE_REGISTRY",                    # registry_host: host:port[/project]
    "registry_hostport": "PLAYCE_REGISTRY_HOSTPORT",  # containerd mirror prefix: host:port
    "registry_url": "PLAYCE_REGISTRY_URL",            # containerd mirror endpoint: http(s)://host:port
    "files_url": "PLAYCE_FILES_URL",                  # files_repo: <repository>/kubernetes
}
_KUBE = re.compile(r"^v?\d+\.\d+\.\d+$")
_CIDR_KEYS = (("pod_cidr", "kube_pods_subnet"), ("service_cidr", "kube_service_addresses"))


ENGINES = {"kubespray": "엔진 Kubespray",
           "kubeadm": "엔진 kubeadm (바이너리·이미지는 같은 Kubespray 오프라인 자산 사용)"}


def kubeadm_block(manifest: dict, kube: str, arch: str) -> tuple[dict, list[str]]:
    """What the kubeadm playbook needs, taken from a Kubespray asset set (offline files + images)."""
    files = manifest.get("offline_files") or []
    images = manifest.get("images") or []

    def f(rx):
        u = next((x for x in files if re.search(rx, x)), None)
        return {"path": re.sub(r"^https?://", "", u), "url": u} if u else None

    def img(rx):
        return next((x for x in images if re.search(rx, x)), None)
    kv = norm_kube(kube)
    bins = {"kubeadm": f(rf"/v{re.escape(kv)}/bin/linux/{arch}/kubeadm$"), "kubelet": f(rf"/v{re.escape(kv)}/bin/linux/{arch}/kubelet$"),
            "kubectl": f(rf"/v{re.escape(kv)}/bin/linux/{arch}/kubectl$"),
            "containerd": f(rf"/containerd-[0-9.]+-linux-{arch}\.tar\.gz$"), "runc": f(rf"/runc\.{arch}$"),
            "cni": f(rf"cni-plugins-linux-{arch}-v[0-9.]+\.tgz$"), "crictl": f(rf"crictl-v[0-9.]+-linux-{arch}\.tar\.gz$"),
            "helm": f(rf"helm-v[0-9.]+-linux-{arch}\.tar\.gz$")}
    pause, coredns, etcd = img(r"/pause:"), img(r"/coredns:"), img(r"/etcd:")
    cil, op, envoy = img(r"/cilium/cilium:"), img(r"/cilium/operator(-generic)?:"), img(r"/cilium/cilium-envoy:")
    chart = next((ch for ch in manifest.get("charts") or [] if ch["name"] == "cilium"), None)
    miss = [k for k, v in bins.items() if not v] + [n for n, v in (("pause", pause), ("coredns", coredns), ("etcd", etcd),
                                                                ("cilium", cil), ("cilium-operator", op), ("cilium chart", chart)) if not v]
    cmaj = re.search(r"containerd-(\d+)\.", (bins["containerd"] or {}).get("path", ""))
    block = {
        "binaries": {k: v for k, v in bins.items() if v}, "containerd_major": int(cmaj.group(1)) if cmaj else 2,
        "images": {"pause": pause, "coredns_repo": coredns.rsplit("/", 1)[0] if coredns else None,
                   "coredns_tag": coredns.rsplit(":", 1)[1] if coredns else None,
                   "etcd_repo": etcd.rsplit("/", 1)[0] if etcd else None, "etcd_tag": etcd.rsplit(":", 1)[1] if etcd else None},
        "cilium": {"chart_dir": f"{CHART_DIR}/cilium-{chart['version']}/cilium", "image_repo": cil.rsplit(":", 1)[0],
                   "image_tag": cil.rsplit(":", 1)[1], "operator_image": op, "envoy_image": envoy} if chart and cil and op else {},
        "mirrors": ["docker.io", "registry.k8s.io", "quay.io", "ghcr.io"],
    }
    return block, miss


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
    os_key: str | None = None
    os_repo: AssetSet | None = None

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
            "os_key": self.os_key,
            "asset_candidates": [{"kubernetes_version": s.kubernetes_version, "verified": s.verified}
                                 for s in self.asset_candidates],
        }


def inventory_of(design: dict) -> dict:
    inv = design.get("inventory") or {}
    return {"ssh_user": (inv.get("ssh_user") or "").strip(),
            "nodes": [n for n in inv.get("nodes") or [] if isinstance(n, dict)]}


def site_inputs(spec: dict, design: dict, mode: str) -> list[str]:
    """Values left blank in the design that install.sh will ask for on site."""
    inv = inventory_of(design)
    out = []
    for i, n in enumerate(inv["nodes"], 1):
        role = ",".join(n.get("roles") or []) or "?"
        miss = [k for k, lab in (("name", "이름"), ("ip", "IP")) if not str(n.get(k) or "").strip()]
        if miss:
            out.append(f"{i}번 노드({role}) " + "·".join("이름" if m == "name" else "IP" for m in miss))
    if not inv["ssh_user"]:
        out.append("SSH 사용자")
    if mode == "airgap" and not ((spec.get("bastion") or {}).get("host") or "").strip():
        out.append("Bastion 주소")
    return out


def check_readiness(spec: dict, design: dict, *, confirmed: bool, release_line: dict | None,
                    release_error: str | None, playce_verified: bool, assets: AssetStore,
                    mode: str | None = None, accept_unverified_release: bool = False) -> Readiness:
    c = spec["cluster"]
    mode = mode or c.get("mode") or "airgap"
    r = Readiness(mode=mode)
    r.add("MODE", mode in ("airgap", "online"), f"설치 방식: {mode}" if mode in ("airgap", "online") else f"알 수 없는 설치 방식 {mode!r}")
    r.add("STEP12_CONFIRMED", confirmed, "12단계 설계 확정" if confirmed else "12단계 설계를 먼저 확정하세요")
    engine = c.get("engine") or "kubespray"
    r.add("ENGINE_SUPPORTED", engine in ENGINES,
          ENGINES.get(engine) or f"{engine}: 설치 번들은 Kubespray·kubeadm 지원 (Cluster API는 후속)")
    if engine == "kubeadm":
        r.add("KUBEADM_MODE", mode == "airgap", "kubeadm: Air-gap 번들 (Deploy Node 저장소·레지스트리 사용)" if mode == "airgap"
              else "kubeadm 번들은 현재 Air-gap 방식만 지원합니다 (설치 방식을 Air-gap으로 선택)")
        r.add("KUBEADM_CNI", (c.get("cni") or "").lower() == "cilium", "kubeadm CNI: Cilium (번들 Helm 차트)"
              if (c.get("cni") or "").lower() == "cilium" else "kubeadm 번들의 CNI는 Cilium만 지원합니다")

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
        if nm and not _HOSTNAME.match(nm):
            errs.append(f"{i + 1}번 노드 이름 {nm!r}: 소문자·숫자·하이픈(RFC1123)")
        if ip and not is_ip(ip):
            errs.append(f"{nm or i + 1}: IP {ip!r} 형식 오류")
        if not roles or any(x not in NODE_ROLES for x in roles):
            errs.append(f"{nm or i + 1}: 역할 {roles} (허용 {', '.join(NODE_ROLES)})")
        if nm and nm in names:
            errs.append(f"노드 이름 중복 {nm}")
        if ip and ip in ips:
            errs.append(f"IP 중복 {ip}")
        if nm:
            names.add(nm)
        if ip:
            ips.add(ip)
    cps = [n for n in nodes if "control-plane" in (n.get("roles") or [])]
    if not nodes:
        errs.append("설치 대상 노드 구성(역할별 대수)이 없습니다 — 이름·IP는 비워 두면 현장에서 입력합니다")
    elif not cps:
        errs.append("control-plane 노드가 최소 1대 필요합니다")
    total_want = sum(int(want.get(k) or 0) for k in ("control_plane", "workers", "network", "infra"))
    r.add("INVENTORY", not errs, "; ".join(errs) if errs else f"노드 {len(nodes)}대 (control-plane {len(cps)})")
    # node counts may differ from the design (site changes) — warn, the installer lets the site adjust them again
    diffs = []
    if nodes and cp_n and len(cps) != cp_n:
        diffs.append(f"Control Plane 설계 {cp_n}대 → 입력 {len(cps)}대")
    if nodes and total_want and len(nodes) != total_want:
        diffs.append(f"전체 노드 설계 {total_want}대 → 입력 {len(nodes)}대")
    if diffs:
        r.add("NODE_COUNT", True, "설계와 노드 수가 다릅니다 (진행 가능 · 현장 인스톨러에서 다시 조정 가능): " + ", ".join(diffs), "warning")
    if len(cps) > 1 and len(cps) % 2 == 0:
        r.add("ETCD_ODD", True, f"control-plane(etcd) {len(cps)}대: 홀수(1·3·5) 권장 — 짝수는 장애 허용 수가 늘지 않습니다", "warning")
    su = inv["ssh_user"]
    if su:
        r.add("SSH_USER", bool(_USER.match(su)), f"SSH 사용자 {su}" if _USER.match(su) else f"SSH 사용자 {su!r} 형식 오류")
    missing = site_inputs(spec, design, mode)
    if missing:
        r.add("SITE_INPUT", True, "현장 입력 (install.sh 실행 중 질문): " + ", ".join(missing), "warning")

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
    elif len(cps) > 1 and engine == "kubeadm":
        r.add("API_ENDPOINT", True, "외부 VIP/LB 미지정: kubeadm은 첫 Control Plane 주소를 API 주소로 사용합니다 (그 노드 장애 시 API 접근 불가 · HA는 VIP/LB 지정 권장)", "warning")
    elif len(cps) > 1:
        r.add("API_ENDPOINT", True, "외부 VIP 미지정: Kubespray 내장 localhost LB 사용 (노드별 nginx)", "warning")

    # air-gap specifics
    if mode == "airgap":
        bh = ((spec.get("bastion") or {}).get("host") or "").strip()
        if bh:
            r.add("BASTION_HOST", is_host(bh), f"Bastion {bh} (이미지 레지스트리 :{REGISTRY_PORT}, 파일 저장소 :{FILES_PORT})"
                  if is_host(bh) else f"Bastion 주소 {bh!r} 형식 오류 (IP 또는 FQDN)")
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
                if engine == "kubeadm":
                    kb, miss = kubeadm_block(s.manifest, r.kubernetes_version, arch)
                    r.add("KUBEADM_ASSETS", not miss, "kubeadm 바이너리·이미지: 오프라인 자산에 모두 있음" if not miss
                          else "kubeadm에 필요한 항목이 오프라인 자산에 없습니다: " + ", ".join(miss))
        okey = os_key_for(c.get("os"), c.get("os_release"))
        r.os_key = okey
        if not okey:
            r.add("OS_REPO", False, f"OS {c.get('os') or '미정'} {c.get('os_release') or ''}: 오프라인 OS 저장소 지원 대상이 아닙니다 "
                                    f"(지원: {', '.join(OS_TARGETS)})")
        else:
            repo = assets.find_os_repo(okey, arch)
            r.os_repo = repo
            if repo is None:
                r.add("OS_REPO", False, f"오프라인 OS 패키지 저장소 없음: {okey}/{arch}. 인터넷 빌드 환경에서 "
                                        f"`superbuildtiger builder os --os {okey} --arch {arch}` 실행 (또는 화면의 빌드 실행)")
            else:
                r.add("OS_REPO", repo.verified, f"OS 패키지 저장소 {okey}: 패키지 파일 {repo.manifest.get('package_files')}개 · SHA-256 검증 완료"
                      if repo.verified else "OS 저장소 검증 실패: " + "; ".join(repo.problems))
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
    for i, n in enumerate(inv["nodes"], 1):
        nm, ip, roles = str(n.get("name") or "").strip(), str(n.get("ip") or "").strip(), n.get("roles") or []
        nm = nm or f"site-input-{i}"
        ip = ip or None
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
        "vars": {"ansible_user": inv["ssh_user"] or None, "ansible_become": True},
        "hosts": hosts,
        "children": {
            "kube_control_plane": {"hosts": {h: None for h in cp}},
            "etcd": {"hosts": {h: None for h in cp}},
            "kube_node": {"hosts": {h: None for h in node}},
            "k8s_cluster": {"children": {"kube_control_plane": None, "kube_node": None}},
            "calico_rr": {"hosts": {}},
        },
    }}
    return (f"# Generated by SuperBuildTiger for cluster {cluster_name}. No credentials are stored here.\n"
            "# Reference only: install.sh re-renders this file on the Bastion with the values confirmed/entered on site.\n"
            + to_yaml(doc))


def render_k8s_cluster(spec: dict, tag: str, kube_version: str | None, set_version: bool) -> str:
    c = spec["cluster"]
    out: dict = {}
    if set_version and kube_version:
        out["kube_version"] = kube_version_value(tag, kube_version)
    out["kube_network_plugin"] = CNI_MAP[(c.get("cni") or "").lower()]
    if out["kube_network_plugin"] == "cilium":
        # Cilium agent writes CNI config/binaries as root; Kubespray's default kube_owner=kube breaks /opt/cni/bin ownership
        out["kube_owner"] = "root"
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


def render_offline(sample_text: str | None) -> str:
    """Enable every commented override in the release's own offline.yml sample that points at
    files_repo/registry_host, so URL layouts always match the pinned Kubespray release.
    Endpoints are placeholders (TOKENS) substituted on site by install.sh."""
    head = {
        "registry_host": TOKENS["registry"],
        "files_repo": TOKENS["files_url"],
        "containerd_registries_mirrors": [{
            "prefix": TOKENS["registry_hostport"],
            "mirrors": [{"host": TOKENS["registry_url"], "capabilities": ["pull", "resolve"], "skip_verify": True}],
        }],
    }
    lines = ["# Generated by SuperBuildTiger: air-gap overrides. Endpoint placeholders are filled in by install.sh",
             "# (Deploy Node registry/repository under /playcecloud, or an existing registry/repository chosen on site).",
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




# ----------------------------------------------------------------------------- multi-cluster bundle
@dataclass
class ClusterInput:
    spec: dict
    design: dict
    revision: int
    readiness: Readiness
    release_line: dict


@dataclass
class BuiltBundle:
    path: Path
    sha256: str
    size: int
    filename: str
    manifest: dict


class _ProgressReader:
    """File wrapper for tarfile.addfile that reports bytes read."""

    def __init__(self, fh, cb):
        self.fh, self.cb = fh, cb

    def read(self, n=-1):
        b = self.fh.read(n)
        if b:
            self.cb(len(b))
        return b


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


def check_bundle(items: list[ClusterInput], mode: str, bastion_os: str | None, assets: AssetStore) -> list[Check]:
    """Bundle-level checks across clusters (same site/Bastion, unique names, Bastion bootstrap repo)."""
    out: list[Check] = []
    names = [safe_name(i.spec["cluster"].get("name") or i.spec["cluster"]["id"]) for i in items]
    out.append(Check("CLUSTER_NAMES_UNIQUE", len(set(names)) == len(names),
                     "클러스터 이름(=kubectl context) 고유" if len(set(names)) == len(names) else f"클러스터 이름 중복: {names}"))
    sites = {i.spec["site"]["id"] for i in items}
    out.append(Check("SAME_SITE", len(sites) == 1, "같은 현장(Site)" if len(sites) == 1 else "한 번들의 클러스터는 같은 현장이어야 합니다"))
    hosts = {((i.spec.get("bastion") or {}).get("host") or "").strip() for i in items} - {""}
    out.append(Check("SAME_BASTION", len(hosts) <= 1, ("공용 Bastion 동일" if hosts else "Bastion 주소는 현장에서 입력")
                     if len(hosts) <= 1 else f"Bastion이 서로 다릅니다: {sorted(hosts)}"))
    ips = [str(n.get("ip") or "").strip() for i in items for n in inventory_of(i.design)["nodes"]]
    ips = [x for x in ips if x]
    dup = sorted({x for x in ips if ips.count(x) > 1})
    out.append(Check("NODE_IPS_DISJOINT", not dup, "클러스터 간 노드 IP 중복 없음" if not dup else f"여러 클러스터에 같은 IP: {', '.join(dup)}"))
    if mode == "airgap":
        arch = items[0].spec["cluster"].get("arch") or "amd64"
        if bastion_os:
            repo = assets.find_os_repo(bastion_os, arch)
            out.append(Check("BASTION_OS_REPO", bool(repo and repo.verified),
                             f"Bastion({bastion_os}) podman 오프라인 설치용 저장소 포함" if repo and repo.verified
                             else f"Bastion OS {bastion_os} 저장소 없음 — Bastion에 podman/docker가 이미 있어야 합니다", "warning"))
    return out


def render_readme(manifest: dict) -> str:
    from string import Template
    clusters = "\n".join(
        f"| {c['name']} | {'kubeadm (자산 Kubespray ' + c['engine_release'] + ')' if c.get('engine') == 'kubeadm' else 'Kubespray ' + c['engine_release']} | K8s {c.get('kube_version') or '기본'} | {c.get('os_key') or '-'} | "
        f"{len(c['nodes'])} ({', '.join((n['name'] or '현장입력') + ' ' + (n['ip'] or '현장입력') for n in c['nodes'])}) |"
        for c in manifest["clusters"])
    warns = "\n".join(f"- [{w['cluster']}] {w['message']}" for w in manifest["warnings"]) or "- 없음"
    tpl = Template((TEMPLATES / "README.md.tmpl").read_text(encoding="utf-8"))
    airgap = manifest["mode"] == "airgap"
    bh = manifest["bastion"]["host"] or "<현장 입력>"
    site_note = "\n".join(f"- [{c['name']}] {x}" for c in manifest["clusters"] for x in c.get("site_inputs") or []) \
        or "- 없음 (모든 값이 번들에 포함됨 — 설치 중 확인·수정 가능)"
    return tpl.safe_substitute(site_inputs=site_note,
        bundle_id=manifest["bundle_id"], created=manifest["created_at"], mode=manifest["mode"],
        mode_label="Air-gap (저장소·이미지·OS 패키지 포함)" if airgap else "Online (설치 시 인터넷 사용)",
        bastion=bh if airgap else (manifest["bastion"]["host"] or "-"), bastion_os=manifest["bastion"].get("os_key") or "-",
        registry=f"{bh}:{REGISTRY_PORT}" if airgap else "-",
        files_repo=f"http://{bh}:{FILES_PORT}/" if airgap else "-",
        clusters=clusters, warnings=warns, first=manifest["clusters"][0]["name"],
        verified_note=("> ⚠ 포함된 Kubespray 릴리스는 upstream 릴리스이며 **Playce 검증 전**입니다. 생성자가 사용을 승인했습니다."
                       if manifest["unverified_release_accepted"] else ""),
    )


def readme_name(filename: str) -> str:
    return re.sub(r"\.tar(\.gz)?$", "", filename) + ".README.md"


def build_bundle(*, bundle_id: str, items: list[ClusterInput], mode: str, bastion_os: str | None, out_dir: Path,
                 created_by: str, accept_unverified_release: bool, label: str | None = None,
                 bastion_repo: AssetSet | None = None,
                 progress: Callable[[int, str], None] | None = None) -> BuiltBundle:
    """progress(percent 0-100, stage) is called while building (bundle size dominated by the asset copy)."""
    progress = progress or (lambda pct, stage: None)
    progress(1, "설계·인벤토리 렌더링")
    if not items or any(not i.readiness.ready for i in items):
        raise ValueError("readiness checks failed; refusing to build")
    first = items[0].spec
    bastion_host = ((first.get("bastion") or {}).get("host") or "").strip()
    if not bastion_host:
        bastion_host = next((((i.spec.get("bastion") or {}).get("host") or "").strip() for i in items
                             if ((i.spec.get("bastion") or {}).get("host") or "").strip()), "")
    label = safe_name(label or (items[0].spec["cluster"].get("name") if len(items) == 1 else first["site"]["name"]) or "site")
    top = f"playce-kube-{label}"
    files: dict[str, bytes] = {}
    assets: dict[str, tuple[Path, dict]] = {}   # bundle path -> (source, file entry)
    asset_sets: dict[str, dict] = {}
    os_repos: dict[str, dict] = {}
    clusters: list[dict] = []
    warnings: list[dict] = []

    def add_os_repo(repo: AssetSet):
        key, arch = repo.manifest["os_key"], repo.manifest["arch"]
        rel = f"assets/os/{key}/{arch}/repo.tar.gz"
        if rel not in assets:
            f = repo.file_of("os-repo")
            assets[rel] = (repo.root / f["path"], f)
            # Nodes get Playce's base packages only (tuning/storage clients). Kubespray installs its own
            # per-OS system packages; installing all of its candidates at once conflicts (chrony vs ntp/ntpsec).
            avail = set(repo.manifest.get("available_packages", []))
            pk = [p for p in PLAYCE_PACKAGES.get(repo.manifest["format"], []) if p in avail and p not in BASTION_ONLY_PACKAGES]
            os_repos[key] = {"key": key, "arch": arch, "format": repo.manifest["format"], "family": repo.manifest.get("family"),
                             "path": rel, "packages": pk, "available": sorted(repo.manifest.get("available_packages", []))}

    for it in items:
        c, rd, line = it.spec["cluster"], it.readiness, it.release_line
        name = safe_name(c.get("name") or c["id"])
        tag = line["tag"]
        kube = rd.kubernetes_version
        inv_dir = f"clusters/{name}/inventory"
        files[f"{inv_dir}/hosts.yaml"] = render_inventory(name, it.design).encode()
        files[f"{inv_dir}/group_vars/all/all.yml"] = render_all(it.spec).encode()
        files[f"{inv_dir}/group_vars/k8s_cluster/k8s-cluster.yml"] = render_k8s_cluster(
            it.spec, tag, kube, set_version=(mode == "airgap") or bool(c.get("kubernetes_version"))).encode()
        files[f"{inv_dir}/group_vars/k8s_cluster/addons.yml"] = render_addons(it.spec).encode()
        files[f"clusters/{name}/approved-design.json"] = (json.dumps({"spec": it.spec, "design": it.design, "revision": it.revision},
                                                                     ensure_ascii=False, indent=2, sort_keys=True) + "\n").encode()
        runner = RUNNER_IMAGE.format(tag=tag)
        set_dir = None
        if mode == "airgap":
            s = rd.asset_set
            set_dir = f"assets/kubespray/{s.release}/{s.arch}/k8s-{s.kubernetes_version}"
            files[f"{inv_dir}/group_vars/all/offline.yml"] = render_offline(
                offline_sample_from_tar(s.path_of("engine-source"))).encode()
            runner = s.manifest.get("runner_image") or runner
            chart = next((ch for ch in s.manifest.get("charts") or [] if ch["name"] == "cilium"), None)
            if CNI_MAP.get((c.get("cni") or "").lower()) == "cilium" and chart:
                # cilium-cli otherwise downloads the chart from helm.cilium.io; prepare.yml unpacks it on control planes
                files[f"{inv_dir}/group_vars/k8s_cluster/playce-airgap.yml"] = (
                    "# Generated by SuperBuildTiger: air-gap Cilium install from the bundled Helm chart.\n"
                    "# useDigest=false: the chart pins upstream index digests, which differ once images are re-pushed to the\n"
                    "# Deploy Node registry. operator override: Kubespray collects cilium/operator (not operator-generic).\n"
                    + to_yaml({
                        "cilium_install_extra_flags": f"--chart-directory {CHART_DIR}/{chart['name']}-{chart['version']}/{chart['name']}",
                        "cilium_extra_values": CILIUM_AIRGAP_VALUES,
                    })).encode()
            if set_dir not in asset_sets:
                fmap = {}
                for f in s.files():
                    rel = f"{set_dir}/{f['path']}"
                    assets[rel] = (s.root / f["path"], f)
                    fmap[f["kind"]] = rel
                infra = s.manifest.get("infra_images") or {}
                asset_sets[set_dir] = {"dir": set_dir, "release": s.release, "arch": s.arch, "kube_version": s.kubernetes_version,
                                       "runner_image": runner, "files": fmap, "images": s.manifest.get("images") or [],
                                       "charts": s.manifest.get("charts") or [],
                                       "infra_images": {"registry": infra.get("registry", "docker.io/library/registry:2"),
                                                        "nginx": infra.get("nginx", "docker.io/library/nginx:alpine")}}
            if rd.os_repo:
                add_os_repo(rd.os_repo)
        inv = inventory_of(it.design)
        engine = c.get("engine") or "kubespray"
        kubeadm = kubeadm_block(rd.asset_set.manifest, kube, c.get("arch") or "amd64")[0] \
            if engine == "kubeadm" and rd.asset_set is not None else None
        clusters.append({
            "name": name, "cluster_id": c["id"], "spec_revision": it.revision, "engine": engine, "kubeadm": kubeadm,
            "engine_release": tag, "commit": line["commit"], "runner_image": runner, "kube_version": kube,
            "arch": c.get("arch") or "amd64", "os_key": rd.os_key or os_key_for(c.get("os"), c.get("os_release")),
            "cni": c.get("cni"), "api_endpoint": c.get("api_endpoint"), "ssh_user": inv["ssh_user"],
            "nodes": [{"name": str(n.get("name") or "").strip(), "ip": str(n.get("ip") or "").strip(),
                       "roles": n.get("roles") or []} for n in inv["nodes"]],
            "design_node_counts": {k: int((c.get("nodes") or {}).get(k) or 0) for k in ("control_plane", "workers", "network", "infra")},
            "site_inputs": site_inputs(it.spec, it.design, mode),
            "asset_set": set_dir,
        })
        warnings += [{"cluster": name, **x.as_dict()} for x in rd.checks if x.severity == "warning"]

    if mode == "airgap" and bastion_repo is not None and bastion_repo.verified:
        add_os_repo(bastion_repo)   # Bastion podman bootstrap when its OS differs from the nodes

    bundle_json = {
        "schema": "playce.superbuildtiger.installer/v2", "bundle_id": bundle_id, "mode": mode,
        "created_at": datetime.now(timezone.utc).isoformat(timespec="seconds"),
        "bastion": {"host": bastion_host, "os_key": bastion_os},
        "ports": {"registry": REGISTRY_PORT, "files": FILES_PORT}, "base_dir": BASE_DIR, "tokens": TOKENS,
        "asset_sets": list(asset_sets.values()), "os_repos": list(os_repos.values()), "clusters": clusters,
    }
    files["bundle.json"] = (json.dumps(bundle_json, ensure_ascii=False, indent=2) + "\n").encode()
    files["install.sh"] = (TEMPLATES / "install.sh").read_bytes()
    for t in sorted((TEMPLATES / "installer").rglob("*")):
        if t.is_file() and "__pycache__" not in t.parts:
            files["installer/" + t.relative_to(TEMPLATES / "installer").as_posix()] = t.read_bytes()

    manifest = {
        "schema": BUNDLE_SCHEMA, "bundle_id": bundle_id, "installable": True, "mode": mode,
        "created_at": bundle_json["created_at"], "created_by": created_by, "generator": "superbuildtiger",
        "customer_id": first["customer"]["id"], "site_id": first["site"]["id"],
        "bastion": bundle_json["bastion"], "unverified_release_accepted": bool(accept_unverified_release),
        "clusters": clusters,
        "assets": [{"path": p, "kind": f.get("kind"), "size": f.get("size"), "sha256": f["sha256"]} for p, (_, f) in sorted(assets.items())],
        "warnings": warnings,
        "security": "No SSH keys, passwords, kubeconfigs or tokens are included. SSH keys are chosen on the Bastion.",
    }
    files["bundle-manifest.json"] = (json.dumps(manifest, ensure_ascii=False, indent=2) + "\n").encode()
    files["README.md"] = render_readme(manifest).encode()
    sums = [f"{hashlib.sha256(b).hexdigest()}  {p}" for p, b in sorted(files.items())]
    sums += [f"{f['sha256']}  {p}" for p, (_, f) in sorted(assets.items())]
    files["SHA256SUMS"] = ("\n".join(sums) + "\n").encode()

    progress(5, "번들 파일 쓰기 준비")
    total = sum(len(b) for b in files.values()) + sum(src.stat().st_size for src, _ in assets.values()) or 1
    done = [0, -1]

    def advance(n, stage):
        done[0] += n
        pct = 5 + int(93 * done[0] / total)
        if pct != done[1]:
            done[1] = pct
            progress(min(pct, 98), stage)

    out_dir.mkdir(parents=True, exist_ok=True)
    filename = f"{top}-{bundle_id}.{'tar' if mode == 'airgap' else 'tar.gz'}"
    final, tmp = out_dir / filename, out_dir / (filename + ".part")
    now = int(time.time())
    with open(tmp, "wb") as raw:
        hw = _HashWriter(raw)
        with tarfile.open(fileobj=hw, mode="w|" if mode == "airgap" else "w|gz", format=tarfile.PAX_FORMAT) as tf:
            ti = tarfile.TarInfo(top)
            ti.type, ti.mode, ti.mtime = tarfile.DIRTYPE, 0o755, now
            tf.addfile(ti)
            for p, b in sorted(files.items()):
                ti = tarfile.TarInfo(f"{top}/{p}")
                ti.size, ti.mtime = len(b), now
                ti.mode = 0o755 if p in ("install.sh", "installer/playce_installer.py") else 0o644
                tf.addfile(ti, io.BytesIO(b))
                advance(len(b), "설치 프로그램·설정 파일")
            for p, (src, _) in sorted(assets.items()):
                ti = tarfile.TarInfo(f"{top}/{p}")
                ti.size, ti.mtime, ti.mode = src.stat().st_size, now, 0o644
                with open(src, "rb") as fh:
                    tf.addfile(ti, _ProgressReader(fh, lambda n, p=p: advance(n, "오프라인 자산 " + p.split("/")[-1])))
    progress(99, "체크섬·설명서 저장")
    os.replace(tmp, final)
    sha = hw.h.hexdigest()
    (out_dir / (filename + ".sha256")).write_text(f"{sha}  {filename}\n", encoding="utf-8")
    # The installer manual also stays on the build site (served by GET /v1/bundles/{id}/readme).
    (out_dir / readme_name(filename)).write_bytes(files["README.md"])
    return BuiltBundle(final, sha, final.stat().st_size, filename, manifest)
