"""Registry → docker-archive, without a local container runtime (internet build host only, ADR 0007).

Why: `docker save` on Docker 29 with the containerd image store omits layer blobs it no longer keeps,
and Docker writes short names (nginx:1.27-alpine) that podman loads as localhost/nginx. Both broke
air-gap installs. This module talks the Registry HTTP API v2 directly:

  * anonymous bearer-token auth (Docker Hub, quay.io, registry.k8s.io, ghcr.io, ...)
  * manifest list / OCI index → platform manifest (linux/<arch>)
  * every blob is sha256-verified against its digest
  * one multi-image docker-archive: manifest.json with FULLY-QUALIFIED RepoTags, shared blobs stored once
    (compressed layers as published — `podman load` and `docker load` both accept them)

Standard library only.
"""
from __future__ import annotations

import gzip
import hashlib
import io
import json
import re
import tarfile
import time
import urllib.error
import urllib.parse
import urllib.request
from pathlib import Path
from typing import Callable

ACCEPT = ", ".join([
    "application/vnd.oci.image.index.v1+json",
    "application/vnd.docker.distribution.manifest.list.v2+json",
    "application/vnd.oci.image.manifest.v1+json",
    "application/vnd.docker.distribution.manifest.v2+json",
])
INDEX_TYPES = ("application/vnd.oci.image.index.v1+json", "application/vnd.docker.distribution.manifest.list.v2+json")
UA = "superbuildtiger-builder"


class FetchError(RuntimeError):
    pass


def parse_ref(ref: str) -> tuple[str, str, str, str]:
    """→ (registry host, repository, reference (tag or digest), fully-qualified name:tag)."""
    name, digest = (ref.split("@", 1) + [None])[:2]
    first = name.split("/", 1)[0]
    if "/" in name and ("." in first or ":" in first or first == "localhost"):
        host, repo = name.split("/", 1)
    else:
        host, repo = "docker.io", name
    if host in ("docker.io", "index.docker.io") and "/" not in repo.split(":")[0]:
        repo = "library/" + repo
    tag = "latest"
    m = re.match(r"^(.*):([A-Za-z0-9_][A-Za-z0-9_.-]{0,127})$", repo)
    if m:
        repo, tag = m.group(1), m.group(2)
    host = "docker.io" if host == "index.docker.io" else host
    full = f"{host}/{repo}:{tag}"
    return host, repo, digest or tag, full


def api_host(host: str) -> str:
    return "registry-1.docker.io" if host == "docker.io" else host


class _NoAuthRedirect(urllib.request.HTTPRedirectHandler):
    """Blob downloads redirect to object storage (S3/CDN); never forward the registry token there."""

    def redirect_request(self, req, fp, code, msg, headers, newurl):
        new = super().redirect_request(req, fp, code, msg, headers, newurl)
        if new is not None and urllib.parse.urlsplit(newurl).netloc != urllib.parse.urlsplit(req.full_url).netloc:
            new.headers.pop("Authorization", None)
            new.unredirected_hdrs.pop("Authorization", None)
        return new


