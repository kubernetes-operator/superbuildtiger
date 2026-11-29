# 03. Data model and configuration source of truth

## 1. Business hierarchy

`Customer (customer_id) → Project (project_id) → Site (site_id) → Service (service_id) → Cluster (cluster_id)`.

IDs must be stable; names are display labels. A customer may contain many sites, projects and independent services. A site may contain multiple Bastions; a Bastion can be referenced by multiple clusters **inside its permission boundary**. Do not globally dedupe Bastion simply by host/IP, because IP may overlap across isolated customer networks.

## 2. Essential domain entities

| Entity | Key fields | Notes |
|---|---|---|
| Customer | id, code, name, status | Names may change; code unique within tenant |
| Project | id, customer_id, name, build_year | Project-specific contractual context |
| Site | id, customer_id, name, zone | Physical location and connectivity boundary |
| Service | id, project_id, name, env | Business application service reference |
| Bastion | id, customer_id, site_id, host_fqdn, purpose | Shared 1:N, host may be `null` until preflight; no mandatory NIC definition |
| Cluster | id, service_id, site_id, engine, `bastion_id`, design | Each cluster own identity, spec, version, context |
| PhysicalNetwork | id, purpose, vlan_mode, vlan_id, subnet, gateway, mtu | Multiple per cluster, one purpose may have many segments |
| NodeNICAttachment | node_id, network_id, interface, bond, vlan_interface, switch, port, ip_cidr | Explicit separate fields; no slash-separated text |
| Artifact | name, media_type, version, url, sha256/digest, size | Built and verified offsite, never just a tag |
| Bundle | id, cluster_spec_revision, release_tag, assets, checksum | Immutable verified output |
| BuildJob | id, target cluster(s), state, logs, blockers | Durable status for asynchronous build queue |
| ObservedSnapshot | source, timestamp, cluster_id, version, inventory | Actual cluster state; no secret material |
| ChangeRecord | before, after, reason, approver, timestamp | Planned vs applied vs observed comparison |

## 3. Normalized planning spec

`specs/examples/ha-airgap.json` is a self-contained *example* for the Python planning prototype. It references one customer and shared Bastion by ID. Production schema will separate relation tables and immutable revisions.

Three distinct facts must be visible everywhere:
- **Planned**: user-selected desired configuration.
- **Applied**: verified configuration deployed by a specific bundle/Runbook.
- **Observed**: actual cluster discovery and metrics snapshot.

One must never silently overwrite another.

## 4. Import from old v0.7 HTML mockup

The existing v0.7 HTML uses `specObject()` and browser localStorage, not the normalized backend JSON schema. Build an explicit versioned import converter in M1; don't pretend it is API-compatible. Old model fields include `customerId`, `bastionRef`, `physicalNetworks[].nodeAttachments`, and cluster-level properties. Map these to normalized entities; reject unknown semantics with errors rather than dropping fields.

## 5. Configuration and secrets

GitHub only stores templates, schema, catalog, docs, manifest and application code. Never put actual kubeconfig, private keys, token/SSH material or customer-only infrastructure secrets in it. Use encrypted customer-scoped storage; logs and exports are sanitized. For airgap deployments, design portable key management and a transfer audit trail.

## 6. Sprint 01 SQLite implementation (`src/superbuildtiger/db.py`, migration v1)

Tables: `customers`, `principal_grants`, `projects`, `sites`, `services`, `bastions`, `clusters`, `draft_revisions`, `network_segments`, `network_attachments`, `build_plan_jobs`, `audit_events`, `schema_migrations`. All IDs are server-generated, globally unique (`CUS-…`, `PRJ-…`, `SITE-…`, `SVC-…`, `BST-…`, `CLU-…`, `JOB-…`); names/codes are labels with scoped uniqueness only.

Reference rules (enforced in `store.py`, not only by FK):

| Relation | Rule |
|---|---|
| Project → Customer | `projects.customer_id`; `code` unique per customer |
| Site → Customer | `sites.customer_id`; `name` unique per customer |
| Service → Project | `services.project_id`; `services.customer_id` denormalized from the project for scoped queries |
| Cluster → Service + Site | `site.customer_id` must equal `service.customer_id`. Site and Service are independent axes (a service may span sites; a site hosts many services), so the cluster carries both FKs |
| Cluster → Bastion (N:1) | `bastion.customer_id == cluster.customer_id` **always** (refused even for a principal that can see both customers) and `bastion.site_id == cluster.site_id`. Bastion has no NIC/VLAN columns |
| DraftRevision → Cluster | `(cluster_id, revision)` unique, immutable rows, `design_sha256`; optimistic locking by `base_revision` |
| NetworkSegment / NetworkAttachment | Projected per draft revision: segment = purpose, VLAN mode/ID, subnet, gateway, MTU, switch, routing; attachment = node, interface, bond, VLAN interface, IP/CIDR, MTU, switch, port (separate columns) |
| BuildPlanJob | `bundle_installable` constrained to 0; state restricted to `DRAFT/VALIDATING/BLOCKED/PLAN_ONLY_NOT_READY_FOR_INSTALL/FAILED` |
| Planned / Applied / Observed | Planned = `draft_revisions`; `clusters.applied_revision` and `clusters.observed_snapshot_id` exist but stay `NULL` in Sprint 01 |

The v0.8 browser converter (`importers.from_mockup_v08`) maps known fields to the normalized design. Hierarchy fields are ignored in favor of server entities; other fields are preserved under `design.ui_extra`, and unknown ones produce a converter notice. It does not drop fields silently. Fully rejecting unknown semantics is deferred until the browser model is replaced by the API-native wizard.
