#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""Playce Kube air-gap installer — runs on the Deploy Node (Bastion), as root.

Generated into every installer bundle by SuperBuildTiger. Python 3.6+ standard library only.

Standard Deploy Node layout (base /playcecloud, override with --base / PLAYCE_BASE):
  conf/registry  conf/repository                 registry / repository config files
  data/registry(/docker)                         container images (registry storage)
  data/repositories/{kubernetes,helm-chart,os,certs}   file repository web root (kubernetes = Kubespray files_repo)
  data/nfsshare                                  test NAS path
  playcekube/ (installer, playbooks, state, logs)  playcekube/script/install_playcekube
  srcdata/                                       extracted bundles (this bundle should live here)
  kubespray/ (inventory/<cluster>)  kubespray/venv(reserved)   last used Kubespray release

Flow (interactive wizard, `sudo ./install.sh`):
  1. 번들 검증            SHA256SUMS
  2. Deploy Node 환경 점검 OS, CPU, memory, disk, network/route, DNS, NTP, SELinux/firewall, ports, runtime
  3. Deploy Node 구성     local OS repository as default + pinned utilities, container runtime (existing Docker/Podman
                          or podman from the local repo), file repository (local nginx or existing), registry (local
                          registry:2 or existing), image push, Kubespray source, kubectl
  4. 클러스터별           settings (site inputs) → access tests → node preparation → Kubespray cluster.yml → kubeconfig

Every step can also be run alone:
  sudo ./install.sh <verify|env|repo|check|prepare|deploy|kubeconfig|status|contexts|reset> [cluster]
