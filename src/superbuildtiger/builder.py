"""Builder — runs in the INTERNET-CONNECTED build environment (ADR 0007).

Collects everything an air-gapped Playce Kube installation needs and writes checksum-manifested
asset sets into the asset store, from which `bundle.py` assembles installers:

  kubespray/<tag>/<arch>/k8s-<ver>/   engine source, runner image, offline files, cluster images,
                                      registry/nginx images            (asset-manifest.json)
  os/<os-key>/<arch>/                 offline OS package repository for nodes + Bastion
                                      (Kubespray system packages + Playce tuning/bootstrap packages,
                                      full dependency closure)        (os-repo-manifest.json)

Requires podman or docker and internet access. Never touches any cluster.
"""
from __future__ import annotations

import concurrent.futures
import hashlib
import json
import os
import re
import shutil
import subprocess
import tarfile
import tempfile
import threading
import time
import urllib.request
from datetime import datetime, timezone
from pathlib import Path
from typing import Callable

from .assets import ASSET_SCHEMA, OS_REPO_SCHEMA, sha256_file
from .releases import EngineReleaseCatalog


REGISTRY_IMAGE = "docker.io/library/registry:2"
NGINX_IMAGE = "docker.io/library/nginx:1.27-alpine"

# os-key -> (container image, package format, family)
OS_TARGETS = {
    "ubuntu-22.04": ("docker.io/library/ubuntu:22.04", "deb", "Debian"),
    "ubuntu-24.04": ("docker.io/library/ubuntu:24.04", "deb", "Debian"),
    "el8": ("docker.io/rockylinux/rockylinux:8", "rpm", "RedHat"),
    "el9": ("docker.io/rockylinux/rockylinux:9", "rpm", "RedHat"),
}
# Packages Playce adds on top of Kubespray's system_packages (tuning, storage clients, Bastion bootstrap).
PLAYCE_PACKAGES = {
    "deb": ["chrony", "nfs-common", "lvm2", "jq", "python3", "podman", "conntrack", "ipvsadm", "ipset",
            "iptables", "socat", "ebtables", "curl", "rsync", "tar", "unzip", "openssl", "ca-certificates",
            "bash-completion", "iputils-ping", "netcat-openbsd", "tcpdump", "sysstat", "nftables", "openssh-client"],
    "rpm": ["chrony", "nfs-utils", "lvm2", "jq", "python3", "podman", "conntrack-tools", "ipvsadm", "ipset",
            "iptables", "socat", "ebtables", "curl", "rsync", "tar", "unzip", "openssl", "ca-certificates",
            "bash-completion", "iputils", "nmap-ncat", "tcpdump", "sysstat", "nftables", "container-selinux",
            "libseccomp", "device-mapper-libs", "iproute", "nss", "python3-libselinux",
            "python3-dnf-plugin-versionlock", "openssh-clients"],
}


def os_key_for(os_name: str | None, os_release: str | None) -> str | None:
    n = (os_name or "").lower()
    major = re.match(r"^(\d+)", os_release or "")
    if "ubuntu" in n and os_release in ("22.04", "24.04"):
        return f"ubuntu-{os_release}"
    if any(x in n for x in ("rocky", "rhel", "red hat", "alma", "oracle", "centos")) and major and major.group(1) in ("8", "9"):
        return f"el{major.group(1)}"
    return None


def kubespray_packages(source_tar: Path) -> list[str]:
    """Package names under `pkgs:` in the release's roles/system_packages/vars/main.yml."""
    with tarfile.open(source_tar, "r:*") as tf:
        for m in tf:
            if m.isfile() and m.name.endswith("roles/system_packages/vars/main.yml"):
                text = tf.extractfile(m).read().decode()
                body = text.split("\npkgs:", 1)[1] if "\npkgs:" in text else ""
                return sorted(set(re.findall(r"^  ([A-Za-z0-9][A-Za-z0-9.+_-]*):", body, re.M)))
    return []


class BuildError(RuntimeError):
    pass


