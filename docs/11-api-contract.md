# 11. API contracts

> **Status:** Sprint 01 + Sprint 02 (installable Kubespray bundles, §0.1). A subset is implemented as a **loopback-only development server** (`PYTHONPATH=src python3 -m superbuildtiger.cli serve`). See §0. Everything else in §1–§3 remains a proposed contract for the future authenticated backend. Do not expose these endpoints without server-side authentication/RBAC and audit.

## 0. Implemented in Sprint 01 (local development API)

Security model: binds to `127.0.0.1`/`localhost`/`::1` only, because the server speaks plain HTTP without TLS (other addresses are refused at start-up). Requests with a non-loopback `Host` header → `421`. Writes require `Content-Type: application/json` (`415` otherwise), and a foreign `Origin` → `403`. No CORS headers are ever sent.

**Authentication (password file).** `serve --users-file var/auth/users.json` loads a JSON users file. The file must be mode `0600`, or start-up is refused. It holds PBKDF2-SHA256 hashes (600k iterations) and the password policy: minimum 8 characters, 3 of 4 character classes, no username inside the password, last 5 passwords may not be reused, 90-day expiry, lockout for 15 minutes after 5 consecutive failures, 30-minute idle session timeout and 8-hour maximum session. Operators manage accounts with `superbuildtiger user add|passwd|disable|enable|list`. Passwords are read from an interactive prompt or `--password-stdin`, never from argv. `POST /v1/auth/login` sets an `HttpOnly; SameSite=Strict` cookie `sbt_session`. Sessions and lockout counters live in memory, so a restart logs everyone out. Every route except `/healthz`, `/openapi.json`, `/v1/auth/login` and `/v1/auth/logout` returns `401` without a valid session. Login/logout outcomes are audited without passwords.

**Authorization.** Account role `admin` sees every customer of the tenant. Role `user` sees only customers it holds a grant for. Per-customer grants are `owner` (manage grants), `editor` (write) and `viewer` (read-only; writes → `403 READ_ONLY`). The creator of a customer becomes `owner`, and the last owner cannot be removed. Inaccessible resources return `404`. Simulation headers and client-supplied customer IDs are never identity. Tests inject principals through `make_server(provider=...)`.

