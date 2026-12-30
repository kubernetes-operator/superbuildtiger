> **개발 인계 v0.9:** `/ai/superbuildtiger`에서 처음 시작한다면 [DEV_START_KO.md](DEV_START_KO.md)와 [Sprint 01](docs/12-dev-sprint-01.md)을 먼저 확인하세요. 기존 Installer UI 목업은 v0.8이며 이번 인계에서는 디자인을 다시 변경하지 않았습니다.

# SuperBuildTiger — Playce Kube Interactive Installer

**Development handoff, v0.8 / planning-approved candidate.** Target path on the developer's host: `/ai/superbuildtiger`.

> This repository is **NOT an operational Kubernetes installer**. It contains a reviewed UX mockup, a reproducible **planning-only** command-line prototype, API/data design, release and security policies, acceptance tests, and a Codex/Claude task breakdown. No SSH, OS changes, image downloads, Helm installations, or Kubernetes modifications are implemented here.

## What is Playce Kube?

Playce Kube is the company's packaged Kubernetes distribution (Kubernetes plus validated networking/storage/monitoring add-ons and tuning). SuperBuildTiger is the **installer builder and execution experience** for that product, not the product itself.

## Confirmed decisions

- **Kubespray first**, independent kubeadm adapter second, CMP/Cluster API adapter third. Lifecycle procedures stay engine-specific.
- Build on an Internet-connected **Package Builder**, install at an Internet-restricted customer site via a **portable Runner** on Bastion (preferred) or Control Plane 1 (restricted mode).
- Shared Bastion **belongs to Customer/Site**, not to each cluster. Multiple clusters refer to the same Bastion ID. No Bastion NIC topology is requested by default; manage only its host/connection reference and preflight reachability. Management/installation paths only; never route ordinary application traffic through Bastion. Optional test-only Bastion NFS is explicitly identified as a separate exception.
- Customer > Project > Site > Service > Cluster; use immutable internal IDs, never names as unique identifiers.
- Workloads: single-node or CP3/Worker2 HA by default, scalable, optional dedicated Network/Infra nodes; permit unavoidable system DaemonSets on dedicated nodes.
- OS baseline owned by installer and reproducible across install, expand and reinstall; record actual changes.
- Air-gap by default, online optional. Resolve assets for **selected** options only. Git tags and release manifests in source control, container images/file binaries in independent registries/repositories.
- On completion of 12-step Wizard, show a **prominent 'Installer 생성' CTA** leading to build review, blockers, simulated generation, and handoff to Runner preview. This is the explicit v0.8 UX correction.
- Upgrade from saved Playce data or unknown external state via **read-only discovery package**; never call a package executable without compatibility checks.
- Customer diagrams: cluster-centered Big Picture, per-server Hardware, switch/NIC/VLAN/physical-logical Network, per-server Software, service/control/management Interfaces. Bastion is a small management endpoint only.

## Start here

```bash
# On developer server, after unpacking into /ai/superbuildtiger
cd /ai/superbuildtiger
python3 -m unittest discover -s tests -v
PYTHONPATH=src python3 -m superbuildtiger.cli validate specs/examples/ha-airgap.json
PYTHONPATH=src python3 -m superbuildtiger.cli build-plan \
  specs/examples/ha-airgap.json --output ./out/demo
# open mockups/playce-installer-mockup-v0.8.html in a browser (static, no backend)
```

### Local planning API + UI (Sprint 01)

```bash
# 1) Create the first account yourself (interactive prompt; the password is never passed on the command line)
PYTHONPATH=src python3 -m superbuildtiger.cli user add <username> --role admin --users-file var/auth/users.json
# 2) Run the loopback-only server
PYTHONPATH=src python3 -m superbuildtiger.cli serve --port 8765 --db out/superbuildtiger-dev.sqlite3 --users-file var/auth/users.json \
  --assets-dir var/assets --bundles-dir out/bundles
# or: make serve
# UI:      http://127.0.0.1:8765/            (login → server-authoritative workspace)
# OpenAPI: http://127.0.0.1:8765/openapi.json
# Remote dev server: ssh -L 8765:127.0.0.1:8765 USER@DEV-SERVER
```