class Builder:
    def __init__(self, assets_dir: str | Path, runtime: str | None = None,
                 log: Callable[[str], None] | None = None, catalog: EngineReleaseCatalog | None = None,
                 workers: int = 6):
        self.assets_dir = Path(assets_dir)
        self.rt = runtime or (shutil.which("podman") and "podman") or (shutil.which("docker") and "docker")
        if not self.rt:
            raise BuildError("podman or docker is required on the build host")
        self.log = log or (lambda m: print(m, flush=True))
        self.catalog = catalog or EngineReleaseCatalog.load("kubespray")
        self.workers = workers
        self._cancel = threading.Event()

    # ------------------------------------------------------------------ utils
    def cancel(self):
        self._cancel.set()

    def _check(self):
        if self._cancel.is_set():
            raise BuildError("cancelled")

    def run(self, *args, capture=False, cwd=None, timeout=None) -> str:
        self._check()
        cmd = [self.rt, *args]
        self.log("$ " + " ".join(cmd))
        p = subprocess.run(cmd, cwd=cwd, timeout=timeout, text=True,
                           stdout=subprocess.PIPE if capture else None, stderr=subprocess.PIPE if capture else None)
        if p.returncode != 0:
            raise BuildError(f"command failed ({p.returncode}): {' '.join(cmd)}\n{(p.stderr or '')[-2000:]}")
        return p.stdout or ""

    def download(self, url: str, dest: Path, tries: int = 3):
        dest.parent.mkdir(parents=True, exist_ok=True)
        tmp = dest.with_name(dest.name + ".part")
        for attempt in range(1, tries + 1):
            self._check()
            try:
                req = urllib.request.Request(url, headers={"User-Agent": "superbuildtiger-builder"})
                with urllib.request.urlopen(req, timeout=60) as r, open(tmp, "wb") as f:
                    shutil.copyfileobj(r, f, 1 << 20)
                os.replace(tmp, dest)
                return
            except Exception as exc:  # network errors vary
                if attempt == tries:
                    raise BuildError(f"download failed: {url}: {exc}")
                time.sleep(2 * attempt)

    def save_images(self, images: list[str], out: Path, arch: str):
        for i, img in enumerate(images, 1):
            self._check()
            self.log(f"  pull [{i}/{len(images)}] {img}")
            self.run("pull", "--platform", f"linux/{arch}", img, capture=True)
        args = ["save", "-o", str(out)]
        if self.rt == "podman":
            args.insert(1, "-m")
        self.run(*args, *images)

    # ------------------------------------------------------------- kubespray set
    def fetch_kubespray(self, release: str, arch: str = "amd64", kube_version: str | None = None,
                        force: bool = False) -> Path:
        res = self.catalog.resolve(release)
        if not res.ok:
            raise BuildError(res.error)
        line = res.line
        tag, commit = line["tag"], line["commit"]
        kube = (kube_version or line["kubernetes_default"]).lstrip("v")
        dest = self.assets_dir / "kubespray" / tag / arch / f"k8s-{kube}"
        if (dest / "asset-manifest.json").exists() and not force:
            self.log(f"asset set exists: {dest} (use force to rebuild)")
            return dest
        (dest / "images").mkdir(parents=True, exist_ok=True)
        work = Path(tempfile.mkdtemp(prefix="sbt-build-"))
        try:
            self.log(f"[1/6] Kubespray {tag} source ({commit[:12]})")
            src = dest / f"kubespray-{tag}.tar.gz"
            self.download(f"https://github.com/kubernetes-sigs/kubespray/archive/refs/tags/{tag}.tar.gz", src)
            with tarfile.open(src, "r:gz") as tf:
                tf.next()
                got = (tf.pax_headers or {}).get("comment")
                if got and got != commit:
                    raise BuildError(f"tarball commit {got} != catalog {commit}")
                self.log(f"  commit verified {got or '(no pax comment; skipped)'}")
                tf.extractall(work, filter="data")
            ks = next(work.glob("kubespray-*"))

            self.log("[2/6] Kubespray runner image")
            runner = f"quay.io/kubespray/kubespray:{tag}"
            self.run("pull", "--platform", f"linux/{arch}", runner)
            self.run("save", "-o", str(dest / "images/kubespray-runner.tar"), runner)

            self.log("[3/6] files.list / images.list (contrib/offline/generate_list.sh)")
            kv = ("v" + kube) if tag < "v2.28" else kube
            self.run("run", "--rm", "--security-opt", "label=disable", "-v", f"{ks}:/work", "-w", "/work", runner,
                     "bash", "-c", f"contrib/offline/generate_list.sh -e kube_version={kv} -e image_arch={arch} >/dev/null")
            files = sorted({l.strip() for l in (ks / "contrib/offline/temp/files.list").read_text().splitlines() if l.strip()})
            images = sorted({l.strip() for l in (ks / "contrib/offline/temp/images.list").read_text().splitlines() if l.strip()})
            if not files or not images:
                raise BuildError("generate_list.sh produced empty lists")
            self.log(f"  files {len(files)} · images {len(images)}")

            self.log("[4/6] binaries → offline-files.tar.gz")
            root = work / "offline-files"
            def fetch(url):
                rel = re.sub(r"^https?://", "", url)
                self.download(url, root / rel)
                return url
            with concurrent.futures.ThreadPoolExecutor(self.workers) as ex:
                for n, _ in enumerate(ex.map(fetch, files), 1):
                    if n % 10 == 0 or n == len(files):
                        self.log(f"  downloaded {n}/{len(files)}")
            with tarfile.open(dest / "offline-files.tar.gz", "w:gz") as tf:
                tf.add(root, arcname="offline-files")

            self.log("[5/6] cluster images → container-images.tar.gz")
            raw = work / "container-images.tar"
            self.save_images(images, raw, arch)
            with open(raw, "rb") as fi, __import__("gzip").open(dest / "images/container-images.tar.gz", "wb", compresslevel=6) as fo:
                shutil.copyfileobj(fi, fo, 1 << 20)
            self.save_images([REGISTRY_IMAGE, NGINX_IMAGE], dest / "images/infra-images.tar", arch)

            self.log("[6/6] asset-manifest.json")
            kinds = [(src.name, "engine-source"), ("images/kubespray-runner.tar", "runner-image"),
                     ("offline-files.tar.gz", "offline-files"), ("images/container-images.tar.gz", "cluster-images"),
                     ("images/infra-images.tar", "infra-images")]
            manifest = {
                "schema": ASSET_SCHEMA, "engine": "kubespray", "release": tag, "commit": commit, "arch": arch,
                "kubernetes_version": kube, "runner_image": runner,
                "infra_images": {"registry": REGISTRY_IMAGE, "nginx": NGINX_IMAGE},
                "created_at": datetime.now(timezone.utc).isoformat(timespec="seconds"), "fetched_by": "superbuildtiger builder",
                "files": [{"path": p, "kind": k, "size": (dest / p).stat().st_size, "sha256": sha256_file(dest / p)} for p, k in kinds],
                "images": images, "offline_files": files,
                "kubespray_packages": kubespray_packages(src),
            }
            (dest / "asset-manifest.json").write_text(json.dumps(manifest, indent=2))
            self.log(f"done: {dest} ({sum(f['size'] for f in manifest['files']) / 1024 ** 3:.2f} GiB)")
            return dest
        except BaseException:
            (dest / "asset-manifest.json").unlink(missing_ok=True)
            raise
        finally:
            shutil.rmtree(work, ignore_errors=True)

    # ------------------------------------------------------------- OS repository
    def fetch_os_repo(self, os_key: str, arch: str = "amd64", extra_packages: list[str] | None = None,
                      kubespray_pkgs: list[str] | None = None, force: bool = False) -> Path:
        if os_key not in OS_TARGETS:
            raise BuildError(f"unsupported OS key {os_key} (supported: {', '.join(OS_TARGETS)})")
        image, fmt, family = OS_TARGETS[os_key]
        dest = self.assets_dir / "os" / os_key / arch
        if (dest / "os-repo-manifest.json").exists() and not force:
            self.log(f"OS repo exists: {dest} (use force to rebuild)")
            return dest
        dest.mkdir(parents=True, exist_ok=True)
        wanted = sorted(set(PLAYCE_PACKAGES[fmt]) | set(kubespray_pkgs or []) | set(extra_packages or []))
        work = Path(tempfile.mkdtemp(prefix="sbt-os-"))
        (work / "repo").mkdir()
        (work / "want.txt").write_text("\n".join(wanted) + "\n")
        if fmt == "deb":
            script = r"""set -e
export DEBIAN_FRONTEND=noninteractive
apt-get update -qq
apt-get install -y -qq --no-install-recommends dpkg-dev >/dev/null
avail=""; for p in $(cat /w/want.txt); do apt-cache show "$p" >/dev/null 2>&1 && avail="$avail $p" || echo "skip (not in repo): $p"; done
echo "$avail" | tr ' ' '\n' | sed '/^$/d' > /w/available.txt
deps=$(apt-cache depends --recurse --no-recommends --no-suggests --no-conflicts --no-breaks --no-replaces --no-enhances $avail | grep '^[A-Za-z0-9]' | sort -u)
cd /w/repo && for d in $deps; do apt-get download "$d" >/dev/null 2>&1 || true; done
dpkg-scanpackages --multiversion . /dev/null > Packages && gzip -9kf Packages
ls *.deb | wc -l > /w/count.txt
"""
        else:
            script = r"""set -e
dnf -y -q install dnf-plugins-core createrepo_c >/dev/null
dnf config-manager --set-enabled powertools >/dev/null 2>&1 || dnf config-manager --set-enabled crb >/dev/null 2>&1 || true
avail=""; for p in $(cat /w/want.txt); do dnf -q info "$p" >/dev/null 2>&1 && avail="$avail $p" || echo "skip (not in repo): $p"; done
echo "$avail" | tr ' ' '\n' | sed '/^$/d' > /w/available.txt
dnf -y -q download --resolve --alldeps --destdir /w/repo $avail >/dev/null
createrepo_c -q /w/repo
ls /w/repo/*.rpm | wc -l > /w/count.txt
"""
        try:
            self.log(f"[os] {os_key}/{arch}: resolving {len(wanted)} packages with full dependency closure in {image}")
            self.run("pull", "--platform", f"linux/{arch}", image)
            self.run("run", "--rm", "--platform", f"linux/{arch}", "--security-opt", "label=disable",
                     "-v", f"{work}:/w", image, "bash", "-c", script)
            count = int((work / "count.txt").read_text().strip() or 0)
            if count == 0:
                raise BuildError("no packages downloaded")
            available = [l for l in (work / "available.txt").read_text().splitlines() if l]
            with tarfile.open(dest / "repo.tar.gz", "w:gz") as tf:
                tf.add(work / "repo", arcname=f"os/{os_key}")
            manifest = {
                "schema": OS_REPO_SCHEMA, "os_key": os_key, "arch": arch, "format": fmt, "family": family,
                "base_image": image, "created_at": datetime.now(timezone.utc).isoformat(timespec="seconds"),
                "requested_packages": wanted, "available_packages": available, "package_files": count,
                "files": [{"path": "repo.tar.gz", "kind": "os-repo", "size": (dest / "repo.tar.gz").stat().st_size,
                           "sha256": sha256_file(dest / "repo.tar.gz")}],
            }
            (dest / "os-repo-manifest.json").write_text(json.dumps(manifest, indent=2))
            self.log(f"done: {dest} ({count} package files, {manifest['files'][0]['size'] / 1024 ** 2:.0f} MiB)")
            return dest
        finally:
            shutil.rmtree(work, ignore_errors=True)

    # ------------------------------------------------------------------ all
    def build(self, release: str, arch: str = "amd64", kube_version: str | None = None,
              os_keys: list[str] | None = None, force: bool = False) -> dict:
        ks = self.fetch_kubespray(release, arch, kube_version, force)
        pkgs = json.loads((ks / "asset-manifest.json").read_text()).get("kubespray_packages") or []
        repos = [str(self.fetch_os_repo(k, arch, kubespray_pkgs=pkgs, force=force)) for k in (os_keys or [])]
        return {"kubespray": str(ks), "os_repos": repos}