"""
from __future__ import print_function

import argparse
import datetime
import getpass
import hashlib
import ipaddress
import json
import os
import re
import shutil
import socket
import subprocess
import sys
import tarfile
import tempfile
import time
import unicodedata

HERE = os.environ.get("PLAYCE_BUNDLE_DIR") or os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
BUNDLE = json.load(open(os.path.join(HERE, "bundle.json")))
ASSUME_YES = False
NAME_RE = re.compile(r"^[a-z0-9]([a-z0-9-]{0,61}[a-z0-9])?$")
USER_RE = re.compile(r"^[a-z_][a-z0-9_-]{0,31}$")
ROLE_CHOICES = [["control-plane"], ["worker"], ["control-plane", "worker"], ["infra"], ["network"]]
TOK = BUNDLE.get("tokens") or {"registry": "PLAYCE_REGISTRY", "registry_hostport": "PLAYCE_REGISTRY_HOSTPORT",
                               "registry_url": "PLAYCE_REGISTRY_URL", "files_url": "PLAYCE_FILES_URL"}
DEFAULT_BASE = BUNDLE.get("base_dir") or "/playcecloud"
# Utilities installed on the Deploy Node from the LOCAL repository only (missing ones), then version-pinned.
DEPLOY_UTILS = {
    "deb": ["curl", "tar", "rsync", "jq", "openssh-client", "iputils-ping", "chrony", "unzip", "openssl",
            "ca-certificates", "bash-completion", "python3"],
    "rpm": ["python3-dnf-plugin-versionlock", "curl", "tar", "rsync", "jq", "openssh-clients", "iputils", "chrony",
            "unzip", "openssl", "ca-certificates", "bash-completion", "python3"],
}

B, R, G, Y, C, X = "\033[1m", "\033[31m", "\033[32m", "\033[33m", "\033[36m", "\033[0m"
if not sys.stdout.isatty():
    B = R = G = Y = C = X = ""


# --------------------------------------------------------------------------- console helpers
def title(t):
    print("\n" + B + C + "━━ " + t + " " + "━" * max(3, 60 - len(t)) + X)


def ok(t):
    print("  " + G + "✔" + X + " " + t)


def warn(t):
    print("  " + Y + "⚠" + X + " " + t)


def bad(t):
    print("  " + R + "✖" + X + " " + t)


class Abort(Exception):
    pass


def ask(prompt, default=None, validate=None):
    while True:
        if ASSUME_YES:
            if default is None:
                raise Abort("비대화형(--yes) 실행에서 입력이 필요한 값이 비어 있습니다: " + prompt)
            return default
        sfx = " [" + str(default) + "]" if default not in (None, "") else ""
        try:
            v = input("  ? " + prompt + sfx + ": ").strip()
        except EOFError:
            raise Abort("입력이 종료되었습니다")
        if not v and default is not None:
            v = str(default)
        if validate:
            err = validate(v)
            if err:
                bad(err)
                continue
        return v


def secret(prompt):
    """Read a password without echo. Kept in memory only — never written to state.json or logs."""
    if ASSUME_YES:
        raise Abort("비대화형(--yes) 실행에서는 비밀번호를 입력할 수 없습니다: " + prompt)
    try:
        return getpass.getpass("  ? " + prompt + ": ")
    except EOFError:
        raise Abort("입력이 종료되었습니다")


def yes(prompt, default=True):
    if ASSUME_YES:
        return default
    d = "Y/n" if default else "y/N"
    while True:
        try:
            v = input("  ? " + prompt + " (" + d + "): ").strip().lower()
        except EOFError:
            raise Abort("입력이 종료되었습니다")
        if not v:
            return default
        if v in ("y", "yes", "예", "ㅛ"):
            return True
        if v in ("n", "no", "아니오", "ㅜ"):
            return False


def confirm_word(word, message):
    print("\n  " + Y + message + X)
    if ASSUME_YES:
        return
    v = input("  계속하려면 '" + word + "' 를 입력하세요: ").strip()
    if v != word:
        raise Abort("취소되었습니다")


def dwidth(t):
    """Display width (Korean/CJK = 2 columns, ANSI colors = 0)."""
    t = re.sub(r"\033\[[0-9;]*m", "", str(t))
    return sum(2 if unicodedata.east_asian_width(ch) in ("W", "F") else 1 for ch in t)


def table(rows, header):
    w = [max(dwidth(r[i]) for r in [header] + rows) for i in range(len(header))]

    def fmt(r):
        return "  " + "  ".join(str(c) + " " * (w[i] - dwidth(c)) for i, c in enumerate(r)).rstrip()
    print(B + fmt(header) + X)
    for r in rows:
        print(fmt(r))


def valid_ip(v):
    try:
        ipaddress.ip_address(v)
        return None
    except ValueError:
        return "IP 주소 형식이 아닙니다: " + v


def valid_host(v):
    if not valid_ip(v):
        return None
    if re.match(r"^[A-Za-z0-9]([A-Za-z0-9.-]{0,251}[A-Za-z0-9])?$", v or ""):
        return None
    return "IP 또는 FQDN을 입력하세요"


# --------------------------------------------------------------------------- layout / state
class Paths(object):
    """Playce standard Deploy Node directory layout."""

    def __init__(self, base):
        j = os.path.join
        self.base = base
        self.conf_registry = j(base, "conf", "registry")
        self.conf_repo = j(base, "conf", "repository")
        self.data_registry = j(base, "data", "registry")
        self.data_registry_docker = j(base, "data", "registry", "docker")
        self.repos = j(base, "data", "repositories")
        self.repo_k8s = j(self.repos, "kubernetes")
        self.repo_helm = j(self.repos, "helm-chart")
        self.repo_os = j(self.repos, "os")
        self.repo_certs = j(self.repos, "certs")
        self.nfs = j(base, "data", "nfsshare")
        self.pk = j(base, "playcekube")
        self.script = j(self.pk, "script")
        self.state_dir = j(self.pk, "state")
        self.logs = j(self.pk, "logs")
        self.playbooks = j(self.pk, "playbooks")
        self.installer = j(self.pk, "installer")
        self.srcdata = j(base, "srcdata")
        self.kubespray = j(base, "kubespray")
        self.venv = j(self.kubespray, "venv")

    def layout(self):
        return [self.conf_registry, self.conf_repo, self.data_registry, self.data_registry_docker, self.repos,
                self.repo_k8s, self.repo_helm, self.repo_os, self.repo_certs, self.nfs, self.pk, self.script,
                self.state_dir, self.logs, self.playbooks, self.installer, self.srcdata]


class Ctx(object):
    def __init__(self, base, persist=True):
        self.p = Paths(os.path.abspath(base))
        self.work = self.p.pk
        self.logs = self.p.logs
        self.persist = persist
        self.state_path = os.path.join(self.p.state_dir, BUNDLE["bundle_id"] + ".json")
        self.rt = None
        self.secrets = {}   # cluster -> {"ssh": ..., "become": ...}; memory only
        if persist:
            for d in (self.p.state_dir, self.p.logs):
                if not os.path.isdir(d):
                    os.makedirs(d)
        fresh = not os.path.exists(self.state_path)
        self.state = {} if fresh else json.load(open(self.state_path))
        if fresh:
            self.inherit_previous()
        self.state.setdefault("bundle_id", BUNDLE["bundle_id"])
        self.state.setdefault("bastion_host", BUNDLE["bastion"]["host"] or "")
        self.state.setdefault("endpoints", {})
        self.state.setdefault("clusters", {})
        for c in BUNDLE["clusters"]:
            st = self.state["clusters"].setdefault(c["name"], {})
            st.setdefault("nodes", [dict(n) for n in c["nodes"]])
            st.setdefault("ssh_user", c.get("ssh_user") or "")
            st.setdefault("ssh_key", os.path.expanduser("~/.ssh/id_rsa"))
            st.setdefault("steps", {})
        self.save()

    INHERIT = ("bastion_host", "endpoints", "local_repo", "pushed", "ntp")

    def inherit_previous(self):
        """A Deploy Node already configured by an earlier bundle (or an earlier run) keeps its repository,
        registry, local OS repo and NTP settings — a new bundle must not configure them again."""
        if not os.path.isdir(self.p.state_dir):
            return
        cands = [os.path.join(self.p.state_dir, f) for f in os.listdir(self.p.state_dir)
                 if f.endswith(".json") and f != os.path.basename(self.state_path)]
        for path in sorted(cands, key=os.path.getmtime, reverse=True):
            try:
                prev = json.load(open(path))
            except (IOError, ValueError):
                continue
            if not (prev.get("steps") or {}).get("repo") and not (prev.get("endpoints") or {}).get("repo_mode"):
                continue
            for k in self.INHERIT:
                if prev.get(k):
                    self.state[k] = prev[k]
            self.state["inherited_from"] = prev.get("bundle_id")
            return

    def save(self):
        if not self.persist:
            return
        tmp = self.state_path + ".tmp"
        with open(tmp, "w") as f:
            json.dump(self.state, f, indent=2, ensure_ascii=False)
        os.replace(tmp, self.state_path)

    def mark(self, cluster, step, value=True):
        if cluster is None:
            self.state.setdefault("steps", {})[step] = value
        else:
            self.state["clusters"][cluster]["steps"][step] = value
        self.save()

    @property
    def bastion(self):
        return self.state["bastion_host"]

    def logfile(self, name):
        return os.path.join(self.logs, datetime.datetime.now().strftime("%Y%m%d-%H%M%S-") + name + ".log")

    def inv_dir(self, name):
        return os.path.join(self.p.kubespray, "inventory", name)

    # endpoints chosen on site (this Deploy Node or existing registry/repository)
    @property
    def ep(self):
        return self.state["endpoints"]

    def files_base(self):
        return (self.ep.get("files_base") or "http://%s:%d" % (self.bastion, BUNDLE["ports"]["files"])).rstrip("/")

    def registry_hostport(self):
        return self.ep.get("registry") or "%s:%d" % (self.bastion, BUNDLE["ports"]["registry"])

    def registry_url(self):
        return "%s://%s" % (self.ep.get("registry_scheme") or "http", self.registry_hostport())

    def registry_ref(self):
        proj = (self.ep.get("registry_project") or "").strip("/")
        return self.registry_hostport() + ("/" + proj if proj else "")

    def token_values(self):
        return {TOK["registry_hostport"]: self.registry_hostport(), TOK["registry_url"]: self.registry_url(),
                TOK["registry"]: self.registry_ref(), TOK["files_url"]: self.files_base() + "/kubernetes"}


def substitute_tokens(ctx, text):
    vals = ctx.token_values()
    for k in sorted(vals, key=len, reverse=True):   # PLAYCE_REGISTRY_HOSTPORT before PLAYCE_REGISTRY
        if k in text:
            if not ctx.bastion and not ctx.ep.get("registry"):
                raise Abort("Bastion 주소(또는 저장소·레지스트리)가 정해지지 않았습니다: sudo ./install.sh repo")
            text = text.replace(k, vals[k])
    return text


def sh(cmd, check=True, capture=False, log=None, env=None, quiet=False, input_text=None, timeout=None):
    """Run a command. capture → return stdout; log → tee to file."""
    if not quiet and not capture:
        print("  " + C + "$ " + (cmd if isinstance(cmd, str) else " ".join(cmd)) + X)
    if capture:
        p = subprocess.Popen(cmd, shell=isinstance(cmd, str), stdout=subprocess.PIPE, stderr=subprocess.PIPE,
                             universal_newlines=True, env=env, stdin=subprocess.PIPE if input_text else None)
        try:
            out, err = p.communicate(input_text, timeout=timeout)
        except subprocess.TimeoutExpired:
            p.kill()
            if check:
                raise RuntimeError("시간 초과: " + str(cmd))
            return ""
        if check and p.returncode != 0:
            raise RuntimeError("명령 실패 (" + str(p.returncode) + "): " + str(cmd) + "\n" + err[-1500:])
        return out
    lf = open(log, "a") if log else None
    p = subprocess.Popen(cmd, shell=isinstance(cmd, str), stdout=subprocess.PIPE, stderr=subprocess.STDOUT,
                         universal_newlines=True, env=env, bufsize=1)
    for line in p.stdout:
        sys.stdout.write(line)
        if lf:
            lf.write(line)
    p.wait()
    if lf:
        lf.close()
    if check and p.returncode != 0:
        raise RuntimeError("명령 실패 (" + str(p.returncode) + "): " + str(cmd) + (" — 로그: " + log if log else ""))
    return p.returncode


def quiet_out(cmd, timeout=10):
    """stdout of a read-only probe command, '' if missing/failing."""
    try:
        return sh(cmd, capture=True, check=False, timeout=timeout).strip()
    except OSError:
        return ""


def os_release():
    d = {}
    try:
        for line in open("/etc/os-release"):
            if "=" in line:
                k, v = line.rstrip().split("=", 1)
                d[k] = v.strip('"')
    except IOError:
        pass
    return d


def local_os_key():
    d = os_release()
    i, v = d.get("ID", ""), d.get("VERSION_ID", "")
    if i == "ubuntu":
        return "ubuntu-" + v
    if i in ("rocky", "rhel", "almalinux", "centos", "ol") or "rhel" in d.get("ID_LIKE", ""):
        return "el" + v.split(".")[0]
    return None


def bpath(rel):
    return os.path.join(HERE, rel)


def cluster_def(name):
    for c in BUNDLE["clusters"]:
        if c["name"] == name:
            return c
    raise Abort("번들에 없는 클러스터: " + name)


def asset_set(c):
    for s in BUNDLE["asset_sets"]:
        if s["dir"] == c.get("asset_set"):
            return s
    return None


def safe_extract(tar_path, dest, strip=None):
    """Extract with path checks (Python 3.6 has no extraction filter). strip: leading dir to drop.
    Symlinks/hardlinks are kept only when they stay inside dest; device files are refused."""
    dest = os.path.abspath(dest)

    def inside(p):
        p = os.path.abspath(p)
        return p == dest or p.startswith(dest + os.sep)

    def stripped(name):
        if not strip:
            return name
        if name in (strip, strip + "/") or not name.startswith(strip + "/"):
            return None
        return name[len(strip) + 1:]
    with tarfile.open(tar_path) as tf:
        members = []
        for m in tf.getmembers():
            name = stripped(m.name)
            if name is None:
                continue
            target = os.path.join(dest, name)
            if not inside(target) or m.isdev():
                raise Abort("번들 압축 파일에 허용되지 않는 항목이 있습니다: " + m.name)
            if m.issym() and not inside(os.path.join(os.path.dirname(target), m.linkname)):
                continue
            if m.islnk():
                ln = stripped(m.linkname)
                if ln is None or not inside(os.path.join(dest, ln)):
                    continue
                m.linkname = ln
            m.name = name
            members.append(m)
        tf.extractall(dest, members=members)


# --------------------------------------------------------------------------- 1. verify
def cmd_verify(ctx):
    title("1. 번들 무결성 검증 (SHA256SUMS)")
    bad_files = []
    lines = [l for l in open(bpath("SHA256SUMS")).read().splitlines() if l.strip()]
    for i, line in enumerate(lines, 1):
        digest, rel = line.split("  ", 1)
        p = bpath(rel)
        h = hashlib.sha256()
        try:
            with open(p, "rb") as f:
                for chunk in iter(lambda: f.read(4 << 20), b""):
                    h.update(chunk)
        except IOError:
            bad_files.append(rel + " (없음)")
            continue
        if h.hexdigest() != digest:
            bad_files.append(rel)
        sys.stdout.write("\r  검사 %d/%d" % (i, len(lines)))
        sys.stdout.flush()
    print("")
    if bad_files:
        for b_ in bad_files:
            bad("체크섬 불일치: " + b_)
        raise Abort("번들이 손상되었거나 변경되었습니다. 다시 복사하세요.")
    ok("모든 파일 체크섬 일치 (%d개, 번들 %s)" % (len(lines), BUNDLE["bundle_id"]))
    ctx.mark(None, "verified")


# --------------------------------------------------------------------------- 2. Deploy Node environment check
def bundle_asset_bytes():
    total = 0
    for line in open(bpath("SHA256SUMS")):
        rel = line.rstrip("\n").split("  ", 1)[-1]
        if rel.startswith("assets/"):
            try:
                total += os.path.getsize(bpath(rel))
            except OSError:
                pass
    return total


def existing_parent(path):
    while path and not os.path.exists(path):
        path = os.path.dirname(path)
    return path or "/"


def gib(n):
    return "%.1fGiB" % (n / 1024.0 ** 3)


def port_in_use(port, host="127.0.0.1"):
    try:
        socket.create_connection((host, port), timeout=2).close()
        return True
    except (socket.error, socket.timeout):
        return False


def port_owner(port):
    out = quiet_out("ss -ltnpH 'sport = :%d' 2>/dev/null" % port)
    m = re.search(r'users:\(\("([^"]+)"', out)
    return m.group(1) if m else (out.split("\n")[0][:60] if out else "")


def http_code(url, timeout=5):
    out = quiet_out(["curl", "-sk", "-o", "/dev/null", "-m", str(timeout), "-w", "%{http_code}", url], timeout=timeout + 3)
    return out or "000"


def http_get(url, timeout=5):
    return quiet_out(["curl", "-sfk", "-m", str(timeout), url], timeout=timeout + 3)


def known_node_ips(ctx):
    return [n["ip"] for cs in ctx.state["clusters"].values() for n in cs["nodes"] if n.get("ip")]


def cmd_env(ctx):
    title("2. Deploy Node 환경 점검")
    res = []

    def add(cat, item, status, detail):
        res.append({"category": cat, "item": item, "status": status, "detail": detail})

    osr = os_release()
    add("OS", "배포판", "ok", "%s · kernel %s" % (osr.get("PRETTY_NAME", "?"), os.uname()[2]))
    key = local_os_key()
    if BUNDLE["mode"] == "airgap":
        have = [r["key"] for r in BUNDLE["os_repos"]]
        add("OS", "로컬 OS 저장소", "ok" if key in have else "warn",
            ("번들에 %s 저장소 포함 (유틸리티·podman 오프라인 설치)" % key) if key in have
            else "번들에 이 OS(%s) 저장소 없음 (포함: %s) — 기존 Docker/Podman·유틸리티 필요" % (key, ", ".join(have) or "없음"))
    # resources
    cpu = os.cpu_count() or 0
    add("자원", "CPU 코어", "ok" if cpu >= 4 else "warn" if cpu >= 2 else "fail", "%d core (권장 4 이상)" % cpu)
    mem = 0
    try:
        for line in open("/proc/meminfo"):
            if line.startswith("MemTotal:"):
                mem = int(line.split()[1]) * 1024
    except IOError:
        pass
    add("자원", "메모리", "ok" if mem >= 8 * 1024 ** 3 else "warn" if mem >= 4 * 1024 ** 3 else "fail",
        "%s (권장 8GiB 이상)" % gib(mem))
    need = int(bundle_asset_bytes() * 2.2) + 5 * 1024 ** 3
    where = existing_parent(ctx.p.base)
    stv = os.statvfs(where)
    free = stv.f_bavail * stv.f_frsize
    add("자원", "디스크", "ok" if free >= need * 1.2 else "warn" if free >= need else "fail",
        "%s 여유 %s · 필요 약 %s (저장소 압축 해제 + 레지스트리)" % (where, gib(free), gib(need)))
    # network
    addrs = []
    for line in quiet_out("ip -o -4 addr show 2>/dev/null").splitlines():
        f = line.split()
        if len(f) >= 4 and f[1] != "lo":
            addrs.append("%s %s" % (f[1], f[3]))
    add("네트워크", "인터페이스·IP", "ok" if addrs else "fail", ", ".join(addrs) or "IPv4 주소가 있는 인터페이스 없음")
    dr = quiet_out("ip route show default 2>/dev/null")
    add("네트워크", "기본 경로", "ok" if dr else "warn", dr.split("\n")[0] if dr else "기본 경로 없음 (Air-gap 망 분리면 정상일 수 있음 — 노드 경로 확인)")
    for ip in known_node_ips(ctx)[:30]:
        out = quiet_out("ip route get %s 2>/dev/null" % ip)
        m = re.search(r"dev (\S+).*?src (\S+)", out)
        add("네트워크", "노드 경로 %s" % ip, "ok" if m else "fail", ("dev %s · src %s" % m.groups()) if m else "경로 없음")
    if ctx.bastion and BUNDLE["mode"] == "airgap":
        mine = local_ips()
        if valid_ip(ctx.bastion) is None and ctx.bastion not in mine:
            add("네트워크", "Bastion 주소", "warn", "%s 는 이 서버의 IP가 아닙니다 (NAT/VIP면 정상) · 이 서버: %s" % (ctx.bastion, ", ".join(mine)))
    # DNS
    ns = []
    try:
        ns = [l.split()[1] for l in open("/etc/resolv.conf") if l.startswith("nameserver") and len(l.split()) > 1]
    except IOError:
        pass
    add("DNS", "nameserver", "ok" if ns else "warn", ", ".join(ns) or "/etc/resolv.conf 에 nameserver 없음")
    hn = socket.gethostname()
    res_h = quiet_out(["getent", "hosts", hn], timeout=6)
    add("DNS", "hostname 해석", "ok" if res_h else "warn", (hn + " → " + res_h.split()[0]) if res_h else "%s 해석 실패 — /etc/hosts 등록 권장" % hn)
    # time
    sync = quiet_out(["timedatectl", "show", "-p", "NTPSynchronized", "--value"])
    tz = quiet_out(["timedatectl", "show", "-p", "Timezone", "--value"])
    src = quiet_out("chronyc -n sources 2>/dev/null | awk '/^\\^\\*/{print $2}'")
    add("시간", "NTP 동기화", "ok" if sync == "yes" else "warn",
        ("동기화됨" if sync == "yes" else "미동기화/확인 불가 — 구성 단계에서 현재 시간을 기준으로 노드에 NTP 제공") + (" · 소스 %s" % src if src else "") + (" · TZ %s" % tz if tz else "") +
        " · " + datetime.datetime.now().strftime("%Y-%m-%d %H:%M:%S"))
    # security
    se = quiet_out(["getenforce"])
    if se:
        add("보안", "SELinux", "ok", se + (" (컨테이너는 label=disable로 실행)" if se == "Enforcing" else ""))
    fw = "firewalld" if quiet_out(["systemctl", "is-active", "firewalld"]) == "active" else \
        "ufw" if "Status: active" in quiet_out(["ufw", "status"]) else ""
    add("보안", "방화벽", "warn" if fw else "ok", ("%s 활성 — 저장소·레지스트리 포트 개방 필요 (구성 단계에서 제안)" % fw) if fw else "비활성")
    # ports / runtime / tools
    for label, port in (("파일 저장소", ctx.ep.get("files_port") or BUNDLE["ports"]["files"]),
                        ("레지스트리", ctx.ep.get("registry_port") or BUNDLE["ports"]["registry"])):
        if port_in_use(port):
            add("포트", "%s :%d" % (label, port), "warn", "사용 중 (%s) — 구성 단계에서 재사용 또는 다른 포트 선택" % (port_owner(port) or "확인 불가"))
        else:
            add("포트", "%s :%d" % (label, port), "ok", "사용 가능")
    rts = []
    if shutil.which("docker"):
        rts.append("docker " + (quiet_out(["docker", "version", "--format", "{{.Server.Version}}"]) or "(데몬 중지)"))
    if shutil.which("podman"):
        rts.append("podman " + quiet_out(["podman", "version", "--format", "{{.Client.Version}}"]))
    add("런타임", "컨테이너 런타임", "ok" if rts else "warn", ", ".join(rts) or "없음 — 로컬 저장소에서 podman 설치")
    missing = [t for t in ("tar", "ssh", "ssh-keygen", "ssh-copy-id", "curl", "ping", "ip", "ss") if not shutil.which(t)]
    add("도구", "필수 명령", "ok" if not missing else "warn", "모두 있음" if not missing else "없음: " + ", ".join(missing))
    add("도구", "Python", "ok", sys.version.split()[0])
    rows = []
    for r in res:
        mark = (G + "OK" + X) if r["status"] == "ok" else (Y + "경고" + X) if r["status"] == "warn" else (R + "실패" + X)
        rows.append([r["category"], r["item"], mark, r["detail"]])
    table(rows, ["구분", "항목", "결과", "내용"])
    if ctx.persist:
        path = ctx.logfile("env-check").replace(".log", ".json")
        json.dump({"checked_at": datetime.datetime.now().isoformat(), "results": res}, open(path, "w"), indent=2, ensure_ascii=False)
        print("  결과 저장: " + path)
    fails = [r for r in res if r["status"] == "fail"]
    warns = [r for r in res if r["status"] == "warn"]
    ctx.state["env_check"] = {"fail": len(fails), "warn": len(warns), "at": datetime.datetime.now().isoformat()}
    ctx.save()
    if fails:
        bad("실패 %d건: %s" % (len(fails), ", ".join(r["item"] for r in fails)))
        if ASSUME_YES or not yes("실패 항목이 있습니다. 그래도 계속할까요?", False):
            raise Abort("Deploy Node 환경 점검 실패 항목을 해결한 뒤 다시 실행하세요")
    elif warns:
        warn("경고 %d건 — 위 내용을 확인하세요" % len(warns))
        if not yes("계속할까요?", True):
            raise Abort("사용자 중단")
    else:
        ok("Deploy Node 환경 점검 통과")
    ctx.mark(None, "env")


# --------------------------------------------------------------------------- 3. Deploy Node configuration
def install_layout(ctx):
    """Create the /playcecloud layout and install this installer under playcekube/."""
    for d in ctx.p.layout():
        if not os.path.isdir(d):
            os.makedirs(d)
    src = bpath("installer")
    for f in os.listdir(src):
        if f.endswith(".py"):
            shutil.copy(os.path.join(src, f), os.path.join(ctx.p.installer, f))
    if os.path.isdir(os.path.join(src, "playbooks")):
        for f in os.listdir(os.path.join(src, "playbooks")):
            shutil.copy(os.path.join(src, "playbooks", f), os.path.join(ctx.p.playbooks, f))
    script = os.path.join(ctx.p.script, "install_playcekube")
    with open(script, "w") as f:
        f.write("#!/usr/bin/env bash\n# Playce Kube Deploy Node install script (generated). Bundle %s\n"
                "export PLAYCE_BUNDLE_DIR=\"${PLAYCE_BUNDLE_DIR:-%s}\"\n"
                "exec python3 %s --base %s \"$@\"\n"
                % (BUNDLE["bundle_id"], HERE, os.path.join(ctx.p.installer, "playce_installer.py"), ctx.p.base))
    os.chmod(script, 0o755)
    json.dump({"bundle_id": BUNDLE["bundle_id"], "bundle_dir": HERE, "installed_at": datetime.datetime.now().isoformat()},
              open(os.path.join(ctx.p.pk, "current-bundle.json"), "w"), indent=2)
    ok("디렉터리 구성: %s (conf · data · playcekube · srcdata · kubespray)" % ctx.p.base)
    ok("설치 스크립트: " + script)
    if not os.path.abspath(HERE).startswith(ctx.p.srcdata + os.sep):
        warn("번들이 원본 보관 경로 밖에 있습니다: %s (표준: %s/<번들>) — 설치에는 지장 없음" % (HERE, ctx.p.srcdata))


def extract_os_repo(ctx, repo):
    target = os.path.join(ctx.p.repo_os, repo["key"])
    if not os.path.isdir(target):
        safe_extract(bpath(repo["path"]), ctx.p.repos)   # archive holds os/<key>/...
    return target


def local_repo(ctx):
    key = local_os_key()
    return next((r for r in BUNDLE["os_repos"] if r["key"] == key), None)


def pkg_installed(fmt, name):
    if fmt == "deb":
        return quiet_out(["dpkg-query", "-W", "-f=${Status}", name]).endswith("ok installed")   # "hold ok installed" too
    return subprocess.call(["rpm", "-q", name], stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL) == 0


def apt_local_opts(ctx, path):
    lst = os.path.join(ctx.p.conf_repo, "playcecloud-local.list")
    with open(lst, "w") as f:
        f.write("deb [trusted=yes] file:%s ./\n" % path)
    return "-o Dir::Etc::SourceList=%s -o Dir::Etc::SourceParts=/dev/null" % lst


def record_pins(ctx, pkgs):
    path = os.path.join(ctx.p.conf_repo, "pinned-packages.txt")
    cur = set(open(path).read().split()) if os.path.exists(path) else set()
    with open(path, "w") as f:
        f.write("\n".join(sorted(cur | set(pkgs))) + "\n")


def pin_packages(ctx, fmt, pkgs):
    """Fix installed versions so later upgrades do not change them."""
    pkgs = [p for p in pkgs if pkg_installed(fmt, p)]
    if not pkgs:
        return
    if fmt == "deb":
        sh(["apt-mark", "hold"] + pkgs, capture=True, check=False)
        ok("버전 고정 (apt-mark hold): " + " ".join(pkgs))
    else:
        if subprocess.call("dnf versionlock list >/dev/null 2>&1", shell=True) == 0:
            sh(["dnf", "versionlock", "add"] + pkgs, capture=True, check=False)
            ok("버전 고정 (dnf versionlock): " + " ".join(pkgs))
        else:
            conf = "/etc/dnf/dnf.conf"
            text = open(conf).read() if os.path.exists(conf) else "[main]\n"
            shutil.copy(conf, os.path.join(ctx.p.conf_repo, "dnf.conf.bak-" + datetime.datetime.now().strftime("%Y%m%d%H%M%S"))) \
                if os.path.exists(conf) else None
            m = re.search(r"^exclude\s*=\s*(.*)$", text, re.M)
            have = set(m.group(1).replace(",", " ").split()) if m else set()
            line = "exclude=" + " ".join(sorted(have | set(pkgs)))
            text = (text[:m.start()] + line + text[m.end():]) if m else re.sub(r"^\[main\]\s*$", "[main]\n" + line, text, count=1, flags=re.M)
            open(conf, "w").write(text)
            ok("버전 고정 (dnf.conf exclude): " + " ".join(pkgs))
    record_pins(ctx, pkgs)


def local_install(ctx, repo, pkgs, pin=True):
    """Install from the bundle's LOCAL OS repository only (never the distro's default repositories)."""
    path = extract_os_repo(ctx, repo)
    if repo["format"] == "deb":
        opts = apt_local_opts(ctx, path)
        sh("apt-get %s update" % opts)
        sh("DEBIAN_FRONTEND=noninteractive apt-get %s install -y --no-install-recommends %s" % (opts, " ".join(pkgs)))
    else:
        if os.path.exists("/etc/yum.repos.d/playcecloud-local.repo"):
            sh("dnf -y --disablerepo='*' --enablerepo=playcecloud-local install %s" % " ".join(pkgs))
        else:
            sh("dnf -y --disablerepo='*' --repofrompath=playcecloud-tmp,file://%s --setopt=playcecloud-tmp.gpgcheck=0 install %s"
               % (path, " ".join(pkgs)))
    if pin:
        pin_packages(ctx, repo["format"], pkgs)


def configure_local_repo(ctx, repo, disable_others):
    path = extract_os_repo(ctx, repo)
    backup = os.path.join(ctx.p.conf_repo, "os-backup-" + datetime.datetime.now().strftime("%Y%m%d%H%M%S"))
    moved = []
    if repo["format"] == "deb":
        if disable_others:
            os.makedirs(backup)
            for f in ["/etc/apt/sources.list"] + [os.path.join("/etc/apt/sources.list.d", x) for x in
                                                  (os.listdir("/etc/apt/sources.list.d") if os.path.isdir("/etc/apt/sources.list.d") else [])]:
                if os.path.isfile(f) and os.path.basename(f) not in ("playcecloud-local.list",):
                    shutil.move(f, os.path.join(backup, os.path.basename(f)))
                    moved.append(f)
        open("/etc/apt/sources.list.d/playcecloud-local.list", "w").write("deb [trusted=yes] file:%s ./\n" % path)
        if os.path.isdir("/etc/apt/preferences.d"):
            open("/etc/apt/preferences.d/playcecloud-local", "w").write(
                "# Playce Cloud: prefer the local repository\nPackage: *\nPin: origin \"\"\nPin-Priority: 990\n")
        sh("apt-get %s update" % apt_local_opts(ctx, path), check=False)
    else:
        if disable_others:
            os.makedirs(backup)
            for x in os.listdir("/etc/yum.repos.d"):
                f = os.path.join("/etc/yum.repos.d", x)
                if x.endswith(".repo") and x != "playcecloud-local.repo":
                    shutil.move(f, os.path.join(backup, x))
                    moved.append(f)
        open("/etc/yum.repos.d/playcecloud-local.repo", "w").write(
            "[playcecloud-local]\nname=Playce Cloud local repository (%s)\nbaseurl=file://%s\nenabled=1\ngpgcheck=0\n"
            "priority=1\nmodule_hotfixes=1\n" % (repo["key"], path))
        sh("dnf -y --disablerepo='*' --enablerepo=playcecloud-local makecache", check=False)
    ctx.state["local_repo"] = {"key": repo["key"], "format": repo["format"], "path": path,
                               "backup": backup if moved else None, "disabled": moved}
    ctx.save()
    ok("기본 OS 저장소 = 로컬 저장소 %s" % path + (" · 기존 설정 %d개 보관: %s" % (len(moved), backup) if moved else ""))


def setup_local_repo(ctx):
    repo = local_repo(ctx)
    if not repo:
        warn("이 Deploy Node OS(%s)용 로컬 저장소가 번들에 없습니다 — 유틸리티 설치를 건너뜁니다 (기본 저장소는 사용하지 않음)" % local_os_key())
        return None
    title("3-1. 로컬 OS 저장소 · 유틸리티 (버전 고정)")
    if not ctx.state.get("local_repo") or yes("로컬 저장소 설정을 다시 할까요?", False):
        print("  Deploy Node의 유틸리티는 기본(인터넷/사내) 저장소가 아니라 번들의 로컬 저장소에서 설치합니다.")
        if yes("Deploy Node의 기본 OS 저장소를 로컬 저장소(%s)로 설정할까요?" % os.path.join(ctx.p.repo_os, repo["key"]), True):
            configure_local_repo(ctx, repo, yes("기존 OS 저장소 설정을 비활성화(보관)할까요? (Air-gap에서 접근 불가한 저장소로 인한 오류 방지)",
                                                BUNDLE["mode"] == "airgap"))
    avail = set(repo.get("available") or repo.get("packages") or [])
    missing = [p for p in DEPLOY_UTILS[repo["format"]] if p in avail and not pkg_installed(repo["format"], p)]
    if missing:
        print("  설치할 유틸리티 (로컬 저장소, 설치 후 버전 고정): " + " ".join(missing))
        if yes("설치할까요?", True):
            local_install(ctx, repo, missing)
    else:
        ok("필요한 유틸리티가 이미 설치되어 있습니다")
    return repo


def detect_runtime(ctx, bootstrap=True):
    """Use an existing Docker/Podman; only when none exists install podman from the local repository."""
    if ctx.rt:
        return ctx.rt
    if shutil.which("docker"):
        if subprocess.call(["docker", "info"], stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL) == 0:
            ctx.rt = "docker"
            return ctx.rt
        if bootstrap and not ASSUME_YES and shutil.which("systemctl") and yes("Docker가 설치되어 있지만 실행 중이 아닙니다. 시작할까요?", True):
            sh(["systemctl", "enable", "--now", "docker"], check=False)
            if subprocess.call(["docker", "info"], stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL) == 0:
                ctx.rt = "docker"
                return ctx.rt
    if shutil.which("podman"):
        ctx.rt = "podman"
        if bootstrap:
            podman_network_deps(ctx)
        return ctx.rt
    if not bootstrap or BUNDLE["mode"] != "airgap":
        raise Abort("podman 또는 docker가 필요합니다")
    repo = local_repo(ctx)
    if not repo or "podman" not in (repo.get("available") or ["podman"]):
        raise Abort("컨테이너 런타임이 없고, 이 Deploy Node OS(%s)용 오프라인 저장소에 podman이 없습니다. "
                    "Docker 또는 Podman을 먼저 설치하세요." % local_os_key())
    warn("컨테이너 런타임이 없어 로컬 저장소에서 podman을 설치합니다 (%s, 버전 고정)" % repo["key"])
    if not yes("podman을 설치할까요?", True):
        raise Abort("컨테이너 런타임이 필요합니다")
    avail = set(repo.get("available") or [])
    local_install(ctx, repo, ["podman"] + [p for p in PODMAN_EXTRAS if p in avail and p != "podman"])
    ctx.rt = "podman"
    podman_network_deps(ctx)
    return "podman"


# podman's netavark needs iptables (or nft) for published ports; minimal installs may lack it
PODMAN_EXTRAS = ("iptables", "nftables", "aardvark-dns", "conntrack")


def podman_network_deps(ctx):
    if shutil.which("iptables") or shutil.which("nft"):
        return
    repo = local_repo(ctx)
    avail = set((repo or {}).get("available") or [])
    want = [p for p in ("iptables", "nftables") if p in avail]
    if repo and want:
        warn("podman 포트 게시에 필요한 iptables/nftables가 없어 로컬 저장소에서 설치합니다")
        local_install(ctx, repo, want)
    else:
        warn("iptables/nft 명령이 없습니다 — podman 포트 게시가 실패할 수 있습니다 (iptables 설치 필요)")


def rt(ctx, args, **kw):
    return sh([ctx.rt] + args, **kw)


def running(ctx, name):
    out = sh([ctx.rt, "ps", "--format", "{{.Names}}"], capture=True, check=False)
    return name in out.split()


def image_exists(ctx, ref):
    cmd = [ctx.rt, "image", "exists", ref] if ctx.rt == "podman" else [ctx.rt, "image", "inspect", ref]
    try:
        return subprocess.call(cmd, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL) == 0
    except OSError:
        return False


def local_image(ctx, img):
    """Local name of a loaded image. Archives saved by Docker carry short names for docker.io images
    (nginx:1.27-alpine) which podman stores as localhost/nginx:1.27-alpine."""
    short = img
    for pre in ("docker.io/library/", "index.docker.io/library/", "docker.io/", "index.docker.io/"):
        if img.startswith(pre):
            short = img[len(pre):]
            break
    cands = [img, short, "localhost/" + short]
    if "/" not in short:
        cands.append("docker.io/library/" + short)
    elif short.split("/", 1)[0].find(".") < 0:
        cands.append("docker.io/" + short)
    for c in cands:
        if image_exists(ctx, c):
            return c
    return img


def container_port(ctx, name):
    out = quiet_out([ctx.rt, "port", name])
    m = re.search(r":(\d+)\s*$", out.split("\n")[0]) if out else None
    return int(m.group(1)) if m else None


def extract_assets(ctx):
    for s in BUNDLE["asset_sets"]:
        marker = os.path.join(ctx.p.repo_k8s, ".extracted-" + s["dir"].replace("/", "_"))
        if not os.path.exists(marker):
            print("  설치 파일 압축 해제 → %s  (%s)" % (ctx.p.repo_k8s, s["dir"]))
            safe_extract(bpath(s["files"]["offline-files"]), ctx.p.repo_k8s, strip="offline-files")
            open(marker, "w").write("ok")
    for s in BUNDLE["asset_sets"]:
        if s["files"].get("helm-charts"):
            safe_extract(bpath(s["files"]["helm-charts"]), ctx.p.repo_helm)
            ok("Helm chart: %s → %s" % (", ".join(c["file"] for c in s.get("charts") or []), ctx.p.repo_helm))
    for r in BUNDLE["os_repos"]:
        extract_os_repo(ctx, r)
        ok("OS 패키지 저장소: %s (%s)" % (os.path.join(ctx.p.repo_os, r["key"]), r["format"]))
    open(os.path.join(ctx.p.repos, "healthz"), "w").write("playce-repo-ok\n")
    meta_path = os.path.join(ctx.p.repos, "playce-repo.json")
    meta = json.load(open(meta_path)) if os.path.exists(meta_path) else {"bundles": []}
    if BUNDLE["bundle_id"] not in meta["bundles"]:
        meta["bundles"].append(BUNDLE["bundle_id"])
    meta["updated_at"] = datetime.datetime.now().isoformat()
    json.dump(meta, open(meta_path, "w"), indent=2)


def ask_port(label, default):
    return int(ask("%s 포트" % label, default, lambda v: None if v.isdigit() and 0 < int(v) < 65536 else "1~65535"))


NGINX_CONF = """# Playce Cloud file repository (generated by playce_installer)
server {
    listen 80;
    server_name _;
    root /usr/share/nginx/html;
    autoindex on;
    autoindex_exact_size off;
    sendfile on;
    tcp_nopush on;
    location / { try_files $uri $uri/ =404; }
}
"""

REGISTRY_CONF = """# Playce Cloud registry (generated by playce_installer)
version: 0.1
log:
  fields:
    service: registry
