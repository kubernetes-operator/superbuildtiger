#!/usr/bin/env bash
# Build an offline Kubespray asset set for SuperBuildTiger installer bundles.
#
# Run this on an INTERNET-CONNECTED Linux build host (not on the SuperBuildTiger server, not at the
# customer site). It downloads the pinned Kubespray release, the Kubespray runner image, every
# binary in the release's files.list and every image in its images.list, then writes an
# asset-manifest.json with SHA-256 checksums. Copy the resulting directory into the server's asset
# store (default var/assets) — `superbuildtiger assets list` verifies it.
#
# Usage:
#   scripts/fetch-kubespray-assets.sh --release v2.31.0 [--arch amd64] [--kube-version 1.35.4] [--out var/assets]
# Requires: bash, curl, wget, tar, sha256sum, python3, git (tar commit check), podman or docker.
set -Eeuo pipefail
HERE="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"
RELEASE="" ARCH="amd64" KUBE="" OUT="$HERE/var/assets"
REGISTRY_IMAGE="docker.io/library/registry:2"
NGINX_IMAGE="docker.io/library/nginx:1.27-alpine"
while [ $# -gt 0 ]; do
  case "$1" in
    --release) RELEASE="$2"; shift 2 ;;
    --arch) ARCH="$2"; shift 2 ;;
    --kube-version) KUBE="${2#v}"; shift 2 ;;
    --out) OUT="$2"; shift 2 ;;
    *) sed -n '2,13p' "$0"; exit 2 ;;
  esac
done
die() { echo "[ERROR] $*" >&2; exit 1; }
log() { printf '\n[%s] %s\n' "$(date +%H:%M:%S)" "$*"; }
[ -n "$RELEASE" ] || die "--release required (e.g. v2.31.0)"
[[ "$ARCH" =~ ^(amd64|arm64)$ ]] || die "--arch amd64|arm64"
if command -v podman >/dev/null; then RT=podman; elif command -v docker >/dev/null; then RT=docker; else die "podman or docker required"; fi

CATALOG="$HERE/catalog/kubespray-releases.json"
read -r COMMIT KDEF < <(python3 - "$CATALOG" "$RELEASE" <<'PY'
import json, sys
d = json.load(open(sys.argv[1]))
for l in d["lines"]:
    if l["tag"] == sys.argv[2]:
        print(l["commit"], l["kubernetes_default"].lstrip("v")); break
else:
    sys.exit("release not in catalog/kubespray-releases.json")
PY
)
KUBE="${KUBE:-$KDEF}"
DEST="$OUT/kubespray/$RELEASE/$ARCH/k8s-$KUBE"
WORK="$(mktemp -d)"; trap 'rm -rf "$WORK"' EXIT
mkdir -p "$DEST/images"
log "Kubespray $RELEASE ($COMMIT) · $ARCH · Kubernetes $KUBE → $DEST"

log "1/6 Kubespray source tarball"
SRC="$DEST/kubespray-$RELEASE.tar.gz"
curl -fL --retry 3 -o "$SRC" "https://github.com/kubernetes-sigs/kubespray/archive/refs/tags/$RELEASE.tar.gz"
if command -v git >/dev/null; then
  got=$(gzip -dc "$SRC" | git get-tar-commit-id || true)
  [ "$got" = "$COMMIT" ] || die "tarball commit $got != catalog $COMMIT"
  echo "  commit verified $got"
fi
tar -xzf "$SRC" -C "$WORK"; KS="$(echo "$WORK"/kubespray-*)"

log "2/6 Kubespray runner image"
RUNNER="quay.io/kubespray/kubespray:$RELEASE"
$RT pull "$RUNNER"
$RT save -o "$DEST/images/kubespray-runner.tar" "$RUNNER"

log "3/6 Generate files.list / images.list for this release"
KV="$KUBE"; case "$RELEASE" in v2.2[0-7].*) KV="v$KUBE" ;; esac
$RT run --rm --security-opt label=disable -v "$KS:/work" -w /work "$RUNNER" \
  bash -c "contrib/offline/generate_list.sh -e kube_version=$KV -e image_arch=$ARCH" >/dev/null
