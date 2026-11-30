# ADR 0005 — Kubespray release pin and retention policy

Status: accepted (2026-11-29, product owner instruction)

## Decision

- Unit: Kubespray **minor release line** (`2.31`, `2.30`, …), represented by the latest patch tag of each line.
- **Default pin = latest line − 1.** New designs that do not choose a release resolve to it.
- **Retention = latest … latest−5 (6 lines).** The Package Builder must keep offline assets for every retained line, not only the pinned one. Designs may explicitly select any retained line.
- Anything outside the retained window is refused at planning time (`BLOCKED`). Upgrades of older clusters go through read-only discovery (separate future flow).
- Versions live only in `catalog/kubespray-releases.json` (tag, commit SHA, publish date, Kubernetes default/minors). UI and code compute the pin and window from that file, never from hard-coded constants.

## Snapshot (retrieved 2026-11-29 from upstream git tags)

| Role | Line | Tag | Default Kubernetes |
|---|---|---|---|
| latest | 2.32 | v2.32.0 | v1.36.4 |
| **pinned-default** | 2.31 | v2.31.0 | v1.35.4 |
| retained | 2.30 | v2.30.0 | v1.34.3 |
| retained | 2.29 | v2.29.1 | v1.33.7 |
| retained | 2.28 | v2.28.1 | v1.32.8 |
| retained | 2.27 | v2.27.1 | v1.31.9 |

## Consequences

- Release metadata is upstream data only: `playce_verified=false`, so every plan carries `ENGINE_RELEASE_NOT_VERIFIED` and `CAPABILITY_UNCONFIRMED` until Playce verification results are recorded.
- When upstream publishes a new line, update the catalog file. The pin and window shift automatically, which changes the default for new plans. Existing plans keep their recorded tag and commit.
- Kubernetes minors for v2.27.1 were not extracted (file layout differs) and are `null`. The Kubernetes-minor compatibility check is skipped for that line until it is filled in.
