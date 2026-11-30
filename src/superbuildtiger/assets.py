"""Offline asset store for installable bundles (read-only from the API's point of view).

Asset sets are produced OUTSIDE this server by `scripts/fetch-kubespray-assets.sh`, run by an
operator on an internet-connected build host, then copied into the store directory:

    <assets_dir>/kubespray/<tag>/<arch>/k8s-<x.y.z>/asset-manifest.json
                                                   kubespray-<tag>.tar.gz          (engine-source)
                                                   images/kubespray-runner.tar     (runner-image)
                                                   offline-files.tar.gz            (offline-files)
                                                   images/container-images.tar.gz  (cluster-images)
                                                   images/infra-images.tar         (infra-images)

This module never downloads anything. It only reads manifests and verifies SHA-256 checksums,
caching the verification result keyed by (size, mtime) so multi-GB files are not re-hashed on
every request.
"""
from __future__ import annotations

import hashlib
import json
import os
import re
import threading
from dataclasses import dataclass, field
from pathlib import Path

ASSET_SCHEMA = "playce.superbuildtiger.asset-set/v1"
OS_REPO_SCHEMA = "playce.superbuildtiger.os-repo/v1"
REQUIRED_KINDS = ("engine-source", "runner-image", "offline-files", "cluster-images", "infra-images")
_SAFE_SEG = re.compile(r"^[A-Za-z0-9._-]+$")
_SHA = re.compile(r"^[0-9a-f]{64}$")


def norm_kube(v: str | None) -> str:
    return (v or "").strip().lstrip("v")


def sha256_file(path: Path, bufsize: int = 4 * 1024 * 1024) -> str:
    h = hashlib.sha256()
    with open(path, "rb") as f:
        while chunk := f.read(bufsize):
            h.update(chunk)
    return h.hexdigest()


@dataclass
class AssetSet:
    root: Path
    manifest: dict
    problems: list[str] = field(default_factory=list)
    verified: bool = False

    @property
    def engine(self) -> str:
        return self.manifest.get("engine", "")

    @property
    def release(self) -> str:
        return self.manifest.get("release", "")

    @property
    def arch(self) -> str:
        return self.manifest.get("arch", "")

    @property
    def kubernetes_version(self) -> str:
        return norm_kube(self.manifest.get("kubernetes_version"))

    def files(self) -> list[dict]:
        return [f for f in self.manifest.get("files", []) if isinstance(f, dict)]

    def file_of(self, kind: str) -> dict | None:
        return next((f for f in self.files() if f.get("kind") == kind), None)

    def path_of(self, kind: str) -> Path | None:
        f = self.file_of(kind)
        return (self.root / f["path"]) if f else None

    def total_size(self) -> int:
        return sum(int(f.get("size") or 0) for f in self.files())

    def as_dict(self) -> dict:
        return {
            "engine": self.engine, "release": self.release, "arch": self.arch,
            "kubernetes_version": self.kubernetes_version, "commit": self.manifest.get("commit"),
            "created_at": self.manifest.get("created_at"), "verified": self.verified,
            "problems": self.problems, "total_size": self.total_size(),
            "files": [{k: f.get(k) for k in ("kind", "path", "size", "sha256")} for f in self.files()],
            "image_count": len(self.manifest.get("images") or []),
            "offline_file_count": len(self.manifest.get("offline_files") or []),
        }