FL="$KS/contrib/offline/temp/files.list"; IL="$KS/contrib/offline/temp/images.list"
[ -s "$FL" ] && [ -s "$IL" ] || die "generate_list.sh produced no lists"
sort -u "$FL" -o "$FL"; sort -u "$IL" -o "$IL"
echo "  files: $(wc -l < "$FL") · images: $(wc -l < "$IL")"

log "4/6 Download binaries (offline-files.tar.gz)"
mkdir -p "$WORK/offline-files"
while read -r url; do
  [ -n "$url" ] || continue
  wget -q -x -P "$WORK/offline-files" --tries=3 "$url" || die "download failed: $url"
done < "$FL"
tar -czf "$DEST/offline-files.tar.gz" -C "$WORK" offline-files

log "5/6 Pull and save cluster images (container-images.tar.gz)"
mapfile -t IMGS < "$IL"
for i in "${IMGS[@]}"; do $RT pull --platform "linux/$ARCH" "$i" >/dev/null || die "pull failed: $i"; done
if [ "$RT" = podman ]; then $RT save -m -o "$WORK/container-images.tar" "${IMGS[@]}"; else $RT save -o "$WORK/container-images.tar" "${IMGS[@]}"; fi
gzip -c "$WORK/container-images.tar" > "$DEST/images/container-images.tar.gz"
$RT pull --platform "linux/$ARCH" "$REGISTRY_IMAGE" >/dev/null; $RT pull --platform "linux/$ARCH" "$NGINX_IMAGE" >/dev/null
if [ "$RT" = podman ]; then $RT save -m -o "$DEST/images/infra-images.tar" "$REGISTRY_IMAGE" "$NGINX_IMAGE"; else $RT save -o "$DEST/images/infra-images.tar" "$REGISTRY_IMAGE" "$NGINX_IMAGE"; fi

log "6/6 asset-manifest.json (SHA-256)"
python3 - "$DEST" "$RELEASE" "$COMMIT" "$ARCH" "$KUBE" "$RUNNER" "$REGISTRY_IMAGE" "$NGINX_IMAGE" "$FL" "$IL" <<'PY'
import hashlib, json, os, sys, datetime
dest, rel, commit, arch, kube, runner, reg, nginx, fl, il = sys.argv[1:]
def sha(p):
    h = hashlib.sha256()
    with open(p, "rb") as f:
        for b in iter(lambda: f.read(1 << 22), b""): h.update(b)
    return h.hexdigest()
kinds = [(f"kubespray-{rel}.tar.gz", "engine-source"), ("images/kubespray-runner.tar", "runner-image"),
         ("offline-files.tar.gz", "offline-files"), ("images/container-images.tar.gz", "cluster-images"),
         ("images/infra-images.tar", "infra-images")]
m = {"schema": "playce.superbuildtiger.asset-set/v1", "engine": "kubespray", "release": rel, "commit": commit,
     "arch": arch, "kubernetes_version": kube, "runner_image": runner,
     "infra_images": {"registry": reg, "nginx": nginx},
     "created_at": datetime.datetime.now(datetime.timezone.utc).isoformat(timespec="seconds"),
     "fetched_by": "scripts/fetch-kubespray-assets.sh",
     "files": [{"path": p, "kind": k, "size": os.path.getsize(os.path.join(dest, p)), "sha256": sha(os.path.join(dest, p))} for p, k in kinds],
     "images": [l.strip() for l in open(il) if l.strip()],
     "offline_files": [l.strip() for l in open(fl) if l.strip()]}
json.dump(m, open(os.path.join(dest, "asset-manifest.json"), "w"), indent=2)
print("  total %.2f GiB" % (sum(f["size"] for f in m["files"]) / 1024**3))
PY
log "완료: $DEST  — 서버의 자산 디렉터리(var/assets)로 같은 경로 구조 그대로 복사하세요."