class RegistryClient:
    def __init__(self, scheme: str = "https", timeout: int = 120, log: Callable[[str], None] | None = None,
                 tries: int = 4, check: Callable[[], None] | None = None):
        self.scheme = scheme
        self.timeout = timeout
        self.tries = tries
        self.log = log or (lambda m: None)
        self.check = check or (lambda: None)
        self.tokens: dict[tuple[str, str], str] = {}
        self.opener = urllib.request.build_opener(_NoAuthRedirect())

    # ----------------------------------------------------------------- http
    def _token(self, challenge: str, host: str, repo: str) -> str | None:
        m = dict(re.findall(r'(\w+)="([^"]*)"', challenge))
        if not challenge.lower().startswith("bearer") or "realm" not in m:
            return None
        q = {"service": m.get("service", ""), "scope": m.get("scope") or f"repository:{repo}:pull"}
        url = m["realm"] + ("&" if "?" in m["realm"] else "?") + urllib.parse.urlencode({k: v for k, v in q.items() if v})
        with self.opener.open(urllib.request.Request(url, headers={"User-Agent": UA}), timeout=self.timeout) as r:
            d = json.loads(r.read())
        return d.get("token") or d.get("access_token")

    def _open(self, host: str, repo: str, path: str, accept: str | None = None):
        url = f"{self.scheme}://{api_host(host)}/v2/{repo}/{path}"
        last = None
        for attempt in range(1, self.tries + 1):
            self.check()
            hdr = {"User-Agent": UA}
            if accept:
                hdr["Accept"] = accept
            tok = self.tokens.get((host, repo))
            if tok:
                hdr["Authorization"] = "Bearer " + tok
            try:
                return self.opener.open(urllib.request.Request(url, headers=hdr), timeout=self.timeout)
            except urllib.error.HTTPError as e:
                e.close()
                if e.code == 401 and (host, repo) not in self.tokens:
                    tok = self._token(e.headers.get("WWW-Authenticate", ""), host, repo)
                    if tok:
                        self.tokens[(host, repo)] = tok
                        continue
                if e.code in (401, 403, 404):
                    raise FetchError(f"{host}/{repo} {path}: HTTP {e.code}")
                last = e
            except (urllib.error.URLError, OSError) as e:
                last = e
            time.sleep(min(2 ** attempt, 20))
        raise FetchError(f"{host}/{repo} {path}: {last}")

    def manifest(self, host: str, repo: str, ref: str, arch: str, os_name: str = "linux") -> tuple[dict, str]:
        with self._open(host, repo, f"manifests/{ref}", ACCEPT) as r:
            raw = r.read()
            ctype = r.headers.get("Content-Type", "").split(";")[0].strip()
        doc = json.loads(raw)
        mt = doc.get("mediaType") or ctype
        if mt in INDEX_TYPES or "manifests" in doc:
            want = [m for m in doc.get("manifests", [])
                    if (m.get("platform") or {}).get("os") == os_name and (m.get("platform") or {}).get("architecture") == arch]
            if arch == "arm64":
                want.sort(key=lambda m: (m.get("platform") or {}).get("variant") not in (None, "v8"))
            if not want:
                raise FetchError(f"{host}/{repo}:{ref}: no {os_name}/{arch} image in index")
            return self.manifest(host, repo, want[0]["digest"], arch, os_name)
        if "config" not in doc or "layers" not in doc:
            raise FetchError(f"{host}/{repo}:{ref}: unsupported manifest {mt}")
        return doc, hashlib.sha256(raw).hexdigest()

    def blob(self, host: str, repo: str, digest: str, dest: Path):
        algo, hexd = digest.split(":", 1)
        if algo != "sha256":
            raise FetchError(f"unsupported digest {digest}")
        if dest.exists() and dest.stat().st_size and _sha256(dest) == hexd:
            return
        tmp = dest.with_name(dest.name + ".part")
        for attempt in range(1, self.tries + 1):
            h = hashlib.sha256()
            with self._open(host, repo, f"blobs/{digest}") as r, open(tmp, "wb") as f:
                while True:
                    self.check()
                    chunk = r.read(1 << 20)
                    if not chunk:
                        break
                    h.update(chunk)
                    f.write(chunk)
            if h.hexdigest() == hexd:
                tmp.replace(dest)
                return
            self.log(f"  digest mismatch for {digest[:19]} (attempt {attempt}), retrying")
        raise FetchError(f"{host}/{repo}: blob {digest} failed verification")


def _sha256(p: Path) -> str:
    h = hashlib.sha256()
    with open(p, "rb") as f:
        for chunk in iter(lambda: f.read(1 << 20), b""):
            h.update(chunk)
    return h.hexdigest()