storage:
  filesystem:
    rootdirectory: /var/lib/registry
  delete:
    enabled: true
http:
  addr: :5000
  headers:
    X-Content-Type-Options: [nosniff]
health:
  storagedriver:
    enabled: true
    interval: 10s
    threshold: 3
"""


def configured_repository(ctx):
    """Repository already set up on an earlier run/bundle and answering → reuse it as is."""
    ep = ctx.ep
    if not ep.get("repo_mode"):
        if ctx.rt and running(ctx, "playce-repository"):
            port = container_port(ctx, "playce-repository")
            if port and http_get("http://127.0.0.1:%d/healthz" % port) == "playce-repo-ok":
                ep.update(repo_mode="local", files_base="http://%s:%d" % (ctx.bastion, port), files_port=port)
                ctx.save()
                return True
        return False
    url = ctx.files_base()
    if ep.get("repo_mode") != "external" and ep.get("files_port"):
        url = "http://127.0.0.1:%d" % ep["files_port"]
    return http_get(url + "/healthz") == "playce-repo-ok"


def setup_repository(ctx):
    title("3-3. 파일·OS 저장소")
    ep = ctx.ep
    if configured_repository(ctx):
        ok("이미 구성된 저장소: %s (%s)" % (ctx.files_base(), {"local": "이 Deploy Node", "existing-local": "이 Deploy Node 기존 서비스",
                                                          "external": "기존 저장소"}.get(ep.get("repo_mode"), ep.get("repo_mode"))))
        if not yes("저장소를 다시 구성할까요? (아니오 = 그대로 사용)", False):
            return verify_repository(ctx)
    print("  1) 이 Deploy Node에 구성 (nginx 컨테이너, 웹 루트 %s, 설정 %s)" % (ctx.p.repos, ctx.p.conf_repo))
    print("  2) 기존 저장소 사용 (이미 운영 중인 HTTP 저장소)")
    choice = ask("선택", "2" if ep.get("repo_mode") == "external" else "1", lambda v: None if v in ("1", "2") else "1 또는 2")
    if choice == "1":
        port = ep.get("files_port") or BUNDLE["ports"]["files"]
        while True:
            mine = running(ctx, "playce-repository") and container_port(ctx, "playce-repository") == port
            if mine and http_get("http://127.0.0.1:%d/healthz" % port) == "playce-repo-ok" and \
                    not yes("playce-repository 컨테이너(:%d)가 동작 중입니다. 컨테이너를 다시 만들까요? (아니오 = 그대로 사용)" % port, False):
                ep.update(repo_mode="local", files_base="http://%s:%d" % (ctx.bastion, port), files_port=port)
                ctx.save()
                return verify_repository(ctx)
            if mine or not port_in_use(port):
                break
            meta = http_get("http://127.0.0.1:%d/playce-repo.json" % port)
            if http_get("http://127.0.0.1:%d/healthz" % port) == "playce-repo-ok":
                ok("포트 %d 에서 Playce 저장소가 이미 동작 중입니다%s" % (port, " (이 번들 포함)" if BUNDLE["bundle_id"] in meta else ""))
                if yes("이 저장소를 그대로 사용할까요? (웹 루트가 %s 인지 확인)" % ctx.p.repos, True):
                    ep.update(repo_mode="existing-local", files_base="http://%s:%d" % (ctx.bastion, port), files_port=port)
                    ctx.save()
                    return verify_repository(ctx)
            warn("포트 %d 은(는) 다른 서비스가 사용 중입니다: %s" % (port, port_owner(port) or "확인 불가"))
            v = ask("p=다른 포트 사용, e=그 서비스를 기존 저장소로 사용, q=중단", "p")
            if v == "q":
                raise Abort("사용자 중단")
            if v == "e":
                return external_repository(ctx, "http://%s:%d" % (ctx.bastion, port))
            port = ask_port("파일 저장소", port + 1)
        conf = os.path.join(ctx.p.conf_repo, "default.conf")
        open(conf, "w").write(NGINX_CONF)
        infra = BUNDLE["asset_sets"][0]
        load_infra(ctx)
        for old in ("playce-repository", "playce-files"):
            rt(ctx, ["rm", "-f", old], capture=True, check=False)
        rt(ctx, ["run", "-d", "--name", "playce-repository", "--restart=always", "--security-opt", "label=disable",
                 "-p", "%d:80" % port, "-v", ctx.p.repos + ":/usr/share/nginx/html:ro",
                 "-v", conf + ":/etc/nginx/conf.d/default.conf:ro", local_image(ctx, infra["infra_images"]["nginx"])], capture=True)
        ep.update(repo_mode="local", files_base="http://%s:%d" % (ctx.bastion, port), files_port=port)
        ctx.save()
        time.sleep(1)
        if http_get("http://127.0.0.1:%d/healthz" % port) != "playce-repo-ok":
            warn("저장소 응답 확인 실패 — '%s logs playce-repository' 로 확인하세요" % ctx.rt)
        ok("파일·OS 저장소: %s/  (웹 루트 %s)" % (ctx.files_base(), ctx.p.repos))
        return True
    return external_repository(ctx, ep.get("files_base") if ep.get("repo_mode") == "external" else None)


def external_repository(ctx, default):
    url = ask("기존 저장소 URL (예: http://10.0.0.7:8080 또는 http://repo.example.com/playcecloud)", default,
              lambda v: None if re.match(r"^https?://[^\s/]+(/\S*)?$", v) else "http(s)://호스트[:포트][/경로]").rstrip("/")
    ctx.ep.update(repo_mode="external", files_base=url, files_port=None)
    ctx.save()
    print("  이 저장소에는 %s 의 내용이 같은 구조로 있어야 합니다 (kubernetes/, os/, healthz, playce-repo.json)." % ctx.p.repos)
    print("  예) rsync -a %s/ <저장소 서버>:<웹 루트>/" % ctx.p.repos)
    return verify_repository(ctx)


def verify_repository(ctx):
    while True:
        meta = http_get(ctx.files_base() + "/playce-repo.json")
        if BUNDLE["bundle_id"] in meta:
            ok("저장소 확인: %s (이 번들의 파일 포함)" % ctx.files_base())
            return True
        warn("저장소 %s 에서 이 번들(%s)의 파일을 확인하지 못했습니다" % (ctx.files_base(), BUNDLE["bundle_id"]))
        if ASSUME_YES:
            raise Abort("저장소 확인 실패: " + ctx.files_base())
        v = ask("r=다시 확인, s=확인 없이 진행, c=이 Deploy Node에 구성, q=중단", "r")
        if v == "s":
            warn("저장소 확인 없이 진행합니다 — 노드 준비/설치 단계에서 실패할 수 있습니다")
            return False
        if v == "c":
            ctx.ep["repo_mode"] = "local"
            ctx.save()
            return setup_repository(ctx)
        if v == "q":
            raise Abort("사용자 중단")


def load_infra(ctx):
    if ctx.state.get("infra_loaded") == ctx.rt and image_exists(ctx, local_image(ctx, BUNDLE["asset_sets"][0]["infra_images"]["nginx"])):
        return
    rt(ctx, ["load", "-i", bpath(BUNDLE["asset_sets"][0]["files"]["infra-images"])], capture=True)
    ctx.state["infra_loaded"] = ctx.rt
    ctx.save()


def configured_registry(ctx):
    ep = ctx.ep
    if not ep.get("registry_mode"):
        if ctx.rt and running(ctx, "playce-registry"):
            port = container_port(ctx, "playce-registry")
            if port and http_code("http://127.0.0.1:%d/v2/" % port) in ("200", "401"):
                ep.update(registry_mode="local", registry="%s:%d" % (ctx.bastion, port), registry_scheme="http",
                          registry_project="", push_host="localhost:%d" % port, registry_port=port)
                ctx.save()
                return True
        return False
    if ep.get("registry_mode") != "external" and ep.get("registry_port"):
        return http_code("http://127.0.0.1:%d/v2/" % ep["registry_port"]) in ("200", "401")
    return http_code(ctx.registry_url() + "/v2/") in ("200", "401")


def setup_registry(ctx):
    title("3-4. 이미지 레지스트리")
    ep = ctx.ep
    if configured_registry(ctx):
        ok("이미 구성된 레지스트리: %s (%s)" % (ctx.registry_ref(), {"local": "이 Deploy Node", "existing-local": "이 Deploy Node 기존 서비스",
                                                              "external": "기존 레지스트리"}.get(ep.get("registry_mode"), ep.get("registry_mode"))))
        if not yes("레지스트리를 다시 구성할까요? (아니오 = 그대로 사용, 이미지는 없는 것만 등록)", False):
            return True
    print("  1) 이 Deploy Node에 구성 (registry 컨테이너, 데이터 %s, 설정 %s)" % (ctx.p.data_registry, ctx.p.conf_registry))
    print("  2) 기존 레지스트리 사용 (Harbor / registry 등)")
    choice = ask("선택", "2" if ep.get("registry_mode") == "external" else "1", lambda v: None if v in ("1", "2") else "1 또는 2")
    if choice == "2":
        return external_registry(ctx)
    port = ep.get("registry_port") or BUNDLE["ports"]["registry"]
    while True:
        mine = running(ctx, "playce-registry") and container_port(ctx, "playce-registry") == port
        if mine:
            ok("기존 playce-registry 컨테이너 사용 (:%d)" % port)
            ep.update(registry_mode="local", registry="%s:%d" % (ctx.bastion, port), registry_scheme="http",
                      registry_project="", push_host="localhost:%d" % port, registry_port=port)
            ctx.save()
            return True
        if not port_in_use(port):
            break
        code = http_code("http://127.0.0.1:%d/v2/" % port)
        if code in ("200", "401"):
            ok("포트 %d 에서 레지스트리가 이미 동작 중입니다 (/v2/ → %s)" % (port, code))
            if yes("이 레지스트리를 그대로 사용할까요?", True):
                ep.update(registry_mode="existing-local", registry="%s:%d" % (ctx.bastion, port), registry_scheme="http",
                          registry_project="", push_host="localhost:%d" % port, registry_port=port)
                ctx.save()
                return True
        warn("포트 %d 은(는) 다른 서비스가 사용 중입니다: %s" % (port, port_owner(port) or "확인 불가"))
        v = ask("p=다른 포트 사용, e=기존 레지스트리 주소 입력, q=중단", "p")
        if v == "q":
            raise Abort("사용자 중단")
        if v == "e":
            return external_registry(ctx)
        port = ask_port("레지스트리", port + 1)
    conf = os.path.join(ctx.p.conf_registry, "config.yml")
    open(conf, "w").write(REGISTRY_CONF)
    load_infra(ctx)
    rt(ctx, ["rm", "-f", "playce-registry"], capture=True, check=False)
    rt(ctx, ["run", "-d", "--name", "playce-registry", "--restart=always", "--security-opt", "label=disable",
             "-p", "%d:5000" % port, "-v", ctx.p.data_registry + ":/var/lib/registry",
             "-v", conf + ":/etc/docker/registry/config.yml:ro", local_image(ctx, BUNDLE["asset_sets"][0]["infra_images"]["registry"])],
       capture=True)
    ep.update(registry_mode="local", registry="%s:%d" % (ctx.bastion, port), registry_scheme="http",
              registry_project="", push_host="localhost:%d" % port, registry_port=port)
    ctx.save()
    ok("이미지 레지스트리: %s  (데이터 %s)" % (ctx.registry_hostport(), ctx.p.data_registry))
    return True


def docker_insecure_ok(hostport):
    try:
        d = json.load(open("/etc/docker/daemon.json"))
    except (IOError, ValueError):
        d = {}
    return hostport in (d.get("insecure-registries") or []), d


def external_registry(ctx):
    ep = ctx.ep
    hp = ask("레지스트리 주소 (host:port)", ep.get("registry") if ep.get("registry_mode") == "external" else None,
             lambda v: None if re.match(r"^[A-Za-z0-9.-]+(:\d+)?$", v) else "host 또는 host:port")
    scheme = ask("프로토콜 (http/https)", ep.get("registry_scheme") or "https", lambda v: None if v in ("http", "https") else "http 또는 https")
    proj = ask("프로젝트/경로 (Harbor 프로젝트 등, 없으면 Enter)", ep.get("registry_project") or "").strip("/")
    while True:
        code = http_code("%s://%s/v2/" % (scheme, hp))
        if code in ("200", "401"):
            break
        bad("%s://%s/v2/ 응답 없음 (HTTP %s)" % (scheme, hp, code))
        v = ask("r=다시 확인, q=중단", "r")
        if v == "q":
            raise Abort("사용자 중단")
    if code == "401":
        warn("인증이 필요한 레지스트리입니다. 이미지 등록 전에 이 서버에서 직접 로그인해 두세요:  %s login %s" % (ctx.rt, hp))
        warn("노드가 이미지를 받으려면 익명 pull 허용이 필요합니다 (아니면 containerd 인증을 별도로 설정)")
        if not yes("로그인을 마쳤습니까?", True):
            raise Abort("레지스트리 로그인 후 다시 실행하세요")
    if ctx.rt == "docker" and scheme == "http":
        okk, d = docker_insecure_ok(hp)
        if not okk:
            warn("Docker가 http 레지스트리 %s 에 push하려면 /etc/docker/daemon.json 의 insecure-registries 등록이 필요합니다" % hp)
            if yes("등록하고 Docker를 재시작할까요? (기존 파일은 백업)", False):
                if os.path.exists("/etc/docker/daemon.json"):
                    shutil.copy("/etc/docker/daemon.json", os.path.join(ctx.p.conf_registry, "daemon.json.bak-" +
                                                                         datetime.datetime.now().strftime("%Y%m%d%H%M%S")))
                d["insecure-registries"] = sorted(set((d.get("insecure-registries") or []) + [hp]))
                json.dump(d, open("/etc/docker/daemon.json", "w"), indent=2)
                sh(["systemctl", "restart", "docker"])
    ep.update(registry_mode="external", registry=hp, registry_scheme=scheme, registry_project=proj, push_host=hp,
              registry_port=None)
    ctx.save()
    ok("기존 레지스트리 사용: %s://%s%s" % (scheme, hp, "/" + proj if proj else ""))
    return True


def push_images(ctx):
    target = ctx.ep.get("push_host") or "localhost:%d" % BUNDLE["ports"]["registry"]
    proj = (ctx.ep.get("registry_project") or "").strip("/")
    dest = target + ("/" + proj if proj else "")
    pushed_all = ctx.state.setdefault("pushed", {})
    pushed = set(pushed_all.get(dest, []))
    port = ctx.ep.get("registry_port")
    if pushed and port and ctx.ep.get("registry_mode") in ("local", "existing-local"):
        # recorded as pushed (earlier run/bundle) but gone from the registry (e.g. data wiped) → push again
        gone = set()
        for img in pushed:
            ref = strip_registry(img)
            repo, tag = (ref.rsplit(":", 1) + ["latest"])[:2] if ":" in ref.split("/")[-1] else (ref, "latest")
            if proj:
                repo = proj + "/" + repo
            code = quiet_out(["curl", "-s", "-o", "/dev/null", "-m", "5", "-w", "%{http_code}", "-I",
                              "-H", "Accept: application/vnd.oci.image.index.v1+json,application/vnd.oci.image.manifest.v1+json,"
                              "application/vnd.docker.distribution.manifest.list.v2+json,application/vnd.docker.distribution.manifest.v2+json",
                              "http://127.0.0.1:%d/v2/%s/manifests/%s" % (port, repo, tag)])
            if code == "404":
                gone.add(img)
        if gone:
            warn("레지스트리에 없는 이미지 %d개를 다시 등록합니다" % len(gone))
            pushed -= gone
    for s in BUNDLE["asset_sets"]:
        todo = [i for i in s["images"] if i not in pushed]
        if not todo:
            ok("이미지 등록 완료 상태 (%s → %s)" % (s["dir"], dest))
            continue
        print("  클러스터 이미지 로드: " + s["dir"])
        rt(ctx, ["load", "-i", bpath(s["files"]["cluster-images"])], capture=True)
        for n, img in enumerate(todo, 1):
            dst = "%s/%s" % (dest, strip_registry(img))
            rt(ctx, ["tag", local_image(ctx, img), dst], capture=True)
            push = ["push", "--tls-verify=false", dst] if ctx.rt == "podman" else ["push", dst]
            rt(ctx, push, capture=True)
            pushed.add(img)
            sys.stdout.write("\r  이미지 등록 %d/%d → %s" % (n, len(todo), dest))
            sys.stdout.flush()
        print("")
        pushed_all[dest] = sorted(pushed)
        ctx.save()


def ensure_kubespray(ctx, c):
    """Put the cluster's Kubespray release at /playcecloud/kubespray (last used); keep inventories."""
    s = asset_set(c)
    if not s or "engine-source" not in s["files"]:
        return None
    ks, tag = ctx.p.kubespray, s["release"]
    marker = os.path.join(ks, ".playce-release")
    cur = open(marker).read().strip() if os.path.exists(marker) else None
    if cur == tag:
        return ks
    tmp = tempfile.mkdtemp(prefix=".kubespray-", dir=ctx.p.base)
    try:
        with tarfile.open(bpath(s["files"]["engine-source"])) as tf:
            top = next(m.name.split("/")[0] for m in tf.getmembers() if m.name and not m.name.startswith("/"))
        safe_extract(bpath(s["files"]["engine-source"]), tmp, strip=top)
        if os.path.isdir(ks):
            backup = ctx.p.base + "/kubespray-%s-%s" % (cur or "pre", datetime.datetime.now().strftime("%Y%m%d%H%M%S"))
            os.rename(ks, backup)
            inv_old = os.path.join(backup, "inventory")
            if os.path.isdir(inv_old):
                for n in os.listdir(inv_old):
                    if n not in ("sample", "local") and not os.path.exists(os.path.join(tmp, "inventory", n)):
                        shutil.copytree(os.path.join(inv_old, n), os.path.join(tmp, "inventory", n), symlinks=True)
            if cur:
                ok("이전 Kubespray(%s)는 %s 에 보관" % (cur, backup))
            else:
                shutil.rmtree(backup, ignore_errors=True)
        os.rename(tmp, ks)
        open(marker, "w").write(tag + "\n")
        ok("Kubespray %s → %s" % (tag, ks))
    finally:
        if os.path.isdir(tmp):
            shutil.rmtree(tmp, ignore_errors=True)
    return ks