class AssetStore:
    def __init__(self, root: str | Path | None):
        self.root = Path(root).resolve() if root else None
        self._lock = threading.Lock()

    # ---------------------------------------------------------------- discovery
    def _manifests(self):
        if not self.root or not self.root.is_dir():
            return
        for mf in sorted(self.root.glob("*/*/*/k8s-*/asset-manifest.json")):
            yield mf

    def _load(self, mf: Path) -> AssetSet:
        problems: list[str] = []
        try:
            manifest = json.loads(mf.read_text(encoding="utf-8"))
        except (OSError, json.JSONDecodeError) as exc:
            return AssetSet(mf.parent, {}, [f"manifest unreadable: {type(exc).__name__}"])
        if manifest.get("schema") != ASSET_SCHEMA:
            problems.append(f"unexpected manifest schema {manifest.get('schema')!r}")
        engine_dir, tag_dir, arch_dir, kube_dir = mf.parent.parts[-4:]
        if (manifest.get("engine"), manifest.get("release"), manifest.get("arch")) != (engine_dir, tag_dir, arch_dir) \
                or kube_dir != "k8s-" + norm_kube(manifest.get("kubernetes_version")):
            problems.append("manifest engine/release/arch/kubernetes_version does not match its directory")
        kinds = {f.get("kind") for f in manifest.get("files", []) if isinstance(f, dict)}
        for k in REQUIRED_KINDS:
            if k not in kinds:
                problems.append(f"missing asset kind {k}")
        for f in manifest.get("files", []):
            p = str(f.get("path", ""))
            if not p or p.startswith("/") or any(s in ("", ".", "..") or not _SAFE_SEG.match(s) for s in p.split("/")):
                problems.append(f"unsafe asset path {p!r}")
            if not _SHA.match(str(f.get("sha256", ""))):
                problems.append(f"{p}: sha256 missing or malformed")
        return AssetSet(mf.parent, manifest, problems)

    def list_sets(self, verify: bool = True) -> list[AssetSet]:
        out = []
        for mf in self._manifests():
            s = self._load(mf)
            if verify:
                self.verify(s)
            out.append(s)
        return out

    def find(self, engine: str, release: str, arch: str, kube_version: str | None,
             default_kube: str | None = None) -> tuple[AssetSet | None, list[AssetSet]]:
        """Return (best match, all candidates for engine/release/arch)."""
        cands = [s for s in self.list_sets(verify=False)
                 if (s.engine, s.release, s.arch) == (engine, release, arch)]
        want = norm_kube(kube_version)
        if want:
            match = next((s for s in cands if s.kubernetes_version == want), None)
        else:
            match = next((s for s in cands if s.kubernetes_version == norm_kube(default_kube)), None) \
                or (cands[0] if len(cands) == 1 else None)
        if match:
            self.verify(match)
        return match, cands

    # ------------------------------------------------------------- verification
    def verify(self, s: AssetSet) -> AssetSet:
        if s.problems and any(not p.startswith("checksum") for p in s.problems):
            s.verified = False
            return s
        cache_path = s.root / ".verified.json"
        with self._lock:
            try:
                cache = json.loads(cache_path.read_text(encoding="utf-8"))
            except (OSError, json.JSONDecodeError):
                cache = {}
            problems, changed = [], False
            for f in s.files():
                p = s.root / f["path"]
                try:
                    st = p.stat()
                except OSError:
                    problems.append(f"checksum: {f['path']} not found")
                    continue
                if f.get("size") is not None and int(f["size"]) != st.st_size:
                    problems.append(f"checksum: {f['path']} size {st.st_size} != manifest {f['size']}")
                    continue
                key = f"{f['path']}|{st.st_size}|{st.st_mtime_ns}|{f['sha256']}"
                if cache.get(f["path"]) == key:
                    continue
                if sha256_file(p) != f["sha256"]:
                    problems.append(f"checksum: {f['path']} SHA-256 mismatch")
                    cache.pop(f["path"], None)
                else:
                    cache[f["path"]] = key
                changed = True
            if changed:
                try:
                    tmp = cache_path.with_suffix(".tmp")
                    tmp.write_text(json.dumps(cache, indent=1), encoding="utf-8")
                    os.replace(tmp, cache_path)
                except OSError:
                    pass  # read-only store is fine; we simply re-hash next time
        s.problems = problems
        s.verified = not problems
        return s

    # --------------------------------------------------------------- OS repos
    def list_os_repos(self, verify: bool = True) -> list[AssetSet]:
        out = []
        if not self.root or not self.root.is_dir():
            return out
        for mf in sorted(self.root.glob("os/*/*/os-repo-manifest.json")):
            problems: list[str] = []
            try:
                m = json.loads(mf.read_text(encoding="utf-8"))
            except (OSError, json.JSONDecodeError) as exc:
                out.append(AssetSet(mf.parent, {}, [f"manifest unreadable: {type(exc).__name__}"]))
                continue
            if m.get("schema") != OS_REPO_SCHEMA:
                problems.append(f"unexpected manifest schema {m.get('schema')!r}")
            if (m.get("os_key"), m.get("arch")) != tuple(mf.parent.parts[-2:]):
                problems.append("manifest os_key/arch does not match its directory")
            f = next((x for x in m.get("files", []) if x.get("kind") == "os-repo"), None)
            if not f or f.get("path") != "repo.tar.gz" or not _SHA.match(str(f.get("sha256", ""))):
                problems.append("os-repo file entry missing or malformed")
            s = AssetSet(mf.parent, m, problems)
            if verify:
                self.verify(s)
            out.append(s)
        return out

    def find_os_repo(self, os_key: str | None, arch: str) -> AssetSet | None:
        s = next((r for r in self.list_os_repos(verify=False)
                  if r.manifest.get("os_key") == os_key and r.manifest.get("arch") == arch), None)
        return self.verify(s) if s else None

    def describe(self) -> dict:
        return {"assets_dir": str(self.root) if self.root else None,
                "exists": bool(self.root and self.root.is_dir()),
                "sets": [s.as_dict() for s in self.list_sets()],
                "os_repos": [{"os_key": r.manifest.get("os_key"), "arch": r.manifest.get("arch"),
                              "format": r.manifest.get("format"), "verified": r.verified, "problems": r.problems,
                              "package_files": r.manifest.get("package_files"), "total_size": r.total_size(),
                              "created_at": r.manifest.get("created_at")} for r in self.list_os_repos()]}
