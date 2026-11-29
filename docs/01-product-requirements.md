# 01. Product requirements — SuperBuildTiger v0.8

## 1. Scope

The product is an interactive **Playce Kube installer factory** for a Kubernetes + validated add-on product, not Kubernetes itself. It must guide selection, preserve design details across many customers/clusters, resolve only the actual needed artifacts in an Internet-connected builder, and run at a mostly air-gapped customer site. Release readiness and engine lifecycle are independent of the human-readable topology.

## 2. Requirements

| ID | Priority | Requirement | Acceptance condition |
|---|---|---|---|
| PR-001 | P0 | 12-step guided conversation with compact progress and highlighted active input | Only active question expands; completed steps collapse, editable |
| PR-002 | P0 | **Installer 생성** button after confirmed Step 12 | On final confirmation, move to Build Review; CTA clearly visible; never silently redirect to diagrams |
| PR-003 | P0 | Generate *build plan*, choose bundle type, then verified installer after dependency collection | Preview + readiness states; no false 'ready' status |
| PR-004 | P0 | Kubespray first, kubeadm and CAPI pluggable in subsequent phases | Common normalized model, engine-specific adapters, capability catalog |
| PR-005 | P0 | Any OS supported by pinned Kubespray release selectable, with verification status | Upstream supported vs Playce verified visibly distinguished; warnings and unsupported gating |
| PR-006 | P0 | Bastion/CP1 Runner placement | Bastion default, CP1 risks explicit |
| PR-007 | P0 | Single node, CP3+Worker2 HA default, scale-out, dedicated Network/Infra Nodes | Affinity/Taint/Admission strategy with system workload exceptions |
| PR-008 | P0 | Online / Air-gap, selective and incremental packaging | Exact image digests, file SHA256, chart version, arch + OS repo per target |
| PR-009 | P0 | Customer/Project/Site/Service/Cluster identity and histories | Internal stable IDs, independent config versions, customer-scoped search |
| PR-010 | P0 | Shared Bastion per customer/site; 1:N cluster reference | No repeated Bastion NIC fields; changing host updates references |
| PR-011 | P0 | Multiple physical networks and per-server NIC/bond/VLAN mapping | Independent fields + physical switch/port, subnet, MTU and layer-3 gateways |
| PR-012 | P0 | Add-on through Monitoring, Helm first, optional future Add-ons | Versions per release and dependency contracts |
| PR-013 | P0 | OS baseline reproducibility and change report | Same approved baseline on install/reinstall/scale-out; drift evidence |
| PR-014 | P0 | API VIP/LB and Gateway address configurable at correct time | Draft may omit; install preflight blocks missing HA endpoint; external Gateway required only at public exposure |
| PR-015 | P0 | Install validation and performance test suite | Measured functional/throughput/latency/CSI outputs; no benchmark numbers invented |
| PR-016 | P0 | CSI unknown and optional Bastion NFS test PVC | Default export `/playcecloud/data/nfsshare`; validation PVC default 5 GiB; report 'Bastion NFS (validation-only)' |
| PR-017 | P1 | Multi-cluster contexts/observability, wrong-context protection | Separate kubeconfigs + explicit target confirmation on writes |
| PR-018 | P1 | Certificate expiry watch and approved rotation | Per certificate source/CA/policy; no blanket unsafe rotation |
| PR-019 | P0 | Upgrade bundle from known saved customer | Snapshot current observed inventory + release diff; engine-specific runbook |
| PR-020 | P0 | Upgrade from unknown customer | Non-destructive discovery kit; human engine confirmation; upgrade blocked pending full assessment |
| PR-021 | P0 | 5 customer diagrams, **cluster-centric** | Big picture; hardware server-wise; network actual equipment/flows; software server-wise; interfaces control/data/Gateway; Bastion management-only |
| PR-022 | P0 | Product changes tracked in Git tags / external registries | Repo holds configs, docs, manifests; binary/OCI assets external with immutable IDs |
| PR-023 | P0 | Project import/export and planned/applied/observed configuration | Round-trip JSON; diff view; no secrets in exports |
| PR-024 | P1 | UI accessible in air-gapped environment; optional TUI | Works without external CDNs; Runner need not depend on builder availability |
| PR-025 | P1 | CP OOM prevention / network and CSI environment tuning | Resource preflight and profile-based suggestions, never impossible 'zero OOM' guarantees |
| PR-026 | P1 | Failure recovery/retry, status and audit logging | Idempotent steps, checkpoints, explicit retry scope, no blind replay |
| PR-027 | P1 | Customer guide app handoff | Provide post-install templates / as-built and link to KubeOps (future integration) |

## 3. Product workflows

### 3.1 New installation
1. Choose customer / project / site / service / cluster (existing or new).
2. Select Kubespray (initial), OS, arch, node role/profile, network including explicit physical attachments, storage, add-ons, tuning, certificates and validation.
3. After final question, show **Generate Installer** CTA and build review. Allow unresolved *site values* in draft but show blockers by lifecycle stage.
4. Resolve dependencies for pinned engine, versions, architecture and selected add-ons; calculate known sizes and mark unknown sizes as unknown.
5. Create signed/hashed, verifiable release bundle (future), not a blind archive; hand off to customer Runner.
6. Runner shows target/context, checks assets, preflight, baseline, engine execution, Helm installs, validation, completion report. Keep test resources until user removes them; terminate active load tests.

### 3.2 Upgrades
- Known customer: registered config and manifest → read-only observed state → diff → support matrix → plan → bundle → approved engine-specific execution.
- Unknown customer: standalone read-only discovery utility → sanitized JSON → human confirms installation engine, OS baseline, cluster specifics → compatibility → planned package. No upgrade generated as executable without sufficient evidence.

### 3.3 Multi-cluster
- Customer may have multiple projects and sites, services and clusters.
- Shared Bastion 1:N per customer/site. Bastion can switch kubeconfig contexts but must not be traffic dataplane.
- Each cluster owns its own release, OS/Network/Storage profiles, credentials reference, diagram set, build history and support status.
- Bundle may be generated for one cluster or fleet set only after separate per-cluster compatibility and risk decisions.

## 4. Explicit exclusions from first development milestone

- No live Kubernetes deployment, OS modifications, or remote SSH in M0 prototype.
- No auto-deletion of validation PV/PVC, no interpretation of benchmark examples as measurements.
- No full support promise for all upstream OS+Add-on combinations.
- No production-grade automatic certificate renewal until per-CA policy, quorum and rollback tests pass.
- No automatic unsupported migration between Kubespray, kubeadm and CAPI just because configs look similar.