CHRONY_BEGIN, CHRONY_END = "# BEGIN PLAYCE KUBE NTP SERVER", "# END PLAYCE KUBE NTP SERVER"


def chrony_conf():
    for c in ("/etc/chrony/chrony.conf", "/etc/chrony.conf"):
        if os.path.exists(c):
            return c
    return None


def ntp_synced():
    """(synced, source) — a selected chrony source (^*) or timedatectl NTPSynchronized=yes."""
    src = quiet_out("chronyc -n sources 2>/dev/null | awk '/^\\^\\*/{print $2}'")
    if src:
        return True, src
    return quiet_out(["timedatectl", "show", "-p", "NTPSynchronized", "--value"]) == "yes", ""


def setup_time_server(ctx):
    """Deploy Node = NTP server for the cluster nodes. Upstream NTP if one is reachable; otherwise this
    server's current clock is served (chrony 'local stratum 10'). Nodes are pointed here in node preparation
    and again after the cluster is installed."""
    title("3-6. 시간 동기화 (Deploy Node = 노드 NTP 서버)")
    conf = chrony_conf()
    if not conf:
        warn("chrony가 없어 NTP 서버를 구성하지 못했습니다 (로컬 저장소에서 chrony 설치 필요) — 노드 시간은 각자 유지됩니다")
        return
    prev = ctx.state.get("ntp") or {}
    if prev.get("configured") and CHRONY_BEGIN in open(conf).read() and \
            not yes("NTP 서버 설정이 이미 있습니다 (%s). 다시 설정할까요?" % prev.get("mode_label", ""), False):
        ok("기존 NTP 서버 설정 사용")
        return
    synced, src = ntp_synced()
    servers = []
    if synced:
        ok("NTP 동기화됨%s — 이 서버를 노드의 NTP 서버로 사용합니다" % (" (소스 %s)" % src if src else ""))
        label = "상위 NTP " + (src or "동기화")
    else:
        warn("도달 가능한 NTP 서버를 찾지 못했습니다 — 현재 시간 정보를 기준으로 사용합니다")
        print("  현재 시간: " + datetime.datetime.now().strftime("%Y-%m-%d %H:%M:%S %Z").strip() +
              "  (UTC " + datetime.datetime.utcnow().strftime("%Y-%m-%d %H:%M:%S") + ")")
        v = ask("현장 NTP 서버 주소 (쉼표 구분, 비우면 이 서버의 현재 시간 사용)", "")
        servers = [x.strip() for x in v.split(",") if x.strip() and valid_host(x.strip()) is None]
        if not servers and not ASSUME_YES and not yes("위 현재 시간이 맞습니까?", True):
            t = ask("현재 시간 입력 (YYYY-MM-DD HH:MM:SS, 이 서버 시간대 기준)", None,
                    lambda x: None if re.match(r"^\d{4}-\d\d-\d\d \d\d:\d\d:\d\d$", x) else "형식: 2026-12-01 09:30:00")
            sh(["date", "-s", t], check=False, capture=True)
            sh("hwclock -w 2>/dev/null || true", check=False)
            ok("시간 설정: " + datetime.datetime.now().strftime("%Y-%m-%d %H:%M:%S"))
        label = ("현장 NTP " + ", ".join(servers)) if servers else "이 서버의 현재 시간 (local stratum 10)"
    lines = ["server %s iburst" % x for x in servers] + [
        "# serve this clock to the cluster nodes even when no upstream NTP is reachable",
        "local stratum 10", "allow all"]
    text = open(conf).read()
    block = CHRONY_BEGIN + "\n" + "\n".join(lines) + "\n" + CHRONY_END + "\n"
    m = re.search(re.escape(CHRONY_BEGIN) + r".*?" + re.escape(CHRONY_END) + r"\n?", text, re.S)
    bak = os.path.join(ctx.p.conf_repo, "chrony.conf.orig")
    if not os.path.exists(bak):
        shutil.copy(conf, bak)
    open(conf, "w").write((text[:m.start()] + block + text[m.end():]) if m else text.rstrip("\n") + "\n" + block)
    svc = "chrony" if conf.startswith("/etc/chrony/") else "chronyd"
    if shutil.which("systemctl"):
        sh(["systemctl", "enable", svc], check=False, capture=True)
        sh(["systemctl", "restart", svc], check=False, capture=True)
    ctx.state["ntp"] = {"configured": True, "mode_label": label, "servers": servers, "conf": conf}
    ctx.save()
    ok("Deploy Node NTP 서버: %s · UDP 123 · 기준 %s" % (ctx.bastion or "이 서버", label))


