# ADR-0004 — Installer owns OS baseline reproducibility
Status: Accepted in planning.

The installer (not a separate OS team) is accountable for reproducible approved OS changes on install, reinstall, scale-out. OS baseline profiles distinguish OS/kernel/node roles. Record before/after and package snapshots; do not weaken security controls as generic workaround.