| Method | Route | Behavior |
|---|---|---|
| GET | `/healthz` | Public. Server status, `mode=PLAN_AND_BUNDLE`, `bind=loopback-only`, `auth`, `authenticated` |
| POST | `/v1/auth/login` | Public. `{username, password}` → `200` + session cookie; `401 INVALID_CREDENTIALS`, `429 ACCOUNT_LOCKED`, `403 PASSWORD_EXPIRED` |
| POST | `/v1/auth/logout` | Invalidates the session and clears the cookie |
| GET | `/v1/auth/session` | Current principal, role, session timeouts, `password_policy` (min_length 8, character classes, history, max age) |
| POST | `/v1/auth/password` | Self-service password change `{current_password, new_password}` (public: with an expired password send `username` too). Wrong current password → `403 INVALID_CREDENTIALS` (same lockout as login), policy violation → `400 PASSWORD_POLICY` with `problems`; success ends the user's other sessions. Audited without secrets |
| GET/POST | `/v1/customers/{customerId}/grants` | List grants / set `{principal_id, role: owner\|editor\|viewer\|null}` (owner or admin) |
| GET | `/v1/workspace/mockup-v0.8` | Server-authoritative workspace in the v0.8 browser shape: customers, Bastions and clusters with **server IDs**, latest source document, and `ui_state` (`done`/`step`). Hierarchy fields always come from server entities |
| GET | `/v1/catalog/engine-releases/{engine}` | Release catalog plus policy (`kubespray`: pin = latest-1, retain latest..latest-5) |
| GET | `/openapi.json` | OpenAPI 3.0 document generated from the implemented routes |
| GET/POST | `/v1/customers` | List customers granted to the principal / create (code unique per tenant, `409` on duplicate) |
| GET | `/v1/customers/{customerId}` | Customer with child counts |
| GET/POST | `/v1/customers/{customerId}/projects` | Projects (code unique per customer) |
| GET/POST | `/v1/customers/{customerId}/sites` | Sites (name unique per customer) |
| GET | `/v1/customers/{customerId}/audit-events` | Audit trail (create/update/save/build/download/denied) |
| GET/POST | `/v1/projects/{projectId}/services` | Services (name unique per project) |
| GET/POST | `/v1/sites/{siteId}/bastions` | Shared Bastion (Customer/Site). NIC/VLAN fields are rejected with `422`; default NFS export `/playcecloud/data/nfsshare` |
| GET/PATCH | `/v1/bastions/{bastionId}` | Bastion plus `referenced_by_clusters` (1:N). PATCH `name`/`host_fqdn`/`nfs_export`/`nfs_validation`; NIC/VLAN fields → `422` |
| GET/POST | `/v1/services/{serviceId}/clusters` | Clusters; `bastion_id` must belong to the same customer **and** site (`CROSS_CUSTOMER_REFERENCE` / `CROSS_SITE_REFERENCE`, `422`) |
| GET/PATCH | `/v1/clusters/{clusterId}` | Cluster with `hierarchy` ids, latest revision; PATCH `bastion_id`/`context`/`engine` |
| GET | `/v1/clusters/{clusterId}/draft` | Latest (or `?revision=N`) planned draft; `ETag: "N"`; includes `networks_normalized` restored from `network_segments`/`network_attachments` |
| PUT/POST | `/v1/clusters/{clusterId}/draft` | Save a **new immutable revision**. Requires `base_revision` (body) or `If-Match: "N"`; mismatch → `409 REVISION_CONFLICT` with `current_revision`. Body: `design` (normalized) **or** `format: "mockup-v0.8"` + `mockup_spec`; optional `ui_state {done:[0..11], step}`. Content identical to the latest revision (design hash, confirmation, ui_state, source document) is **not** stored again (`unchanged: true`). `confirmed: true` requires `wizard_step: 12`. Credential-like keys (`password`, `token`, `kubeconfig`, `private_key`, `ssh_key`, …) → `422`. Compound `/` in `interface`/`bond`/`vlan_interface` → `422`. Unresolved IP/VIP/CSI are allowed |
| GET | `/v1/clusters/{clusterId}/revisions` | `planned[]`, `applied` (null in Sprint 01), `observed` (null in Sprint 01) |
| POST | `/v1/imports/mockup-v0.8` | Explicit v0.8 browser-workspace converter: upserts customer (by code) → site → project → service → Bastion (server ID or browser ref) → cluster and returns server IDs. With `cluster_id` (server ID) the cluster is renamed or moved in place. Existing customer codes owned by other principals → `404`; viewers → `403` |
| POST | `/v1/build-plans` | Validates a **Step-12-confirmed** revision (`409 DRAFT_NOT_CONFIRMED` otherwise). `operation` must be `install` (`OPERATION_NOT_AVAILABLE` otherwise), `dry_run` must be `true` (`LIVE_EXECUTION_REFUSED`). Returns `202` + `Location` |
| GET | `/v1/build-plans/{jobId}` | `state`, `history`, `errors`, `install_blockers[]`, `capability`, `storage_source`, `required_assets`, `performance_note` |
| GET | `/v1/build-plans/{jobId}/download` | `Content-Disposition: attachment` JSON with `plan`, `requirements`, `approved_spec_snapshot`; `package_kind=PLAN_ONLY`, `bundle_installable=false` |

### 0.1 Installable bundles (Sprint 02, ADR 0006)

