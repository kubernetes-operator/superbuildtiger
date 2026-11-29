# 07. Acceptance criteria and test scenarios

| Test ID | Scenario | Expected result |
|---|---|---|
| AT-001 | Finish wizard Step 12 | Visible `Installer 생성` build review CTA, not diagrams only |
| AT-002 | Alter a previously completed answer | Edited data persists; build must be recalculated |
| AT-003 | Add second cluster for one customer | Both reference same Bastion ID without repeated NIC entry |
| AT-004 | Add second customer with same cluster name | No collision because customer IDs differ |
| AT-005 | Add API/External/Data/Backup network each with different NIC and VLAN | Node mappings separate, no `/` compound fields |
| AT-006 | HA with missing API VIP/LB | Can draft/build plan; blocks deployment preflight |
| AT-007 | Single-node profile | No incorrect 'HA' claim and correct CP/worker co-location |
| AT-008 | Dedicated Network/Infra nodes | Regular application workloads excluded; critical DaemonSet exception documented |
| AT-009 | Air-gap selective package, two OS arches | Only required architecture/deps included, checksum verified, no accidental remote calls |
| AT-010 | Customer unknown external CSI | Plan can be saved; test NFS allowed and benchmark labeled non-production |
| AT-011 | Missing registered customer version | Upgrade requires discovery; no executable upgrade package allowed |
| AT-012 | Kubespray vs kubeadm/CAPI | Shared data preserved; engine-specific lifecycle independent |
| AT-013 | API/WAN/Storage outage simulation | Builder not runtime dependency; accurately bound system availability |
| AT-014 | Runner context/cluster mismatch | Fails closed; explicit confirmation required |
| AT-015 | Performance test | No invented results; standard vs max explicit approval and test tool metadata |
| AT-016 | Manual residual test resources | Remain after test; final report includes cleanup inventory |
| AT-017 | 5 diagrams | Cluster-first topology, real interfaces distinguished, Bastion only management + optional labeled NFS test exception |
| AT-018 | Saved/Applied/Observed config difference | Correct source/time/values shown, no silent overwrite |
| AT-019 | Certificate renewal | Check expiry; approved engine-specific renew, verify API/quorum and rollback plan |
| AT-020 | Build-plan prototype | Metadata and requirements produced; no assets fetched; `install` refused |
| AT-021 | Cross-customer search and actions | RBAC enforced on backend and exports, not merely frontend filter |

## Tests supplied now

`python3 -m unittest discover -s tests -v` checks parser validation, isolation rules, independent engine status, plan contents, install refusal, and no-network behavior. HTML UX is tested with Playwright if Chromium is available to the developer (see `scripts/test_mockup.py`).

## Go/no-go before live Kubernetes integration

Gate 1: deterministic spec schema + protected customer metadata and audit.
Gate 2: reproducible release-specific Kubespray content, OS list and complete offline dependency catalog.
Gate 3: SSH and network Preflight dry-run with opt-in, approval and isolation.
Gate 4: end-to-end test on disposable CI cluster including failure/restore and signed bundle checks.
Gate 5: pilot in an approved non-production environment, external security review, operator runbook and support plan.
