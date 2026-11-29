# ADR-0002 — Bastion is shared management resource
Status: Accepted in planning.

Bastion is Customer/Site owned, referenced by one or many clusters. No mandatory Bastion NIC input; only management connection/host and runtime reachability test. Installation/upgrade/kubectl only; Bastion not traffic dataplane. Validation NFS is an optional non-production exception, labeled in diagrams and benchmarks.