- **Login**: password file (`var/auth/users.json`, chmod 600, PBKDF2-SHA256, gitignored). Policy: ≥8 characters, 3 of 4 character classes, 90-day expiry, last 5 passwords not reusable, 5 failures → 15-minute lock, 30-minute idle / 8-hour maximum session. Manage accounts with `superbuildtiger user add|passwd|disable|enable|list`.
- **Authorization**: `admin` sees every customer; `user` sees only granted customers (`owner`/`editor`/`viewer`).
- **Server is the source of truth**: after login the UI loads the server workspace (server IDs) and autosaves edits as immutable draft revisions. Conflicting edits get `409` plus a choice: reload or save as a new revision. Browser-only designs can be migrated on first login.
- **Kubespray releases**: `catalog/kubespray-releases.json`. The default pin is latest-1 (`v2.31.0`), and the retained lines are latest..latest-5 (`v2.32.0` … `v2.27.1`). See `docs/adr/0005-kubespray-release-policy.md`.
- **Builder → Air-gap installer (ADR 0006/0007)**
  1. *Build (internet environment)*: `PYTHONPATH=src python3 -m superbuildtiger.cli builder build --release v2.31.0 --os ubuntu-24.04` (or `make build-assets`, or start the server with `--builder` and press **인터넷 빌드 실행** in the UI). It collects the Kubespray source, runner image, all binaries and images of the release, and an offline OS package repository (full dependency closure) into `var/assets`.
  2. *Generate (web UI)*: in `Installer 생성` → **설치 번들 생성**, enter nodes (name/IP/role), SSH user, Bastion address/OS, optionally add other clusters of the same site, check readiness, approve the not-yet-Playce-verified release, generate, then download (or copy from the server path).
  3. *Install (air-gap site, deploy server/Bastion)*: `tar -xf playce-kube-*.tar && cd playce-kube-* && sudo ./install.sh`. The interactive CLI verifies the bundle, sets up the file/OS repository (nginx :8080) and registry (:5000), then per cluster reviews settings, tests IP/SSH/sudo/OS/resources/repo reachability, installs packages and tunes nodes, runs Kubespray, and merges kubeconfig so you switch with `kubectl config use-context <cluster>`.
- **Build Plan**: still available as a review document (`PLAN_ONLY_NOT_READY_FOR_INSTALL` / `BLOCKED`).
- The server binds to loopback only (plain HTTP, no TLS yet). The SQLite store is **not encrypted** (backlog). Opened as a static file, the mockup still runs offline in simulation mode.
- API reference: `docs/11-api-contract.md` §0. Sprint log and backlog: `docs/15-dev-log-sprint-01.md`. Browser E2E: `NODE_PATH=<node_modules with playwright> bash scripts/run_e2e.sh`.

`build-plan` creates **metadata only**. It does not download images or produce a ready-to-install offline bundle. The server/CLI never install anything themselves (the bundle's `install.sh` is run by the operator at the site); see `docs/06-security-and-safety.md`.

## Documentation navigation

| Document | Content |
|---|---|
| `docs/01-product-requirements.md` | Product requirements and requirements traceability |
| `docs/02-system-architecture.md` | Builder/Runner/Adapter boundaries and deployment topology |
| `docs/03-data-model.md` | Customer/project/site/bastion/cluster schemas and lifecycle |
| `docs/04-ux-and-build-workflow.md` | Wizard, CTA, generation states and Runner UX |
| `docs/05-release-and-airgap.md` | Dependency resolution, Git tag, external artifact policy |
| `docs/06-security-and-safety.md` | Customer isolation, secrets, preflight and operational safety |
| `docs/07-acceptance-tests.md` | Test scenarios and go/no-go gates |
| `docs/08-delivery-roadmap.md` | Codex/Claude task plan and milestones |
| `docs/09-open-decisions.md` | Design decisions requiring product owner approval |
| `docs/10-ui-topology.md` | 5 cluster-centered architecture views |
| `docs/prompts/CODEX_START.md` | First Codex/Claude handoff prompt |
| `docs/adr/` | Accepted architectural decisions |

## Repository structure

- `mockups/` browser interactive v0.8 prototype. Opened statically, Installer generation is a simulation; served by `cli serve`, it produces Build Plans and installable Kubespray bundles through the local API.
- `src/superbuildtiger/` Python standard-library prototype: validation, build-plan generation, SQLite store (`db.py`, `store.py`), capability interface, v0.8 converter and loopback-only API (`api.py`).
- `specs/` normalized example configurations and JSON Schema.
- `catalog/` declarative sample engine/network/add-on categories. **No version has been certified by Playce yet**.
- `tests/` no-network tests for non-destructive behavior.
- `.github/` test workflow; no GitHub tag or remote changes performed.

## Publish and develop

1. Put this directory under `/ai/superbuildtiger` on your own development server.
2. Commit to your own private Git repository; review `AGENTS.md` before asking Codex/Claude to write deployment logic.
3. Use feature branches and signed/immutable releases once validated. Do not place customer secrets, kubeconfigs, certificates, and large OCI images in Git.
4. Begin milestone M1 (data model + Builder generated **plans**), then M2 (real Kubespray/offline resolution/runner) after release test gates are implemented.

## Official upstream sources (pinned **per release**, not `master` at runtime)

- Kubespray: https://github.com/kubernetes-sigs/kubespray
- Kubespray offline: https://github.com/kubernetes-sigs/kubespray/blob/master/docs/operations/offline-environment.md
- Kubernetes certificates: https://kubernetes.io/docs/tasks/administer-cluster/kubeadm/kubeadm-certs/
- Cluster API Book: https://cluster-api.sigs.k8s.io/

## 개발 규칙

- 프로젝트 규칙(불변조건): [AGENTS.md](AGENTS.md)
- 현재 상태·다음 작업: [docs/STATUS.md](docs/STATUS.md)
- /ai 공통 규칙: `/ai/CLAUDE.md`