class BuilderService:
    """In-process build jobs for the web UI (one at a time). Only enabled with `serve --builder`
    on an internet-connected build host. Logs go to <log_dir>/<job>.log."""

    def __init__(self, assets_dir: str | Path, log_dir: str | Path, enabled: bool = False):
        self.assets_dir, self.log_dir, self.enabled = Path(assets_dir), Path(log_dir), enabled
        self.jobs: dict[str, dict] = {}
        self._lock = threading.Lock()
        self._builders: dict[str, Builder] = {}

    def runtime(self) -> str | None:
        return (shutil.which("podman") and "podman") or (shutil.which("docker") and "docker") or None

    def info(self) -> dict:
        return {"enabled": self.enabled, "runtime": self.runtime(), "os_targets": list(OS_TARGETS),
                "jobs": sorted((self.view(j) for j in self.jobs.values()), key=lambda j: j["created_at"], reverse=True)[:10]}

    def view(self, j: dict, tail: int = 0) -> dict:
        out = {k: j[k] for k in ("job_id", "state", "request", "created_by", "created_at", "finished_at", "error", "result")}
        if tail:
            try:
                lines = Path(j["log"]).read_text(encoding="utf-8", errors="replace").splitlines()
            except OSError:
                lines = []
            out["log_tail"] = lines[-tail:]
        return out

    def start(self, principal_id: str, req: dict, runner=None) -> dict:
        if not self.enabled:
            raise PermissionError("builder disabled (start the server with --builder on an internet-connected host)")
        os_keys = req.get("os") or []
        if not isinstance(os_keys, list) or any(k not in OS_TARGETS for k in os_keys):
            raise ValueError(f"os must be a list of {', '.join(OS_TARGETS)}")
        if req.get("arch", "amd64") not in ("amd64", "arm64"):
            raise ValueError("arch: amd64 or arm64")
        kv = req.get("kube_version")
        if kv is not None and not re.match(r"^v?\d+\.\d+\.\d+$", str(kv)):
            raise ValueError("kube_version must be x.y.z")
        with self._lock:
            if any(j["state"] == "RUNNING" for j in self.jobs.values()):
                raise RuntimeError("a build job is already running")
            jid = "BLD-" + hashlib.sha1(os.urandom(8)).hexdigest()[:10].upper()
            self.log_dir.mkdir(parents=True, exist_ok=True)
            j = {"job_id": jid, "state": "RUNNING", "request": {"release": req.get("release"), "kube_version": kv,
                                                                "arch": req.get("arch", "amd64"), "os": os_keys},
                 "created_by": principal_id, "created_at": datetime.now(timezone.utc).isoformat(timespec="seconds"),
                 "finished_at": None, "error": None, "result": None, "log": str(self.log_dir / f"{jid}.log")}
            self.jobs[jid] = j
        threading.Thread(target=self._run, args=(j, runner), daemon=True).start()
        return self.view(j)

    def _run(self, j: dict, runner=None):
        lf = open(j["log"], "a", encoding="utf-8")

        def log(m):
            lf.write(f"[{datetime.now().strftime('%H:%M:%S')}] {m}\n")
            lf.flush()
        try:
            if runner:  # test hook
                j["result"] = runner(j["request"], log)
            else:
                b = Builder(self.assets_dir, log=log)
                self._builders[j["job_id"]] = b
                r = j["request"]
                j["result"] = b.build(r["release"], r["arch"], r["kube_version"], r["os"])
            j["state"] = "SUCCEEDED"
        except Exception as exc:
            j["state"], j["error"] = ("CANCELLED" if "cancelled" in str(exc) else "FAILED"), f"{type(exc).__name__}: {exc}"[:2000]
            log("ERROR " + j["error"])
        finally:
            j["finished_at"] = datetime.now(timezone.utc).isoformat(timespec="seconds")
            self._builders.pop(j["job_id"], None)
            lf.close()

    def get(self, jid: str, tail: int = 200) -> dict | None:
        j = self.jobs.get(jid)
        return self.view(j, tail) if j else None

    def cancel(self, jid: str) -> bool:
        b = self._builders.get(jid)
        if b:
            b.cancel()
        return bool(b)
