# 08. Development roadmap and ownership

## M0 — handoff (this package)
- Reviewed v0.7 HTML UX preserved and augmented to v0.8 with explicit generator entry point.
- Documents, normalized JSON examples, safe Python planner skeleton and tests.
- No operational install implementation.

## M1 — product backend and configuration model
Deliver schema migration, customer/project/site/service/cluster/Bastion relational model, customer-scoped backend RBAC, wizard API, versioned draft snapshots, readiness checks, UI-based `Installer 생성` **plan** job, job status and audit trail. Preserve old v0.7 import via versioned converter.

## M2 — approved Kubespray installation generation
Deliver release-pinned Kubespray adapter, real upstream OS capability import, inventory/Group Vars mapping, OS baseline/CP1 safeguards, dependency resolution including OS repo and Helm Hook/Init images, fully offline pinned Ansible/Python environment, artifact verification and signed bundle, customer-site Runner with dry-run and real preflight; tested only in disposable environment first.

## M3 — installation validation and lifecycle
Deliver Helm Add-on baseline through monitoring, CNI/CSI network-specific profiles, certificate management, exact stage execution receipts, functional/performance tests with storage provenance, no auto-delete, cluster-centered 5 diagrams from planned and observed state, customer guide app handoff, multi-cluster read-only status from kubeconfig.

## M4 — upgrades
Known customers use planned+observed comparison and engine lifecycle runbooks. Unknown clients receive approved read-only `discovery` kit with sanitized JSON import and no automatic engine assumption. Provide full/delta upgrade packages only when source and target compatibility are verified.

## M5 — second and third engines
- kubeadm: separate bootstrap/runtime/OS preparation implementation and validation cases.
- CAPI: CMP integration, Management Cluster and Provider support matrix; no claim of support without provider-specific test.

## Parallel workstreams

| Workstream | Primary | Dependencies |
|---|---|---|
| Product owner/UX | Playce Kubernetes | sign off 12-step workflow, CTA, customer diagrams |
| Backend/config | R&D or development team | approved data model + RBAC |
| Kubespray/runtime | Kubernetes group | release compatibility and OS baselines |
| Artifact pipeline | DevOps/development | registries, image digest, package signing |
| CAPI/CMP | CMP development partner + Kubernetes | provider compatibility and contracts |
| Validation & guide | Kubernetes + KubeOps | test criteria and metrics source |

## First Codex sprint (small and safe)

1. Import schemas and fixtures; add validated CRUD routes using a local SQLite DB for customer/project/site/service/cluster/Bastion with permissions checked server-side (no real credentials).
2. Build formal `resolve(spec)` interface and mocked resolver that records *unknown* sizes, refuses missing digests for an installable bundle.
3. Replace v0.8 mockup's client-side simulated CTA with an authenticated build-plan API call; render states from server events.
4. Add Playwright UX regression tests and end-to-end no-network tests.
5. Do not attempt live Kubespray installation in this sprint.
