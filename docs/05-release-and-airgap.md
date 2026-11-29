# 05. Release, dependency and airgap artifact policy

## 1. Sources and locations

- GitHub: source, templates, component matrix, approved profiles, documentation, exact dependency manifests, release tags and change records.
- OCI registry: images as `repository@sha256:...`, including target architecture and multi-arch manifests.
- File/object repository: Kubespray pinned tarball, binaries, RPM/DEB + metadata snapshots, Python/Ansible execution dependencies, Helm Charts/values, test binaries, approved policy modules.
- Offline Bundle: immutable verified asset set; host locally by customer-approved Registry/Repo, not by outbound Internet calls.

## 2. Dependency resolution design

`Target Spec → engine/version/OS/arch capability → CNI/CSI/Helm selection → full recursive dependency list → detect build-time/execution-time images including init/hook images → dedupe by digest and checksum → acquire → verify → sign → bundle`.

OS package metadata must be pinned and RPM and DEB backends must be kept separate. Do not hardcode `master` branch install manifests; pin a tested release tag and immutable commits. Choose only selected packages by default, optional full and delta bundles.

For upgrading, diff **current observed** vs **target expected** and include all transitive changes. A delta bundle requires a verifiable baseline (both the old manifest and customer repository availability), else include full required target assets.

## 3. Bundle format (future contract)

```text
playce-kube-bundle-<bundle-id>/
  release-manifest.json        # exact asset list with digests
  spec.json                    # sanitized approved desired state
  runner/                      # portable execution tool, pinned deps
  engines/kubespray/           # release-specific adapter plan
  addons/                      # selected Helm charts/values
  images/                      # approved OCI data (future)
  files/                       # approved RPM/DEB/binaries (future)
  checksums.sha256
  validation/                  # functional/perf test images and plans
  docs/as-built-template/
```

Never call a plan-only output an installable bundle. Current prototype emits `package-plan.json` and `requirements.json`, not these assets.

## 4. Special cases

- Single node: no HA assertions, smaller monitoring resource profile, storage/CPU limits clearly surfaced.
- Network/Infra dedicated nodes: release profile carries toleration/affinity/allowlist and expected necessary system DaemonSets.
- CSI unknown: allow planning, use Bastion NFS 5 GiB PVC only if expressly selected; performance label must say `Bastion NFS / validation-only`.
- Repo host/registry URL may change: keep logical asset identity separate from target mirror endpoint, rewrite with manifest-validated mapping.
- Control Plane OOM tuning is a resource-profile strategy with observability and operating headroom, not a guaranteed absence of OOM events.

## 5. Verified upstream docs to use as inputs

- https://github.com/kubernetes-sigs/kubespray/blob/master/contrib/offline/README.md
- https://github.com/kubernetes-sigs/kubespray/blob/master/docs/operations/offline-environment.md
- https://github.com/kubernetes-sigs/kubespray/releases
- https://cluster-api.sigs.k8s.io/user/quick-start

Do not treat `master` as a reproducible release; resolve a pinned version at execution time.