def open_firewall(ctx):
    ports = [p for p in (ctx.ep.get("files_port"), ctx.ep.get("registry_port")) if p]
    if not ports:
        return
    if quiet_out(["systemctl", "is-active", "firewalld"]) == "active":
        if yes("firewalld에 포트 %s/tcp를 개방할까요?" % ",".join(map(str, ports)), True):
            for p in ports:
                sh(["firewall-cmd", "--permanent", "--add-port=%d/tcp" % p], capture=True, check=False)
            if (ctx.state.get("ntp") or {}).get("configured"):
                sh(["firewall-cmd", "--permanent", "--add-service=ntp"], capture=True, check=False)
            sh(["firewall-cmd", "--reload"], capture=True, check=False)
            ok("firewalld 포트 개방: " + ", ".join(map(str, ports)))
    elif "Status: active" in quiet_out(["ufw", "status"]):
        if yes("ufw에 포트 %s/tcp를 허용할까요?" % ",".join(map(str, ports)), True):
            for p in ports:
                sh(["ufw", "allow", "%d/tcp" % p], capture=True, check=False)
            if (ctx.state.get("ntp") or {}).get("configured"):
                sh(["ufw", "allow", "123/udp"], capture=True, check=False)
    else:
        warn("방화벽 장비가 있다면: 모든 노드 → %s TCP %s%s 허용 필요" % (ctx.bastion, ", ".join(map(str, ports)),
             " · UDP 123(NTP)" if (ctx.state.get("ntp") or {}).get("configured") else ""))


def cmd_repo(ctx):
    title("3. Deploy Node 구성 (%s)" % ctx.p.base)
    install_layout(ctx)
    if BUNDLE["mode"] != "airgap":
        ok("Online 모드: 저장소·레지스트리 구성 생략")
        return
    if ctx.state.get("inherited_from"):
        ok("이 Deploy Node는 이전 번들(%s)로 구성되어 있습니다 — 기존 저장소·레지스트리·로컬 저장소 설정을 이어서 사용합니다"
           % ctx.state["inherited_from"])
    ask_bastion(ctx, force=not ctx.bastion or not (ctx.ep.get("repo_mode") or ctx.ep.get("registry_mode")))
    ensure_hosts_entry(ctx)
    setup_local_repo(ctx)
    title("3-2. 컨테이너 런타임")
    detect_runtime(ctx)
    ok("컨테이너 런타임: %s (%s)" % (ctx.rt, "기존" if not ctx.state.get("local_repo") or ctx.rt == "docker" else "사용"))
    extract_assets(ctx)
    setup_repository(ctx)
    setup_registry(ctx)
    push_images(ctx)
    title("3-5. Kubespray · kubectl")
    for c in BUNDLE["clusters"][:1]:
        ensure_kubespray(ctx, c)
    install_kubectl(ctx)
    setup_time_server(ctx)
    open_firewall(ctx)
    ctx.mark(None, "repo")
    ok("Deploy Node 구성 완료 · 저장소 %s · 레지스트리 %s" % (ctx.files_base(), ctx.registry_ref()))


HOSTS_BEGIN, HOSTS_END = "# BEGIN PLAYCE KUBE (managed by playce_installer)", "# END PLAYCE KUBE"


def deploy_node_names():
    fq = socket.gethostname()
    return [x for x in dict.fromkeys([fq, fq.split(".")[0]]) if x]


HOSTS_FILE = os.environ.get("PLAYCE_HOSTS_FILE") or "/etc/hosts"


def ensure_hosts_entry(ctx, path=None):
    """/etc/hosts on the Deploy Node: its own hostname → Bastion IP (sudo/ssh/podman warn or fail when the
    hostname does not resolve) plus every cluster node entered so far (ssh by name)."""
    path = path or HOSTS_FILE
    if not ctx.persist or (path == "/etc/hosts" and os.geteuid() != 0):
        return
    lines = []
    ip = ctx.bastion if ctx.bastion and valid_ip(ctx.bastion) is None else (local_ips() or [None])[0]
    if ip:
        lines.append("%s %s" % (ip, " ".join(deploy_node_names())))
    seen = set()
    for st in ctx.state.get("clusters", {}).values():
        for n in st.get("nodes", []):
            if n.get("name") and n.get("ip") and n["name"] not in seen and n["name"] not in deploy_node_names():
                seen.add(n["name"])
                lines.append("%s %s" % (n["ip"], n["name"]))
    try:
        text = open(path).read()
    except IOError:
        text = ""
    block = HOSTS_BEGIN + "\n" + "\n".join(lines) + "\n" + HOSTS_END + "\n"
    m = re.search(re.escape(HOSTS_BEGIN) + r".*?" + re.escape(HOSTS_END) + r"\n?", text, re.S)
    new = (text[:m.start()] + block + text[m.end():]) if m else (text.rstrip("\n") + "\n" + block if text else block)
    if new == text:
        return
    try:
        if not os.path.exists(path + ".playce.bak") and text:
            shutil.copy(path, path + ".playce.bak")
        with open(path, "w") as f:      # in place: /etc/hosts may be a bind mount
            f.write(new)
    except (IOError, OSError) as e:
        warn("/etc/hosts 갱신 실패 (%s) — Deploy Node hostname(%s)을 직접 등록하세요" % (e, deploy_node_names()[0]))
        return
    ok("/etc/hosts: Deploy Node %s → %s%s" % (deploy_node_names()[0], ip or "?", (" · 노드 %d대" % len(seen)) if seen else ""))


def local_ips():
    out = sh("hostname -I 2>/dev/null || true", capture=True, check=False).split()
    return [i for i in out if not i.startswith("127.") and ":" not in i] or out


def ask_bastion(ctx, force=False):
    """Bastion address the nodes use for the file repo and registry. Asked on site when the bundle left it blank."""
    if BUNDLE["mode"] != "airgap" or (ctx.bastion and not force):
        return ctx.bastion
    ips = local_ips()
    print("  이 서버의 IP: " + (", ".join(ips) or "확인 불가"))
    print("  노드들은 Deploy Node의 이 주소로 파일 저장소와 레지스트리에 접속합니다 (기존 저장소/레지스트리를 쓰면 그 주소).")
    if not BUNDLE["bastion"]["host"] and not ctx.bastion:
        warn("번들에 Bastion 주소가 없습니다 — 지금 입력하세요 (기본값: 감지된 IP)")
    default = ctx.bastion or (ips[0] if ips else None)
    host = ask("Deploy Node(Bastion) 주소 (노드에서 접근 가능한 IP/FQDN)", default, valid_host)
    if host != ctx.bastion:
        old = ctx.bastion
        if old:
            warn("Bastion 주소가 %s → %s 로 변경됩니다 (오프라인 설정에 반영)" % (old, host))
            if ctx.state.get("steps", {}).get("repo"):
                warn("이미 구성된 노드 저장소 설정은 '노드 준비'를 다시 실행해야 반영됩니다")
        ctx.state["bastion_host"] = host
        for k, mode in (("files_base", "repo_mode"), ("registry", "registry_mode")):   # local endpoints follow the Bastion
            v = ctx.ep.get(k)
            if v and old and ctx.ep.get(mode) != "external":
                ctx.ep[k] = v.replace(old, host)
        ctx.save()
    return host


def strip_registry(img):
    first = img.split("/", 1)[0]
    if "/" in img and ("." in first or ":" in first or first == "localhost"):
        return img.split("/", 1)[1]
    return img


def install_kubectl(ctx):
    vers = sorted({c["kube_version"] for c in BUNDLE["clusters"] if c.get("kube_version")},
                  key=lambda v: [int(x) for x in v.split(".")])
    if not vers:
        return
    v, arch = vers[-1], BUNDLE["clusters"][0]["arch"]
    src = os.path.join(ctx.p.repo_k8s, "dl.k8s.io", "release", "v" + v, "bin", "linux", arch, "kubectl")
    if not os.path.exists(src):
        warn("번들에서 kubectl을 찾지 못했습니다: " + src)
        return
    shutil.copy(src, "/usr/local/bin/kubectl")
    os.chmod("/usr/local/bin/kubectl", 0o755)
    ok("kubectl v%s 설치: /usr/local/bin/kubectl" % v)


# --------------------------------------------------------------------------- 3a. settings
def choose_clusters(ctx, arg):
    names = [c["name"] for c in BUNDLE["clusters"]]
    if arg:
        if arg == "all":
            return names
        cluster_def(arg)
        return [arg]
    if len(names) == 1:
        return names
    title("설치할 클러스터 선택")
    for i, n in enumerate(names, 1):
        st = ctx.state["clusters"][n]["steps"]
        print("  %d) %-20s %s" % (i, n, "설치됨" if st.get("deployed") else ""))
    v = ask("번호 (쉼표로 여러 개, all=전체)", "all")
    if v == "all":
        return names
    out = []
    for x in v.split(","):
        x = x.strip()
        if x.isdigit() and 1 <= int(x) <= len(names):
            out.append(names[int(x) - 1])
    return out or names


def role_label(roles):
    return ",".join(roles) if roles else "?"


