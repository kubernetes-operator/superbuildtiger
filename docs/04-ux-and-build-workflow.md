# 04. Wizard → Installer generation → Runner UX

## 1. Mandatory missing step fixed in v0.8

**Previous v0.7 behavior (verified by inspecting HTML):** on Step 12 the `확정 · 구성도 및 구축정보 보기` button navigated to diagrams. There was **no dedicated 'Installer 생성' button or generation view**. This was a functional UX gap, not a misplaced button.

**New v0.8 behavior:**

1. At Step 12, show `확정 · Installer 생성 화면으로 →` instead of only diagrams.
2. On confirmation, collapse prior questions, set the current cluster's completion flag, and open **Installer 생성** review.
3. Show key selections (Customer/Project/Site/Service/Cluster, engine/OS, nodes, networks, storage, add-ons, Bastion ref, release) and **readiness by stage**.
4. Present primary CTA `Installer 생성 (목업)` and secondary `설계 명세 다운로드`.
5. Simulate a run through `VALIDATE → RESOLVE → FETCH → VERIFY → PACKAGE → READY (DEMO ONLY)` and show a mock console and handoff to Runner preview. There are no real artifacts; only JSON planning can be downloaded.
6. The creation view persists as a navigation item; it must not disappear when the user changes customer or cluster. Changing spec invalidates previously simulated generation.

## 2. Lifecycle gating (distinct requirements)

| Stage | Missing information allowed? | Blocking rules |
|---|---|---|
| Draft (Wizard) | Yes | Invalid types and identity collisions |
| Build **plan** | Yes | Must know target customer/cluster, engine and target OS family/architecture |
| Offline bundle generation | Limited | Must resolve version pin, release-specific dependencies, licenses, size, digests and offline completeness |
| Actual deployment | No for required runtime fields | Target host/SSH/API route, node IP/roles, HA API VIP/LB for HA, OS credential refs, registry reachability etc. |
| External service exposure | Gateway address may be deferred | Gateway LB/IP/route/TLS validated before exposure |
| Performance max test | No | Scoped target approval, concurrency/IO caps, isolation, cleanup policy and storage provenance |

Never confuse **Generated Plan** with **verified installer bundle**.

## 3. UI narrative for the developer

- Left navigation: `고객·사업 관리`, `대화형 설계`, `Installer 생성`, `업그레이드 패키지`, `실행 화면`, `멀티 클러스터`, `고객 구성도`, `구축 정보`, `변경 비교`, `검증 계획`.
- Top: current customer selector, project name, current cluster tab, engine badge, context.
- Current step: highlighted input; completed questions collapse into single-line summaries, editable.
- Step tracker: compact line with numbers only and small current-step label.
- Final step: generation button, not a hidden link. Build panel shows status, blockers, manifest and package contents when real backend arrives.
- Runner screen must show `cluster_id`, `context`, Bastion or CP1, operation (`install/upgrade`), change approval, status, safe stop/resume, audit ID. No connectivity until the user explicitly starts real execution in a future release.

## 4. Upgrade UX

**Known**: customer workspace → cluster → as-built revision + observed snapshot → target → plan/diff → generate upgrade package.

**Unknown**: download **read-only discovery** script → user runs on approved Bastion with a chosen context → sanitized JSON import → confirm engine and platform → compatibility check → package plan. Missing engine is a BLOCKED state; do not infer from pod labels alone.

## 5. Diagrams UX

Big Picture (all relevant clusters, not Bastion-centered) plus 4 per-cluster diagrams. Network graph shows actual proposed switch/firewall/L4 and NIC/VLAN edges and separate overlay/logical path. Bastion occupies a small *management* box, dashed edges only; optional Bastion NFS edge appears solely when validation-only NFS is selected. Distinguish Planned, Applied and Observed line styles.
