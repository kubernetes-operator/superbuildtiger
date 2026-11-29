# 02. Proposed architecture — independent Factory / Runner

## 1. System diagram (logical)

```text
              INTERNET-ENABLED BUILD ENVIRONMENT
 ┌───────────────────────────────────────────────────────┐
 │ Web Wizard & Customer Workspace                      │
 │   Customer → Project → Site → Service → Cluster       │
 │                    │                                  │
 │   Normalized Cluster Spec + Capability Validator      │
 │                    │                                  │
 │   Build Orchestrator: validate → resolve → fetch →     │
 │   verify → assemble → sign → catalog                   │
 │       ┌───────────┼─────────┬─────────────┐           │
 │   Kubespray      kubeadm    Cluster API   Add-on Helm │
 │   Adapter (P0)  (later)     CMP (later)    Catalog     │
 │                    │                                  │
 │  Git tag & manifest / external OCI, file repositories │
 └────────────────────┼──────────────────────────────────┘
                      │ portable bundle, checksums, proof
                 OFFLINE TRANSFER
                      │
    ┌─────────────────▼─────────────────────────────────┐
    │ Customer Site: Bastion (shared) OR CP1 (restricted)│
    │ Portable Runner / Release Manifest                 │
    │ select cluster → preflight → apply OS baseline     │
    │ → engine install → Add-on → validation → as-built   │
    └───────────┬───────────────────┬────────────────────┘
                │ management only   │ management only
             Cluster A            Cluster B
       CP / Worker / Gateway    CP / Worker / Gateway
                │                  │
       CUSTOMER SERVICE PATH DOES NOT USE BASTION
```

## 2. Modules and ownership

| Boundary | Module | Duties |
|---|---|---|
| Presentation | Wizard, customer workspace, diagrams | Guided questions, build CTA, configuration diffs, 5 diagrams |
| Domain | Customer/project/site/service/cluster/bastion, approved spec | Validation, configuration provenance (planned/applied/observed) |
| Compatibility | Release-pinned capability catalog | OS support, arch, CNI/CSI, Gateway, engine profiles |
| Engine | Adapter protocol | Kubespray inventory; later kubeadm init/join configs; later CAPI/CMP resources |
| Asset | Resolver/Collector/Manifest | OS package deps, OCI images, Helm chart dependencies incl. hooks, deltas |
| Build | Worker/Task queue + checkpoints | Deterministic build jobs, airgap archive, checksums, supply-chain provenance |
| Runtime | Portable Runner | Explicit target, authorized action, preflight, changes, status, audit, resume |
| Validation | Functional + optional max performance suite | Non-destructive pass/fail/unknown, source-labeled storage result |
| Reporting | Report/Topology/Guide App export | Cluster-centered diagrams, release/as-built, support and limitations |

## 3. Engine extension contract

Adapters implement (future):

- `capabilities(release_tag, platform, arch)` → compatible options and verified/experimental status.
- `validate(cluster_spec)` → errors/warnings.
- `dependency_descriptors(cluster_spec)` → image/chart/binary/OS package needs with provenance.
- `render_install_plan(spec)` → engine-specific inventory/config references.
- `preflight(spec, observed)` → evidence with pass/fail/deferred.
- `install/expand/upgrade/recover` → separate lifecycle procedures, not common algorithms.

The planning-only Python sample has a non-operational `render_plan` method; **no remote execution is implemented**.

## 4. Customer/Bastion design rules

- Customer and Site own Bastion references; clusters contain `bastion_id`, not copied IP/NIC fields.
- Shared Bastion host may change independently; at runtime verify accessibility/SSH/API/registry without configuring Bastion NIC.
- If Builder and Runner are unavailable later, installed clusters continue to run, subject to independent infrastructure availability.
- Bastion NFS optional: explicitly mark validation-only PVC and test scope; it is not a default production storage dependency, and any NFS traffic is a declared exception to management-only connectivity.

## 5. Data lifecycle

`draft → reviewed → package_plan → asset_resolved → bundle_verified → delivered → running → installed → observed → archived`.

Failed and blocked states are explicit. Build work must be resumable and idempotent; updating the spec creates a **new revision**, never silently changes an immutable delivered bundle.