def pick_roles(default=None):
    for i, r in enumerate(ROLE_CHOICES, 1):
        print("    %d) %s" % (i, role_label(r)))
    d = str(ROLE_CHOICES.index(default) + 1) if default in ROLE_CHOICES else "2"
    v = ask("역할 번호", d, lambda x: None if x.isdigit() and 1 <= int(x) <= len(ROLE_CHOICES) else "1~%d" % len(ROLE_CHOICES))
    return list(ROLE_CHOICES[int(v) - 1])


def other_cluster_ips(ctx, name):
    return set(n["ip"] for cn, cs in ctx.state["clusters"].items() if cn != name for n in cs["nodes"] if n.get("ip"))


def ask_node(ctx, name, st, idx, n, label):
    names = set(x["name"] for i, x in enumerate(st["nodes"]) if i != idx and x.get("name"))
    ips = set(x["ip"] for i, x in enumerate(st["nodes"]) if i != idx and x.get("ip")) | other_cluster_ips(ctx, name)

    def v_name(v):
        if not NAME_RE.match(v):
            return "소문자·숫자·하이픈만 (예: cp-01)"
        return "이미 사용 중인 이름입니다" if v in names else None

    def v_ip(v):
        e = valid_ip(v)
        return e or ("이미 사용 중인 IP입니다 (이 번들의 다른 노드)" if v in ips else None)
    n["name"] = ask(label + " 이름(hostname)", n.get("name") or suggest_name(st, n, names), v_name)
    n["ip"] = ask(label + " IP (SSH 접속 주소)", n.get("ip") or None, v_ip)


ROLE_PREFIX = {"control-plane": "cp", "worker": "wk", "infra": "infra", "network": "net"}


def suggest_name(st, n, taken):
    pre = ROLE_PREFIX.get((n.get("roles") or ["worker"])[0], "node")
    for i in range(1, 1000):
        cand = "%s-%02d" % (pre, i)
        if cand not in taken:
            return cand
    return None


def role_key(roles):
    return ",".join(roles or [])


def role_counts(nodes):
    out = {}
    for n in nodes:
        out[role_key(n.get("roles"))] = out.get(role_key(n.get("roles")), 0) + 1
    return out


def set_role_counts(st, counts):
    """Resize the node list per role (site may have more/fewer nodes than the design). Entered nodes are kept
    first; new ones are blank and asked next."""
    out = []
    for key, want in counts.items():
        have = [n for n in st["nodes"] if role_key(n.get("roles")) == key]
        have.sort(key=lambda n: 0 if (n.get("name") and n.get("ip")) else 1)
        out += have[:want]
        out += [{"name": "", "ip": "", "roles": key.split(",")} for _ in range(max(0, want - len(have)))]
    st["nodes"] = out


def ask_counts(ctx, name, st):
    c = cluster_def(name)
    d = c.get("design_node_counts") or {}
    cur = role_counts(st["nodes"])
    print("  설계 노드 수: control-plane %s · worker %s%s%s" % (d.get("control_plane", "?"), d.get("workers", "?"),
          (" · infra %s" % d["infra"]) if d.get("infra") else "", (" · network %s" % d["network"]) if d.get("network") else ""))
    print("  현재 목록: " + (", ".join("%s %d대" % (k, v) for k, v in cur.items()) or "없음"))
    keys = [role_key(r) for r in ROLE_CHOICES]
    keys = [k for k in keys if k in cur] + [k for k in keys if k not in cur and k in ("control-plane", "worker")]
    counts = {}
    for k in keys:
        v = ask("  %s 노드 수" % k, str(cur.get(k, 0)), lambda x: None if x.isdigit() and int(x) <= 500 else "0~500")
        counts[k] = int(v)
    if not any(int(v) for k, v in counts.items() if "control-plane" in k):
        bad("control-plane 노드가 최소 1대 필요합니다 — 1대로 설정합니다")
        counts["control-plane"] = 1
    set_role_counts(st, counts)
    ctx.save()


def node_warnings(ctx, name):
    st = ctx.state["clusters"][name]
    cps = [n for n in st["nodes"] if "control-plane" in n["roles"]]
    out = []
    if cps and len(cps) % 2 == 0:
        out.append("control-plane(etcd) %d대: etcd는 홀수(1·3·5) 권장 — 짝수면 장애 허용 수가 늘지 않습니다" % len(cps))
    return out


def node_errors(ctx, name):
    st = ctx.state["clusters"][name]
    errs, names, ips = [], set(), set()
    others = other_cluster_ips(ctx, name)
    for i, n in enumerate(st["nodes"], 1):
        if not n.get("name"):
            errs.append("%d번 노드 이름 미입력" % i)
        elif n["name"] in names:
            errs.append("노드 이름 중복: " + n["name"])
        if not n.get("ip"):
            errs.append("%d번 노드 IP 미입력" % i)
        elif valid_ip(n["ip"]):
            errs.append(valid_ip(n["ip"]))
        elif n["ip"] in ips or n["ip"] in others:
            errs.append("IP 중복: " + n["ip"])
        names.add(n.get("name"))
        ips.add(n.get("ip"))
    cps = [n for n in st["nodes"] if "control-plane" in n["roles"]]
    if not cps:
        errs.append("control-plane 노드가 최소 1대 필요합니다")
    if not USER_RE.match(st.get("ssh_user") or ""):
        errs.append("SSH 사용자 미입력" if not st.get("ssh_user") else "SSH 사용자 형식 오류: " + st["ssh_user"])
    return errs


def design_diff(c, st):
    d = c.get("design_node_counts") or {}
    want_cp = d.get("control_plane") or len([n for n in c["nodes"] if "control-plane" in n["roles"]])
    want_all = sum(d.values()) if d else len(c["nodes"])
    cp = len([n for n in st["nodes"] if "control-plane" in n["roles"]])
    if (cp, len(st["nodes"])) != (want_cp, want_all):
        return "설계(control-plane %d · 전체 %d대)와 다릅니다: control-plane %d · 전체 %d대 (현장 변경)" % (want_cp, want_all, cp, len(st["nodes"]))
    return None


def fill_missing(ctx, name):
    st = ctx.state["clusters"][name]
    missing = [i for i, n in enumerate(st["nodes"]) if not n.get("name") or not n.get("ip")]
    if missing and not ASSUME_YES:
        print("\n  " + B + "노드 수량" + X + " — 현장 노드 수가 설계와 다르면 여기서 바꿀 수 있습니다 (나중에 a/d/n 으로도 변경 가능)")
        if yes("역할별 노드 수를 변경할까요? (현재 %s)" % ", ".join("%s %d대" % kv for kv in role_counts(st["nodes"]).items()), False):
            ask_counts(ctx, name, st)
    missing = [i for i, n in enumerate(st["nodes"]) if not n.get("name") or not n.get("ip")]
    fill_missing_nodes(ctx, name, st, missing)
    if not st.get("ssh_user"):
        print("\n  " + B + "SSH 계정 입력" + X + " — 모든 노드에 같은 사용자로 접속합니다 (root 또는 비밀번호 없는/있는 sudo 사용자)")
        st["ssh_user"] = ask("SSH 사용자", None, lambda v: None if USER_RE.match(v) else "소문자로 시작하는 사용자 이름")
        ctx.save()


def fill_missing_nodes(ctx, name, st, missing=None):
    if missing is None:
        missing = [i for i, n in enumerate(st["nodes"]) if not n.get("name") or not n.get("ip")]
    if missing:
        print("\n  " + B + "노드 정보 입력" + X + " — 번들에 비어 있는 %d대의 이름·IP를 입력합니다" % len(missing))
        for i in missing:
            n = st["nodes"][i]
            ask_node(ctx, name, st, i, n, "  [%d/%d] %s" % (i + 1, len(st["nodes"]), role_label(n["roles"])))
            ctx.save()


def ensure_key(st):
    key = os.path.expanduser(st["ssh_key"])
    if os.path.isfile(key):
        return
    warn("SSH 개인키가 없습니다: " + key)
    print("    1) 새 키 생성 (ed25519) — 다음 단계에서 노드 비밀번호로 자동 등록할 수 있습니다")
    print("    2) 다른 키 파일 경로 입력")
    if ask("선택", "1", lambda v: None if v in ("1", "2") else "1 또는 2") == "1":
        key = os.path.expanduser("~/.ssh/id_ed25519")
        if not os.path.exists(key):
            if not os.path.isdir(os.path.dirname(key)):
                os.makedirs(os.path.dirname(key), 0o700)
            sh(["ssh-keygen", "-q", "-t", "ed25519", "-N", "", "-f", key])
        st["ssh_key"] = key
    else:
        st["ssh_key"] = ask("SSH 개인키 경로", None, lambda v: None if os.path.isfile(os.path.expanduser(v)) else "파일이 없습니다")


def review_settings(ctx, name):
    c, st = cluster_def(name), ctx.state["clusters"][name]
    title("3a. [%s] 설정 입력·확인" % name)
    print("  Kubespray %s · Kubernetes %s · %s · CNI %s · OS %s · 설치방식 %s"
          % (c["engine_release"], c.get("kube_version") or "기본", c["arch"], c.get("cni"), c.get("os_key"), BUNDLE["mode"]))
    if c.get("api_endpoint"):
        print("  외부 API 주소: " + c["api_endpoint"])
    if BUNDLE["mode"] == "airgap":
        print("  Bastion: " + (ctx.bastion or "(미입력)"))
    fill_missing(ctx, name)
    ensure_key(st)
    ctx.save()
    while True:
        print("")
        table([[i + 1, n.get("name") or "-", n.get("ip") or "-", role_label(n["roles"])] for i, n in enumerate(st["nodes"])],
              ["#", "노드", "IP", "역할"])
        print("  SSH: %s@<IP>  키 %s%s" % (st["ssh_user"] or "?", st["ssh_key"],
                                         "  · sudo 비밀번호 사용" if st.get("become_password") else ""))
        diff = design_diff(c, st)
        if diff:
            warn(diff)
        for w in node_warnings(ctx, name):
            warn(w)
        errs = node_errors(ctx, name)
        for e in errs:
            bad(e)
        print("  [Enter] 진행   [번호] 노드 수정   a 노드 추가   d 노드 삭제   n 역할별 노드 수   u SSH 사용자   k SSH 키" +
              ("   b Bastion 주소" if BUNDLE["mode"] == "airgap" else ""))
        if ASSUME_YES and errs:
            raise Abort("입력되지 않았거나 잘못된 설정이 있습니다 (--yes로는 진행 불가): " + "; ".join(errs))
        v = ask("선택", "")
        if v == "":
            if errs:
                bad("위 항목을 먼저 해결하세요")
                continue
            break
        if v.isdigit() and 1 <= int(v) <= len(st["nodes"]):
            i = int(v) - 1
            n = st["nodes"][i]
            ask_node(ctx, name, st, i, n, "  %d번 노드" % (i + 1))
            if yes("역할을 변경할까요? (현재 %s)" % role_label(n["roles"]), False):
                n["roles"] = pick_roles(n["roles"])
        elif v == "a":
            n = {"name": "", "ip": "", "roles": pick_roles(["worker"])}
            ask_node(ctx, name, st, len(st["nodes"]), n, "  새 노드")
            st["nodes"].append(n)
        elif v == "d":
            i = ask("삭제할 노드 번호", None, lambda x: None if x.isdigit() and 1 <= int(x) <= len(st["nodes"]) else "번호 확인")
            n = st["nodes"][int(i) - 1]
            if yes("%s(%s)를 목록에서 삭제할까요?" % (n.get("name") or "-", n.get("ip") or "-"), False):
                st["nodes"].pop(int(i) - 1)
        elif v == "n":
            ask_counts(ctx, name, st)
            fill_missing_nodes(ctx, name, st)
        elif v == "u":
            st["ssh_user"] = ask("SSH 사용자", st["ssh_user"] or None, lambda x: None if USER_RE.match(x) else "소문자로 시작하는 사용자 이름")
        elif v == "k":
            st["ssh_key"] = ask("SSH 개인키 경로 (없는 경로면 새 키 생성 제안)", st["ssh_key"])
            ensure_key(st)
        elif v == "b" and BUNDLE["mode"] == "airgap":
            ask_bastion(ctx, force=True)
        ctx.save()
    if diff:
        ctx.state["clusters"][name]["site_changed_topology"] = diff
    ctx.save()
    ensure_hosts_entry(ctx)


def require_settings(ctx, name):
    """Steps run on their own (prepare/deploy) still need complete site values."""
    ask_bastion(ctx)
    if node_errors(ctx, name) or not os.path.isfile(os.path.expanduser(ctx.state["clusters"][name]["ssh_key"])):
        warn("[%s] 설정이 완료되지 않아 입력 단계로 이동합니다" % name)
        review_settings(ctx, name)


# --------------------------------------------------------------------------- 3b. checks
PROBE = ("sudo -n true 2>/dev/null && echo SUDO=ok || echo SUDO=fail; . /etc/os-release; echo OS=$ID-$VERSION_ID; "
         "echo HOST=$(hostname); echo CPU=$(nproc); echo MEM=$(awk '/MemTotal/{print int($2/1024)}' /proc/meminfo); "
         "echo DISK=$(df -Pm / | awk 'NR==2{print $4}'); echo TIME=$(date +%s); "
         "echo PY=$(command -v python3 >/dev/null && echo ok || echo none); "
         "echo SWAP=$(awk 'NR>1' /proc/swaps | wc -l); "
         "echo REPO=$(curl -s -o /dev/null -m 5 -w '%{http_code}' REPOURL/healthz 2>/dev/null || echo 000); "
         "echo REG=$(curl -sk -o /dev/null -m 5 -w '%{http_code}' REGURL/v2/ 2>/dev/null || echo 000)")


def ssh_base(st):
    return ["ssh", "-o", "BatchMode=yes", "-o", "ConnectTimeout=8", "-o", "StrictHostKeyChecking=accept-new",
            "-i", os.path.expanduser(st["ssh_key"])]


def probe_node(ctx, name, st, n):
    r = {"ping": False, "port22": False, "ssh": False}
    r["ping"] = subprocess.call(["ping", "-c", "1", "-W", "2", n["ip"]], stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL) == 0
    try:
        socket.create_connection((n["ip"], 22), timeout=4).close()
        r["port22"] = True
    except (socket.error, socket.timeout):
        pass
    if not r["port22"]:
        return r
    cmd = PROBE.replace("REPOURL", ctx.files_base()).replace("REGURL", ctx.registry_url())
    p = subprocess.Popen(ssh_base(st) + ["%s@%s" % (st["ssh_user"], n["ip"]), cmd], stdout=subprocess.PIPE,
                         stderr=subprocess.PIPE, universal_newlines=True)
    try:
        out, _ = p.communicate(timeout=30)
    except subprocess.TimeoutExpired:
        p.kill()
        return r
    if p.returncode != 0:
        return r
    r["ssh"] = True
    for line in out.splitlines():
        if "=" in line:
            k, v = line.split("=", 1)
            r[k.lower()] = v
    bp = ctx.secrets.get(name, {}).get("become")
    if r.get("sudo") != "ok" and bp:
        q = subprocess.Popen(ssh_base(st) + ["%s@%s" % (st["ssh_user"], n["ip"]), "sudo -S -p '' true"],
                             stdin=subprocess.PIPE, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, universal_newlines=True)
        try:
            q.communicate(bp + "\n", timeout=20)
            r["sudo"] = "password" if q.returncode == 0 else "badpass"
        except subprocess.TimeoutExpired:
            q.kill()
    return r