def fetch_to_archive(images: list[str], out: Path, arch: str, cache: Path, *, client: RegistryClient | None = None,
                     log: Callable[[str], None] | None = None, gzip_level: int | None = None) -> list[dict]:
    """Download images (platform linux/<arch>) and write ONE docker-archive at `out`
    (gzip-compressed when gzip_level is given). Returns [{name, manifest_digest, layers, size}]."""
    log = log or (lambda m: None)
    client = client or RegistryClient(log=log)
    cache.mkdir(parents=True, exist_ok=True)
    entries, blobs, info = [], {}, []
    for i, ref in enumerate(images, 1):
        host, repo, ref_, full = parse_ref(ref)
        man, mdig = client.manifest(host, repo, ref_, arch)
        need = [man["config"]] + man["layers"]
        size = 0
        for d in need:
            hexd = d["digest"].split(":", 1)[1]
            p = cache / hexd
            client.blob(host, repo, d["digest"], p)
            blobs[f"blobs/sha256/{hexd}"] = p
            size += p.stat().st_size
        cfg = json.loads((cache / man["config"]["digest"].split(":", 1)[1]).read_text())
        if len(cfg.get("rootfs", {}).get("diff_ids", [])) != len(man["layers"]):
            raise FetchError(f"{full}: config diff_ids ({len(cfg.get('rootfs', {}).get('diff_ids', []))}) != layers ({len(man['layers'])})")
        if cfg.get("architecture") not in (None, arch):
            raise FetchError(f"{full}: image architecture {cfg.get('architecture')} != {arch}")
        tags = [full] if "@" not in ref else []
        entries.append({"Config": f"blobs/sha256/{man['config']['digest'].split(':', 1)[1]}", "RepoTags": tags,
                        "Layers": [f"blobs/sha256/{l['digest'].split(':', 1)[1]}" for l in man["layers"]]})
        info.append({"name": full, "requested": ref, "manifest_digest": "sha256:" + mdig, "layers": len(man["layers"]),
                     "size": size})
        log(f"  [{i}/{len(images)}] {full} · {len(man['layers'])} layers · {size / 1024 ** 2:.1f} MiB")
    manifest = json.dumps(entries, indent=1).encode()
    tmp = out.with_name(out.name + ".part")
    raw = gzip.open(tmp, "wb", compresslevel=gzip_level) if gzip_level is not None else open(tmp, "wb")
    with raw as fo, tarfile.open(fileobj=fo, mode="w|", format=tarfile.PAX_FORMAT) as tf:
        ti = tarfile.TarInfo("blobs")
        ti.type, ti.mode = tarfile.DIRTYPE, 0o755
        tf.addfile(ti)
        ti = tarfile.TarInfo("blobs/sha256")
        ti.type, ti.mode = tarfile.DIRTYPE, 0o755
        tf.addfile(ti)
        for name, p in sorted(blobs.items()):
            ti = tarfile.TarInfo(name)
            ti.size, ti.mode = p.stat().st_size, 0o644
            with open(p, "rb") as f:
                tf.addfile(ti, f)
        ti = tarfile.TarInfo("manifest.json")
        ti.size, ti.mode = len(manifest), 0o644
        tf.addfile(ti, io.BytesIO(manifest))
    tmp.replace(out)
    problems = verify_archive(out)
    if problems:
        raise FetchError("archive verification failed: " + "; ".join(problems[:5]))
    return info


def verify_archive(path: Path) -> list[str]:
    """Every Config/Layer referenced by manifest.json must be present (the docker-save bug we guard against)."""
    with tarfile.open(path, "r:*") as tf:
        names, manifest = set(), None
        for m in tf:
            names.add(m.name)
            if m.name == "manifest.json":
                manifest = json.loads(tf.extractfile(m).read())
    if manifest is None:
        return ["manifest.json missing"]
    out = []
    for e in manifest:
        miss = [x for x in [e.get("Config")] + list(e.get("Layers") or []) if x not in names]
        if miss:
            out.append(f"{(e.get('RepoTags') or ['?'])[0]}: {len(miss)} missing blob(s)")
        if not e.get("RepoTags"):
            out.append("image without RepoTags")
        elif any(not re.match(r"^[a-z0-9.-]+(:\d+)?/", t) for t in e["RepoTags"]):
            out.append(f"{e['RepoTags'][0]}: RepoTag is not fully qualified")
    return out