| Method | Route | Behavior |
|---|---|---|
| GET | `/v1/assets` | Offline asset sets under `serve --assets-dir` (default `var/assets`) with SHA-256 verification (cached by size+mtime). Read-only; the server never downloads |
| GET | `/v1/clusters/{clusterId}/bundle-readiness` | `?mode=airgap\|online&revision=N`. Checks: `MODE`, `STEP12_CONFIRMED`, `ENGINE_SUPPORTED` (Kubespray only), `ENGINE_RELEASE`, `RELEASE_ACK`, `KUBERNETES_VERSION`, `INVENTORY` (RFC1123 names, IPs, unique, ≥1 control-plane); warnings `NODE_COUNT` (counts differ from design — allowed, the site installer can adjust them) and `ETCD_ODD` (even control-plane count), `SSH_USER`, `CNI`, CIDRs, `API_ENDPOINT`; air-gap adds `BASTION_HOST` and `OFFLINE_ASSETS` (matching release/arch/K8s set, all checksums valid). Warnings (non-blocking): OS package mirror, deferred add-ons/CSI |
| POST | `/v1/bundles` | `{cluster_id, spec_revision?, mode?, accept_unverified_release}`. Any failing blocker → `409 BUNDLE_NOT_READY` with the readiness document and **no file written**. With `async: true` the build runs in the background → `202` `state=BUILDING` with `percent`/`stage`; poll `GET /v1/bundles/{id}` until `READY`/`FAILED` (building bundles also appear in the cluster's bundle list). Otherwise builds synchronously → `201` `state=READY`, `installable=true`, `sha256`, `server_path`. Editors/owners only |
| GET | `/v1/clusters/{clusterId}/bundles` | Bundles of the cluster, newest first |
| GET | `/v1/bundles/{bundleId}` | Bundle record (`state`, `installable`, `filename`, `size`, `sha256`, `server_path`, `warnings`, `nodes`) |
| GET | `/v1/bundles/{bundleId}/download` | Streams the archive (`.tar` air-gap / `.tar.gz` online), audited |
| GET | `/v1/bundles/{bundleId}/readme` | Installer manual (`README.md`, same as inside the archive) kept on the build site next to the archive (`<archive>.README.md`); `?download=1` for attachment |

| GET | `/v1/builder` | Builder status: `enabled` only when the server runs with `serve --builder` on an **internet-connected build host**; container runtime; recent jobs |
| POST | `/v1/builder/jobs` | Admin. `{release, kube_version?, arch, os: [ubuntu-22.04\|ubuntu-24.04\|el8\|el9]}` → `202` job; collects the Kubespray asset set and offline OS repositories into the asset store. `422 BUILDER_DISABLED` when not enabled, `409 BUILDER_BUSY` while another job runs |
| GET | `/v1/builder/jobs/{jobId}` | Job state (`RUNNING`/`SUCCEEDED`/`FAILED`/`CANCELLED`) and log tail |
| POST | `/v1/builder/jobs/{jobId}/cancel` | Admin. Cancel a running job |

`POST /v1/bundles` also accepts `cluster_ids` (one installer for several clusters of the same Site/Bastion; names = kubectl contexts must be unique, node IPs disjoint) and `bastion_os` (adds that OS repository so the installer can install podman on a Bastion that has no container runtime).

Bundle contents (installer v2): `install.sh` → `installer/playce_installer.py` (interactive wizard: verify / repo / check / prepare / deploy / kubeconfig / status / contexts / reset), `installer/playbooks/prepare.yml`, `bundle.json` (Bastion, ports, asset sets, OS repos, clusters with nodes), `clusters/<name>/inventory/` (hosts.yaml, group_vars incl. air-gap `offline.yml` from the pinned release's sample with `files_repo=http://<bastion>:8080/offline-files`), `clusters/<name>/approved-design.json`, `bundle-manifest.json`, Korean `README.md`, `SHA256SUMS`, and for air-gap `assets/kubespray/<tag>/<arch>/k8s-<v>/…` and `assets/os/<key>/<arch>/repo.tar.gz`. No SSH keys, passwords, kubeconfigs or tokens are included. The DB (`installer_bundles`) only allows `installable=1` together with `state=READY` and a SHA-256.

Sprint 01 job states: `DRAFT → VALIDATING → PLAN_ONLY_NOT_READY_FOR_INSTALL` or `BLOCKED` (validation errors or `UNSUPPORTED` capability). Processing is synchronous inside the request; the state history is still persisted. The database enforces `bundle_installable = 0` and forbids `VERIFIED`/`INSTALLABLE` states with `CHECK` constraints.

Engine release (Kubespray): `design.engine_release` (mockup `kubesprayVersion`) is resolved against `catalog/kubespray-releases.json`. Empty or `승인 릴리스 미지정` → the pinned default (latest-1, currently `v2.31.0`). A tag or line inside the retained window (`v2.32.0`…`v2.27.1`) is accepted. Anything else → `BLOCKED`. A `kubernetes_version` whose minor is not shipped by the resolved release → `BLOCKED`. The plan records tag, commit SHA, role and retention policy, and `requirements.retention` states that every retained line must be kept by the Package Builder.

Install blockers (plan allowed, installation not): `ENGINE_RELEASE_NOT_VERIFIED`, `CAPABILITY_UNCONFIRMED`, `OS_RELEASE_UNRESOLVED`, `KUBERNETES_VERSION_NOT_PINNED`, `ARTIFACTS_NOT_RESOLVED` (always, until digests/checksums are resolved), `HA_API_VIP_UNRESOLVED`, `BASTION_UNASSIGNED`, `BASTION_HOST_UNRESOLVED`, `EXTERNAL_CSI_UNRESOLVED`, `NODE_ADDRESS_UNRESOLVED`, `NETWORK_SEGMENTS_UNDEFINED`, `CAPI_MANAGEMENT_UNRESOLVED`.

`storage_source.label` is `Bastion NFS (검증 전용)` whenever external CSI is unknown and the cluster selected the shared Bastion validation NFS.

Capability interface (`superbuildtiger.capabilities.CapabilityCatalog.evaluate`) returns `SUPPORTED` / `UNCONFIRMED` / `UNSUPPORTED`. The shipped catalog is empty and not release-pinned, so every combination is `UNCONFIRMED`.

Error body: `{"error": "<CODE>", "message": "...", "details": ...}`.

## 1. Entity endpoints

| Method | Route | Behavior |
|---|---|---|
| GET/POST | `/v1/customers` | Customer-scoped list/create (admin for create) |
| GET/POST | `/v1/customers/{customerId}/projects` | Projects for customer |
| GET/POST | `/v1/sites/{siteId}/bastions` | Shared Bastion; no required NIC |
| GET/POST | `/v1/services/{serviceId}/clusters` | Clusters for service |
| GET/PUT | `/v1/clusters/{clusterId}/draft` | Versioned planned spec, `ETag` for optimistic concurrency (implemented, §0; POST is an alias) |
| GET | `/v1/clusters/{clusterId}/revisions` | Planned/applied/observed and provenance |
| GET | `/v1/clusters/{clusterId}/diagrams?kind={big,hardware,network,software,interface}` | Cluster-first SVG; planned/observed source explicit |

## 2. Builder and upgrade

`POST /v1/build-plans` request:

```json
{
  "cluster_id": "prod-a",
  "spec_revision": "REV-0001",
  "operation": "install",
  "bundle_mode": "selected",
  "dry_run": true
}
```

Response (HTTP 202; implemented in §0 with synchronous processing. `spec_revision` accepts an integer or `"REV-0001"`):

```json
{
  "job_id": "JOB-000001",
  "state": "VALIDATING",
  "package_kind": "PLAN_ONLY",
  "bundle_installable": false,
  "links": {"self": "/v1/build-plans/JOB-000001"}
}
```

Future jobs: `GET /v1/build-plans/{jobId}`, `GET /v1/build-plans/{jobId}/events`, `POST /v1/build-plans/{jobId}/cancel` and `POST /v1/build-plans/{jobId}/approve` under role/permission checks. Use an auditable state machine, not client-calculated success.

Future statuses: `DRAFT, VALIDATING, BLOCKED, RESOLVING, FETCHING, VERIFYING, PACKAGING, VERIFIED, FAILED, CANCELLED`. `VERIFIED` is valid only if actual required files/images are present and checked; sample metadata-only planner always reports `PLAN_ONLY_NOT_READY_FOR_INSTALL`.

`POST /v1/discoveries` imports sanitized read-only assessment from approved context; `POST /v1/upgrade-plans` must check source version, engine certainty and backup/recovery policy before any executable upgrade is produced.

## 3. Delivery and execution

Future `POST /v1/runs` must specify an immutable verified bundle ID, cluster ID, expected kubeconfig context, approval ID and operation. Runner verifies requested target independently at the Bastion/CP1 and fails closed on mismatches.

A single API token must not grant access across customers. Bastion share eligibility requires both Customer ID and Site/authorized tenancy check.

## Sprint 03f additions

- `GET /v1/bundles` — every installer bundle the caller may see (all customers/clusters, newest first; `customer_name`, BUILDING jobs first).
- `GET /v1/catalog/engine-releases/kubespray` — each line adds `supported_os` (from the release README in the asset store, else the catalog
  default), `supported_os_source`, `asset_kubernetes_versions` (Kubernetes versions already packaged for air-gap).
- `GET /v1/workspace/mockup-v0.8` — customers add `siteId`, `projects[]`, `bundles`; bastions add `siteId`.
- Bundle readiness: `engine: kubeadm` is supported (air-gap only, Cilium only; `KUBEADM_MODE`, `KUBEADM_CNI`, `KUBEADM_ASSETS`).
  Kubeadm bundles use the Kubespray release catalog and asset sets; `bundle.json` clusters carry `engine` and a `kubeadm` block.