def copy_key_with_password(ctx, st, ip, password):
    """Install the public key using the node password (OpenSSH SSH_ASKPASS; no sshpass needed offline)."""
    d = tempfile.mkdtemp(prefix=".askpass-", dir=ctx.work)
    helper = os.path.join(d, "askpass.sh")
    try:
        with open(helper, "w") as f:
            f.write('#!/bin/sh\nprintf \'%s\\n\' "$PLAYCE_ASKPASS"\n')   # no secret in the file itself
        os.chmod(helper, 0o700)
        env = dict(os.environ, SSH_ASKPASS=helper, SSH_ASKPASS_REQUIRE="force",
                   DISPLAY=os.environ.get("DISPLAY") or ":0", PLAYCE_ASKPASS=password)
        cmd = ["ssh-copy-id", "-i", os.path.expanduser(st["ssh_key"]) + ".pub",
               "-o", "StrictHostKeyChecking=accept-new", "-o", "ConnectTimeout=8", "-o", "NumberOfPasswordPrompts=1",
               "%s@%s" % (st["ssh_user"], ip)]
        p = subprocess.Popen(cmd, env=env, stdin=subprocess.DEVNULL, stdout=subprocess.PIPE, stderr=subprocess.STDOUT,
                             universal_newlines=True, preexec_fn=os.setsid)
        try:
            p.communicate(timeout=60)
        except subprocess.TimeoutExpired:
            p.kill()
            return False
        return p.returncode == 0
    finally:
        shutil.rmtree(d, ignore_errors=True)


def cmd_check(ctx, name):
    c, st = cluster_def(name), ctx.state["clusters"][name]
    while True:
        title("3b. [%s] IP·접속 사전 테스트" % name)
        rows, fails, now = [], [], int(time.time())
        for n in st["nodes"]:
            r = probe_node(ctx, name, st, n)
            issues = []
            if not r["port22"]:
                issues.append("SSH 포트 닫힘" + ("" if r["ping"] else "/ping 실패"))
            elif not r["ssh"]:
                issues.append("SSH 키 인증 실패")
            else:
                if r.get("sudo") == "badpass":
                    issues.append("sudo 비밀번호 불일치")
                elif r.get("sudo") not in ("ok", "password"):
                    issues.append("sudo 불가 (비밀번호 필요)")
                if r.get("py") != "ok":
                    issues.append("python3 없음")
                if c.get("os_key") and r.get("os") and local_key(r["os"]) != c["os_key"]:
                    issues.append("OS %s ≠ 설계 %s" % (r["os"], c["os_key"]))
                try:
                    if abs(int(r.get("time", now)) - now) > 30:
                        issues.append("시간차 %ss" % (int(r["time"]) - now))
                    if int(r.get("disk", 0)) < 20480:
                        issues.append("/ 여유 %sMiB < 20GiB" % r.get("disk"))
                    if int(r.get("mem", 0)) < 3800:
                        issues.append("메모리 %sMiB" % r.get("mem"))
                except ValueError:
                    pass
                if BUNDLE["mode"] == "airgap" and ctx.state.get("steps", {}).get("repo"):
                    if r.get("repo") != "200":
                        issues.append("저장소 접근 불가(%s)" % ctx.files_base())
                    if r.get("reg") not in ("200", "401"):
                        issues.append("레지스트리 접근 불가(%s)" % ctx.registry_hostport())
            rows.append([n["name"], n["ip"], "✔" if r["ping"] else "✖",
                         ("✔" if r.get("sudo") == "ok" else "✔ (sudo pw)" if r.get("sudo") == "password" else "✔") if r["ssh"] else "✖",
                         r.get("os", "-"), "%s/%sM" % (r.get("cpu", "-"), r.get("mem", "-")),
                         (G + "OK" + X) if not issues else (R + "; ".join(issues) + X)])
            if issues:
                fails.append((n, issues, r))
        table(rows, ["노드", "IP", "ping", "SSH", "OS", "CPU/MEM", "결과"])
        if not fails:
            ok("모든 노드 사전 테스트 통과")
            ctx.mark(name, "checked")
            return True
        nokey = [n for n, _, r in fails if r["port22"] and not r["ssh"]]
        if nokey and not ASSUME_YES:
            print("\n  SSH 키가 등록되지 않은 노드: " + ", ".join(n["name"] for n in nokey))
            print("  노드의 %s 계정 비밀번호로 키(%s.pub)를 자동 등록할 수 있습니다. 비밀번호는 저장되지 않습니다."
                  % (st["ssh_user"], os.path.expanduser(st["ssh_key"])))
            if yes("노드 비밀번호로 SSH 키를 등록할까요?", True):
                pw = secret("%s 비밀번호 (모든 노드 공통, 다르면 노드별로 다시 묻습니다)" % st["ssh_user"])
                for n in nokey:
                    if copy_key_with_password(ctx, st, n["ip"], pw):
                        ok("%s: 키 등록 완료" % n["name"])
                        continue
                    warn("%s: 공통 비밀번호로 실패" % n["name"])
                    if yes("%s 노드 비밀번호를 직접 입력할까요? (ssh-copy-id 대화형)" % n["name"], True):
                        subprocess.call(["ssh-copy-id", "-o", "StrictHostKeyChecking=accept-new", "-i",
                                         os.path.expanduser(st["ssh_key"]) + ".pub", "%s@%s" % (st["ssh_user"], n["ip"])])
                pw = None
                continue   # re-test right away
        needs_sudo = [n for n, iss, r in fails if r["ssh"] and r.get("sudo") not in ("ok", "password")]
        if needs_sudo and not ASSUME_YES:
            print("\n  sudo에 비밀번호가 필요한 노드: " + ", ".join(n["name"] for n in needs_sudo))
            if yes("sudo 비밀번호를 입력할까요? (메모리에서만 사용, 설치 중 Ansible에 임시 전달)", True):
                ctx.secrets.setdefault(name, {})["become"] = secret("%s sudo 비밀번호" % st["ssh_user"])
                st["become_password"] = True
                ctx.save()
                continue
        print("")
        v = ask("r=다시 테스트, e=설정 수정, s=경고 무시하고 진행, q=중단", "r")
        if v == "e":
            review_settings(ctx, name)
        elif v == "s":
            if any(not r["ssh"] for _, _, r in fails):
                bad("SSH 접속이 안 되는 노드가 있어 진행할 수 없습니다")
                continue
            warn("경고를 무시하고 진행합니다")
            ctx.mark(name, "checked")
            return True
        elif v == "q":
            raise Abort("사용자 중단")


def local_key(os_str):
    i, _, v = os_str.partition("-")
    if i == "ubuntu":
        return "ubuntu-" + v
    if i in ("rocky", "rhel", "almalinux", "centos", "ol"):
        return "el" + v.split(".")[0]
    return os_str


# --------------------------------------------------------------------------- inventory rendering
def render_inventory(ctx, name):
    """/playcecloud/kubespray/inventory/<name>: bundle group_vars with site endpoints + hosts.yaml from site values."""
    st = ctx.state["clusters"][name]
    inv = ctx.inv_dir(name)
    src = bpath(os.path.join("clusters", name, "inventory"))
    for root, _, files in os.walk(os.path.join(src, "group_vars")):
        for f in files:
            text = substitute_tokens(ctx, open(os.path.join(root, f)).read())
            dst = os.path.join(inv, os.path.relpath(root, src), f)
            if not os.path.isdir(os.path.dirname(dst)):
                os.makedirs(os.path.dirname(dst))
            open(dst, "w").write(text)
    hosts, cp, wk = {}, [], []
    for n in st["nodes"]:
        h = {"ansible_host": n["ip"], "ip": n["ip"], "access_ip": n["ip"]}
        extra = [r for r in n["roles"] if r in ("infra", "network")]
        if extra:
            h["node_labels"] = dict(("node-role.kubernetes.io/" + r, "") for r in extra)
        hosts[n["name"]] = h
        if "control-plane" in n["roles"]:
            cp.append(n["name"])
        if set(n["roles"]) & {"worker", "infra", "network"}:
            wk.append(n["name"])
    wk = wk or list(cp)
    doc = {"all": {"vars": {"ansible_user": st["ssh_user"], "ansible_become": True},
                   "hosts": hosts,
                   "children": {"kube_control_plane": {"hosts": dict((h, None) for h in cp)},
                                "etcd": {"hosts": dict((h, None) for h in cp)},
                                "kube_node": {"hosts": dict((h, None) for h in wk)},
                                "k8s_cluster": {"children": {"kube_control_plane": None, "kube_node": None}},
                                "calico_rr": {"hosts": {}}}}}
    with open(os.path.join(inv, "hosts.yaml"), "w") as f:
        f.write("# Rendered by playce_installer on %s (JSON is valid YAML)\n" % datetime.datetime.now().isoformat())
        json.dump(doc, f, indent=2)
    return inv


