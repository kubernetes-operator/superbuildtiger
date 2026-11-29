# 11. API contracts

> **Sprint 01 status (v0.0.9):** a subset is implemented as a **loopback-only development server** (`PYTHONPATH=src python3 -m superbuildtiger.cli serve`). See §0. Everything else in §1–§3 remains a proposed contract for the future authenticated backend. Do not expose these endpoints without server-side authentication/RBAC and audit.

## 0. Implemented in Sprint 01 (local development API)

Security model: binds to `127.0.0.1`/`localhost`/`::1` only (other addresses are refused at start-up); requests with a non-loopback `Host` header → `421`; writes require `Content-Type: application/json` (`415` otherwise) and a foreign `Origin` → `403`; no CORS headers are ever sent. There is **no authentication provider**: the server uses one explicit development principal (`dev-local`). Simulation headers are not accepted as identity. Authorization is evaluated server-side against `principal_grants` (the creator of a customer is granted `owner`); resources of customers the principal is not granted return `404`. Tests inject fake principals explicitly through `make_server(provider=...)`.

| Method | Route | Behavior |
|---|---|---|
| GET | `/healthz` | Server status, `mode=PLAN_ONLY`, `bind=loopback-only` |
| GET | `/openapi.json` | OpenAPI 3.0 document generated from the implemented routes |
| GET/POST | `/v1/customers` | List customers granted to the principal / create (code unique per tenant, `409` on duplicate) |
| GET | `/v1/customers/{customerId}` | Customer with child counts |
| GET/POST | `/v1/customers/{customerId}/projects` | Projects (code unique per customer) |
| GET/POST | `/v1/customers/{customerId}/sites` | Sites (name unique per customer) |
| GET | `/v1/customers/{customerId}/audit-events` | Audit trail (create/update/save/build/download/denied) |
| GET/POST | `/v1/projects/{projectId}/services` | Services (name unique per project) |
| GET/POST | `/v1/sites/{siteId}/bastions` | Shared Bastion (Customer/Site). NIC/VLAN fields are rejected with `422`; default NFS export `/playcecloud/data/nfsshare` |
| GET | `/v1/bastions/{bastionId}` | Bastion plus `referenced_by_clusters` (1:N) |
| GET/POST | `/v1/services/{serviceId}/clusters` | Clusters; `bastion_id` must belong to the same customer **and** site (`CROSS_CUSTOMER_REFERENCE` / `CROSS_SITE_REFERENCE`, `422`) |
| GET/PATCH | `/v1/clusters/{clusterId}` | Cluster with `hierarchy` ids, latest revision; PATCH `bastion_id`/`context`/`engine` |
| GET | `/v1/clusters/{clusterId}/draft` | Latest (or `?revision=N`) planned draft; `ETag: "N"`; includes `networks_normalized` restored from `network_segments`/`network_attachments` |
| PUT/POST | `/v1/clusters/{clusterId}/draft` | Save a **new immutable revision**. Requires `base_revision` (body) or `If-Match: "N"`; mismatch → `409 REVISION_CONFLICT` with `current_revision`. Body: `design` (normalized) **or** `format: "mockup-v0.8"` + `mockup_spec`. `confirmed: true` requires `wizard_step: 12`. Credential-like keys (`password`, `token`, `kubeconfig`, `private_key`, `ssh_key`, …) → `422`. Compound `/` in `interface`/`bond`/`vlan_interface` → `422`. Unresolved IP/VIP/CSI are allowed |
| GET | `/v1/clusters/{clusterId}/revisions` | `planned[]`, `applied` (null in Sprint 01), `observed` (null in Sprint 01) |
| POST | `/v1/imports/mockup-v0.8` | Explicit v0.8 browser-workspace converter: upserts customer (by code) → site → project → service → Bastion (by browser ref) → cluster and returns server IDs. Existing customer codes owned by other principals → `404` |
| POST | `/v1/build-plans` | Validates a **Step-12-confirmed** revision (`409 DRAFT_NOT_CONFIRMED` otherwise). `operation` must be `install` (`OPERATION_NOT_AVAILABLE` otherwise), `dry_run` must be `true` (`LIVE_EXECUTION_REFUSED`). Returns `202` + `Location` |
| GET | `/v1/build-plans/{jobId}` | `state`, `history`, `errors`, `install_blockers[]`, `capability`, `storage_source`, `required_assets`, `performance_note` |
| GET | `/v1/build-plans/{jobId}/download` | `Content-Disposition: attachment` JSON with `plan`, `requirements`, `approved_spec_snapshot`; `package_kind=PLAN_ONLY`, `bundle_installable=false` |

Sprint 01 job states: `DRAFT → VALIDATING → PLAN_ONLY_NOT_READY_FOR_INSTALL` or `BLOCKED` (validation errors or `UNSUPPORTED` capability). Processing is synchronous inside the request; the state history is still persisted. The database enforces `bundle_installable = 0` and forbids `VERIFIED`/`INSTALLABLE` states with `CHECK` constraints.

Install blockers (plan allowed, installation not): `CAPABILITY_UNCONFIRMED`, `OS_RELEASE_UNRESOLVED`, `KUBERNETES_VERSION_NOT_PINNED`, `ARTIFACTS_NOT_RESOLVED` (always, until digests/checksums are resolved), `HA_API_VIP_UNRESOLVED`, `BASTION_UNASSIGNED`, `BASTION_HOST_UNRESOLVED`, `EXTERNAL_CSI_UNRESOLVED`, `NODE_ADDRESS_UNRESOLVED`, `NETWORK_SEGMENTS_UNDEFINED`, `CAPI_MANAGEMENT_UNRESOLVED`.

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
