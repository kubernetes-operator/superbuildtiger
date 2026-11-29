# 09. Decisions required before operational implementation

| Question | Proposed default | Who should approve |
|---|---|---|
| Web console stack | Browser UI + backend API, optional TUI for Runner | Product owner / R&D |
| Database | SQLite for isolated demo; PostgreSQL for multi-user production | Development & Ops |
| Runner binary packaging | Pinned Python/Go runtime per OS/arch; no download required in airgap | Kubespray/DevOps |
| Verified OS release pairs | Upstream support visible, Playce verified subset only | Kubernetes group |
| Auth/SSO and RBAC | Customer-scoped roles, no shared credentials | Security/Product |
| License & image redistribution | Approved allowlist and provenance; no assumption all images redistributable | Legal/security |
| Package encryption and transfer | Signed checksums + optional offline encryption | Security/Product |
| Registry/Repository in customer environment | Customer-owned endpoints or explicit managed local mirrors | Ops/customer |
| Single-node production support | Flag non-HA + separate SLA | Product/Sales |
| Bastion NFS test exception | Optional 5GiB validation-only, never production-default | Kubernetes/Customer |
| API VIP / Gateway IP assignment | Draft may defer; enforce preflight before required operation | Kubernetes/Network |
| Certificate auto-renew | Approved per certificate type and engine, quorum aware | Kubernetes/Customer |
| Max performance test | Explicit approval, isolated scope and IO/network caps | Customer/Support |
| 5 diagrams granularity | Cluster first; physical port details only when known | Product/Customer |
| Multi-cluster shared Bastion boundaries | Within Customer/Site; cross-customer off by default | Security |