def runner(ctx, name, playbook_args, log_name, extra_mounts=()):
    """Run ansible-playbook in the bundled Kubespray runner image against /playcecloud/kubespray."""
    c, st = cluster_def(name), ctx.state["clusters"][name]
    detect_runtime(ctx)
    s = asset_set(c)
    img = c["runner_image"]
    if BUNDLE["mode"] == "airgap":
        loaded = ctx.state.setdefault("runner_loaded", [])
        if img not in loaded or not image_exists(ctx, local_image(ctx, img)):
            rt(ctx, ["load", "-i", bpath(s["files"]["runner-image"])], capture=True)
            if img not in loaded:
                loaded.append(img)
            ctx.save()
    else:
        rt(ctx, ["pull", img])
    ks = ensure_kubespray(ctx, c)
    inv = render_inventory(ctx, name)
    secret_dir = None
    if st.get("become_password"):
        bp = ctx.secrets.setdefault(name, {}).get("become") or secret("%s sudo 비밀번호" % st["ssh_user"])
        ctx.secrets[name]["become"] = bp
        secret_dir = tempfile.mkdtemp(prefix=".secret-", dir=ctx.work)   # 0700
        fd = os.open(os.path.join(secret_dir, "become.json"), os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
        with os.fdopen(fd, "w") as f:
            json.dump({"ansible_become_password": bp}, f)
        playbook_args = ["-e", "@/playce-secret/become.json"] + list(playbook_args)
        extra_mounts = list(extra_mounts) + [secret_dir + ":/playce-secret:ro"]
    known = os.path.expanduser("~/.ssh/known_hosts")
    args = [ctx.rt, "run", "--rm", "--network", "host", "--security-opt", "label=disable", "-w", "/kubespray"]
    # air-gap: the extracted release at /playcecloud/kubespray is what runs; online: the image's own copy + our inventory
    args += ["-v", ks + ":/kubespray"] if ks else ["-v", inv + ":/kubespray/inventory/" + name]
    args += ["-v", os.path.expanduser(st["ssh_key"]) + ":/root/.ssh/id_rsa:ro", "-e", "ANSIBLE_FORCE_COLOR=1"]
    if os.path.exists(known):
        args += ["-v", known + ":/root/.ssh/known_hosts:ro"]
    else:
        args += ["-e", "ANSIBLE_HOST_KEY_CHECKING=False"]
    for m in extra_mounts:
        args += ["-v", m]
    if sys.stdin.isatty():
        args.append("-t")
    args += [local_image(ctx, img), "ansible-playbook", "-i", "inventory/%s/hosts.yaml" % name, "--private-key", "/root/.ssh/id_rsa",
             "--become"] + list(playbook_args)
    try:
        sh(args, log=ctx.logfile(name + "-" + log_name))
    finally:
        if secret_dir:
            shutil.rmtree(secret_dir, ignore_errors=True)


# --------------------------------------------------------------------------- 3c. prepare
def repo_index(path, fmt):
    """Package names actually present in a local repository (deb Packages / rpm repodata primary)."""
    try:
        if fmt == "deb":
            return set(re.findall(r"^Package: (\S+)", open(os.path.join(path, "Packages"), errors="replace").read(), re.M))
        import gzip
        repomd = open(os.path.join(path, "repodata", "repomd.xml")).read()
        m = re.search(r'<data type="primary">.*?<location href="([^"]+)"', repomd, re.S)
        if not m or not m.group(1).endswith(".gz"):
            return None
        with gzip.open(os.path.join(path, m.group(1))) as f:
            return set(re.findall(r"<name>([^<]+)</name>", f.read().decode(errors="replace")))
    except (IOError, OSError):
        return None


def indexed_packages(ctx, repo):
    """Node packages that exist in the bundle's OS repository (names missing from the index would fail apt/dnf)."""
    path = extract_os_repo(ctx, repo)
    names = repo_index(path, repo["format"])
    pk = list(repo.get("packages") or [])
    if names is None:
        return pk
    missing = [p for p in pk if p not in names]
    if missing:
        warn("로컬 저장소에 없는 패키지는 건너뜁니다: " + " ".join(missing))
    return [p for p in pk if p in names]



def cmd_prepare(ctx, name):
    c, st = cluster_def(name), ctx.state["clusters"][name]
    require_settings(ctx, name)
    title("3c. [%s] 노드 준비: 저장소·패키지·튜닝" % name)
    repo = next((r for r in BUNDLE["os_repos"] if r["key"] == c.get("os_key")), None)
    if BUNDLE["mode"] == "airgap" and not repo:
        raise Abort("이 클러스터 OS(%s)용 오프라인 OS 저장소가 번들에 없습니다" % c.get("os_key"))
    opts = {
        "playce_mode": BUNDLE["mode"],
        "playce_repo_url": "%s/os/%s" % (ctx.files_base(), c.get("os_key")) if repo else "",
        "playce_repo_format": repo["format"] if repo else "",
        "playce_packages": indexed_packages(ctx, repo) if repo else [],
        "playce_set_hostname": True, "playce_manage_hosts": True, "playce_disable_firewall": True,
        "playce_selinux_permissive": True, "playce_ntp_servers": [], "playce_pin_packages": True,
        # charts Kubespray would fetch online (cilium-cli --chart-directory), unpacked on control planes
        "playce_charts": [{"url": "%s/helm-chart/%s" % (ctx.files_base(), ch["file"]), "name": ch["name"],
                           "dir": "/opt/playce/charts/%s-%s" % (ch["name"], ch["version"])}
                          for ch in ((asset_set(c) or {}).get("charts") or [])] if BUNDLE["mode"] == "airgap" else [],
    }
    print("  기본 작업: OS 저장소를 Bastion으로 전환(기존 설정은 /etc/playce-backup 에 보관), 필수 패키지 설치,")
    print("            swap 해제, 커널 모듈(overlay, br_netfilter, ip_vs…), sysctl·limits 튜닝")
    opts["playce_set_hostname"] = yes("노드 hostname을 인벤토리 이름으로 설정할까요?", True)
    opts["playce_manage_hosts"] = yes("/etc/hosts 에 클러스터 노드를 등록할까요?", True)
    opts["playce_disable_firewall"] = yes("firewalld/ufw를 비활성화할까요? (Kubernetes 포트 차단 방지)", True)
    opts["playce_selinux_permissive"] = yes("SELinux를 permissive로 설정할까요? (RHEL 계열)", True)
    opts["playce_pin_packages"] = yes("설치한 패키지 버전을 고정할까요? (업그레이드 방지: apt-mark hold / dnf versionlock)", True)
    opts["playce_ntp_servers"] = ask_node_ntp(ctx)
    opts["playce_deploy_node"] = deploy_node_hostvars(ctx)
    vars_path = os.path.join(ctx.work, "vars", name, "prepare-vars.json")
    if not os.path.isdir(os.path.dirname(vars_path)):
        os.makedirs(os.path.dirname(vars_path))
    json.dump(opts, open(vars_path, "w"), indent=2)
    books = ctx.p.playbooks if os.path.exists(os.path.join(ctx.p.playbooks, "prepare.yml")) else bpath("installer/playbooks")
    runner(ctx, name, ["/playce/prepare.yml", "-e", "@/playce-vars/prepare-vars.json"], "prepare",
           extra_mounts=[books + ":/playce:ro", os.path.dirname(vars_path) + ":/playce-vars:ro"])
    ctx.mark(name, "prepared")
    ok("노드 준비 완료")


def deploy_node_hostvars(ctx):
    ip = ctx.bastion if ctx.bastion and valid_ip(ctx.bastion) is None else ""
    return {"ip": ip, "names": deploy_node_names()}


def ask_node_ntp(ctx):
    """Nodes sync time from the Deploy Node by default (it serves its own clock when no NTP server is reachable)."""
    prev = ctx.state.get("node_ntp")
    default = "-" if prev == [] else ",".join(prev) if prev else (ctx.bastion or "-")
    v = ask("노드 NTP 서버 (쉼표 구분 · 기본 Deploy Node · '-' = 변경 안 함)", default)
    servers = [] if v.strip() == "-" else [x.strip() for x in v.split(",") if x.strip()]
    ctx.state["node_ntp"] = servers
    ctx.save()
    return servers


def cmd_ntp(ctx, name, servers=None):
    """(Re)apply node NTP → Deploy Node and show each node's sources."""
    require_settings(ctx, name)
    title("[%s] 노드 NTP → Deploy Node" % name)
    if servers is None:
        servers = ctx.state.get("node_ntp")
        if servers is None:
            servers = ask_node_ntp(ctx)
    if not servers:
        ok("노드 NTP 설정 변경 안 함")
        return
    vars_path = os.path.join(ctx.work, "vars", name, "ntp-vars.json")
    if not os.path.isdir(os.path.dirname(vars_path)):
        os.makedirs(os.path.dirname(vars_path))
    json.dump({"playce_ntp_servers": servers}, open(vars_path, "w"), indent=2)
    books = ctx.p.playbooks if os.path.exists(os.path.join(ctx.p.playbooks, "ntp.yml")) else bpath("installer/playbooks")
    try:
        runner(ctx, name, ["/playce/ntp.yml", "-e", "@/playce-vars/ntp-vars.json"], "ntp",
               extra_mounts=[books + ":/playce:ro", os.path.dirname(vars_path) + ":/playce-vars:ro"])
        ctx.mark(name, "ntp", ",".join(servers))
        ok("모든 노드 NTP → %s" % ", ".join(servers))
    except RuntimeError as e:
        warn("노드 NTP 설정 실패 (클러스터 설치는 완료됨): %s — 'install.sh ntp %s' 로 다시 실행" % (e, name))


# --------------------------------------------------------------------------- 3d. deploy
def cmd_deploy(ctx, name):
    c, st = cluster_def(name), ctx.state["clusters"][name]
    require_settings(ctx, name)
    title("3d. [%s] Kubernetes 클러스터 설치 (Kubespray %s)" % (name, c["engine_release"]))
    if not st["steps"].get("checked"):
        warn("사전 테스트를 먼저 실행하는 것을 권장합니다")
    if not st["steps"].get("prepared"):
        warn("노드 준비 단계가 완료되지 않았습니다")
    table([[n["name"], n["ip"], ",".join(n["roles"])] for n in st["nodes"]], ["노드", "IP", "역할"])
    confirm_word(name, "위 노드에 Kubernetes를 설치합니다 (컨테이너 런타임·kubelet·etcd 설치, 커널/네트워크 설정 변경).")
    t0 = time.time()
    runner(ctx, name, ["cluster.yml"], "deploy")
    ctx.mark(name, "deployed", datetime.datetime.now().isoformat())
    ok("설치 완료 (%d분)" % ((time.time() - t0) // 60))
    cmd_ntp(ctx, name)
    cmd_kubeconfig(ctx, name)


# --------------------------------------------------------------------------- 3e. kubeconfig
def kube_json(path):
    out = sh(["kubectl", "--kubeconfig", path, "config", "view", "--raw", "-o", "json"], capture=True)
    return json.loads(out)


def cmd_kubeconfig(ctx, name):
    title("3e. [%s] kubeconfig 병합 (context = %s)" % (name, name))
    src = os.path.join(ctx.inv_dir(name), "artifacts", "admin.conf")
    if not os.path.exists(src):
        raise Abort("admin.conf가 없습니다: " + src + " (설치가 완료되었는지 확인)")
    if not shutil.which("kubectl"):
        install_kubectl(ctx)
    k = kube_json(src)
    cl, us, cx = k["clusters"][0], k["users"][0], k["contexts"][0]
    cl["name"], us["name"] = name, name + "-admin"
    cx["name"] = name
    cx["context"]["cluster"], cx["context"]["user"] = name, name + "-admin"
    targets = [os.path.expanduser("~")]
    sudo_user = os.environ.get("SUDO_USER")
    if sudo_user and sudo_user != "root":
        home = os.path.expanduser("~" + sudo_user)
        if os.path.isdir(home) and yes("%s 사용자의 ~/.kube/config 에도 등록할까요?" % sudo_user, True):
            targets.append(home)
    for home in targets:
        kdir = os.path.join(home, ".kube")
        kcfg = os.path.join(kdir, "config")
        if not os.path.isdir(kdir):
            os.makedirs(kdir, 0o700)
        if os.path.exists(kcfg):
            shutil.copy(kcfg, kcfg + ".bak-" + datetime.datetime.now().strftime("%Y%m%d%H%M%S"))
            cur = kube_json(kcfg)
        else:
            cur = {"apiVersion": "v1", "kind": "Config", "clusters": [], "users": [], "contexts": [], "preferences": {}}
        for key, item in (("clusters", cl), ("users", us), ("contexts", cx)):
            cur[key] = [x for x in (cur.get(key) or []) if x["name"] != item["name"]] + [item]
        if not cur.get("current-context"):
            cur["current-context"] = name
        fd, tmp = tempfile.mkstemp(suffix=".json")
        with os.fdopen(fd, "w") as f:
            json.dump(cur, f)
        yaml = sh(["kubectl", "--kubeconfig", tmp, "config", "view", "--raw", "--flatten"], capture=True)
        os.unlink(tmp)
        with open(kcfg + ".new", "w") as f:
            f.write(yaml)
        os.chmod(kcfg + ".new", 0o600)
        os.replace(kcfg + ".new", kcfg)
        if home != os.path.expanduser("~") and sudo_user:
            sh(["chown", "-R", "%s:" % sudo_user, kdir], capture=True, check=False)
        ok("context '%s' 등록: %s" % (name, kcfg))
    ctx.mark(name, "kubeconfig")
    out = sh(["kubectl", "--context", name, "get", "nodes", "-o", "wide"], capture=True, check=False)
    print(out)
    print("  클러스터 전환:  kubectl config use-context %s" % name)
    print("  목록 확인:      kubectl config get-contexts")


def cmd_contexts(ctx):
    title("kubectl context")
    sh(["kubectl", "config", "get-contexts"], check=False)


def cmd_status(ctx):
    title("상태 (번들 %s)" % BUNDLE["bundle_id"])
    print("  기본 경로: %s · 상태 파일: %s" % (ctx.p.base, ctx.state_path))
    print("  번들 위치: " + HERE)
    print("  Deploy Node: %s · 환경 점검 %s · 구성 %s" % (
        ctx.bastion or "(미입력)", "완료" if ctx.state.get("steps", {}).get("env") else "미실행",
        "완료" if ctx.state.get("steps", {}).get("repo") else "미완료"))
    if BUNDLE["mode"] == "airgap":
        print("  저장소: %s (%s) · 레지스트리: %s (%s)" % (ctx.files_base(), ctx.ep.get("repo_mode") or "-",
                                                    ctx.registry_ref(), ctx.ep.get("registry_mode") or "-"))
        lr = ctx.state.get("local_repo")
        print("  로컬 OS 저장소: " + (lr["path"] if lr else "미설정"))
    rows = []
    for c in BUNDLE["clusters"]:
        st = ctx.state["clusters"][c["name"]]["steps"]
        nodes = ctx.state["clusters"][c["name"]]["nodes"]
        todo = len([n for n in nodes if not n.get("name") or not n.get("ip")])
        rows.append([c["name"], c["engine_release"], c.get("kube_version") or "-",
                     "%d%s" % (len(nodes), " (미입력 %d)" % todo if todo else ""),
                     "✔" if st.get("checked") else "-", "✔" if st.get("prepared") else "-",
                     "✔" if st.get("deployed") else "-", "✔" if st.get("kubeconfig") else "-"])
    table(rows, ["클러스터", "Kubespray", "K8s", "노드", "테스트", "준비", "설치", "kubeconfig"])
    try:
        detect_runtime(ctx, bootstrap=False)
        sh([ctx.rt, "ps", "--filter", "name=playce-", "--format", "{{.Names}}\t{{.Status}}\t{{.Ports}}"], check=False, quiet=True)
    except Abort:
        pass


def cmd_reset(ctx, name):
    confirm_word("reset-" + name, "주의: %s 클러스터를 모든 노드에서 삭제합니다 (Kubespray reset.yml). 되돌릴 수 없습니다." % name)
    runner(ctx, name, ["-e", "reset_confirmation=yes", "reset.yml"], "reset")
    for s in ("deployed", "kubeconfig"):
        ctx.state["clusters"][name]["steps"].pop(s, None)
    ctx.save()


# --------------------------------------------------------------------------- wizard
def wizard(ctx, cluster_arg):
    title("Playce Kube Installer · 번들 %s" % BUNDLE["bundle_id"])
    print("  설치 방식: %s · Deploy Node: %s · 기본 경로: %s · 클러스터: %s"
          % (BUNDLE["mode"], ctx.bastion or "(현장 입력)", ctx.p.base, ", ".join(c["name"] for c in BUNDLE["clusters"])))
    todo = sorted(set(x for c in BUNDLE["clusters"] for x in c.get("site_inputs") or []))
    if todo:
        print("  " + Y + "현장에서 입력할 값: " + ", ".join(todo) + X)
    print("  순서: 번들 검증 → Deploy Node 환경 점검 → Deploy Node 구성(로컬 저장소·런타임·저장소·레지스트리) → "
          "(클러스터별) 설정 확인 → 접속 테스트 → 노드 준비 → 설치 → kubeconfig")
    if not ctx.state.get("steps", {}).get("verified") or yes("번들 검증을 다시 할까요?", False):
        cmd_verify(ctx)
    if not ctx.state.get("steps", {}).get("env") or yes("Deploy Node 환경 점검을 다시 할까요?", False):
        cmd_env(ctx)
    if not ctx.state.get("steps", {}).get("repo") or yes("Deploy Node 구성을 다시 할까요?", False):
        cmd_repo(ctx)
    for name in choose_clusters(ctx, cluster_arg):
        st = ctx.state["clusters"][name]["steps"]
        if st.get("deployed") and not yes("[%s]는 이미 설치되었습니다. 다시 진행할까요?" % name, False):
            continue
        review_settings(ctx, name)
        cmd_check(ctx, name)
        if not st.get("prepared") or yes("[%s] 노드 준비를 다시 실행할까요?" % name, False):
            cmd_prepare(ctx, name)
        cmd_deploy(ctx, name)
    title("완료")
    cmd_status(ctx)
    cmd_contexts(ctx)


def main():
    global ASSUME_YES
    ap = argparse.ArgumentParser(description="Playce Kube air-gap installer (run on the Deploy Node as root)")
    ap.add_argument("command", nargs="?", default="wizard",
                    choices=["wizard", "verify", "env", "repo", "check", "prepare", "deploy", "ntp", "kubeconfig", "status",
                             "contexts", "reset"])
    ap.add_argument("cluster", nargs="?", help="cluster name (or 'all')")
    ap.add_argument("--base", default=os.environ.get("PLAYCE_BASE") or DEFAULT_BASE,
                    help="Deploy Node base directory (default %s)" % DEFAULT_BASE)
    ap.add_argument("--yes", action="store_true", help="accept defaults (non-interactive); destructive confirmations still apply defaults")
    a = ap.parse_args()
    ASSUME_YES = a.yes
    read_only = a.command in ("verify", "env", "status")
    if os.geteuid() != 0 and not read_only:
        print(R + "root 권한이 필요합니다: sudo ./install.sh " + " ".join(sys.argv[1:]) + X)
        return 1
    try:
        ctx = Ctx(a.base)
    except (IOError, OSError) as e:
        if not read_only:
            raise
        print(Y + "상태 파일을 저장할 수 없어 읽기 전용으로 실행합니다 (%s)" % e + X)
        ctx = Ctx(a.base, persist=False)
    try:
        if a.command == "wizard":
            wizard(ctx, a.cluster)
        elif a.command == "verify":
            cmd_verify(ctx)
        elif a.command == "env":
            cmd_env(ctx)
        elif a.command == "repo":
            cmd_repo(ctx)
        elif a.command in ("check", "prepare", "deploy", "ntp", "kubeconfig", "reset"):
            for name in choose_clusters(ctx, a.cluster):
                if a.command == "check":
                    review_settings(ctx, name)
                    cmd_check(ctx, name)
                else:
                    globals()["cmd_" + a.command](ctx, name)
        elif a.command == "status":
            cmd_status(ctx)
        elif a.command == "contexts":
            cmd_contexts(ctx)
    except Abort as e:
        print("\n" + R + "중단: " + str(e) + X)
        return 2
    except RuntimeError as e:
        print("\n" + R + "실패: " + str(e) + X)
        print("  원인을 해결한 뒤 같은 명령을 다시 실행하면 이어서 진행합니다 (상태: %s)" % ctx.state_path)
        return 3
    except KeyboardInterrupt:
        print("\n중단됨")
        return 130
    return 0


if __name__ == "__main__":
    sys.exit(main())
