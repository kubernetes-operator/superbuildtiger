# ADR-0001 — Decouple Installer from Deployment Engine
Status: Accepted in planning.

Kubespray first; kubeadm and Cluster API adapters later. Common desired configuration, validation and UX; engine-specific bootstrap, patch, scale, upgrade and recovery. No direct Kubespray variable reliance in normalized domain model.
