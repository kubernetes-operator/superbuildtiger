# superbuildtiger — 에이전트 규칙

공통 규칙은 `/ai/AGENTS.md`(= `/ai/CLAUDE.md`)를 따른다. 이 파일에는 이 프로젝트에만 해당하는 내용만 적는다.

- 소유/프로필: company / k8s-app (Builder 웹 = k8s-app, 설치 번들 산출물 = device 릴리스 규칙)
- 목적: **Playce Kube** Kubernetes + Add-on 대화형 오프라인(에어갭) 설치 도구 — 설계·번들 생성·kubeadm 엔진·점검 보고서. vanilla Kubernetes 설치 도구가 아니다.

구현을 고치기 전에 `README.md`, `docs/01-product-requirements.md`, `docs/02-system-architecture.md`, `docs/06-security-and-safety.md`, `docs/07-acceptance-tests.md`를 읽는다.

## 불변조건
(원문 그대로 보존. 10개 모두 유효하다.)

1. Do not perform SSH, `ansible-playbook`, `kubectl apply/delete`, `helm install/upgrade`, `kubeadm`, `clusterctl`, OS modifications, firewall changes, or live downloads unless explicitly building the future reviewed Runner within an isolated test fixture and the task authorizes it. The server and dev tooling may *generate* installer bundles whose `install.sh` performs these steps, but only the operator runs them at the site (ADR 0006); offline assets and OS repositories come from the Builder (`superbuildtiger builder` / `serve --builder`), which runs only on an internet-connected build host (ADR 0007).
2. `Installer 생성` must be visible after Step 12 is confirmed. Separate draft **plan output** from verified offline **installable bundle**; do not label placeholder files installable. A bundle is `installable` only when every readiness blocker passes and (air-gap) every asset matches its SHA-256 (ADR 0006).
3. Kubespray is priority 1, kubeadm priority 2, Cluster API (CMP) priority 3. Keep engine-specific upgrade/patch/scale/recovery procedures independent.
4. Bastion is a shared Customer/Site management resource. Never assume one Bastion per cluster or require NIC/VLAN configuration for Bastion. Never put Bastion on workload data path. The optional Bastion NFS for *validation* is tagged as non-production.
5. Model multiple cluster NIC attachments with independent: network purpose, physical interfaces/bond, VLAN mode/ID, IP/CIDR, MTU, switch/port and routing. No slash-separated compound input field.
6. Customer and business hierarchy is Customer > Project > Site > Service > Cluster, all identifiers stable.
7. Do not hard-code upstream OS support or component combinations in UI; use *release-pinned* capability catalog and Playce verification flags.
8. All actions that can modify production require explicit target/context, immutable manifest, backups/rollback or recovery plan, approval, and revalidation. Unknown upgrades are blocked until read-only discovery and engine confirmation.
9. Tests must be meaningful and non-destructive. Do not invent performance benchmark results or asset sizes.
10. Never commit plaintext SSH keys, kubeconfigs, passwords, tokens, cert private keys, or customer secrets. Treat stored infrastructure information as confidential.

## 작업 범위와 금지
- **UI 기준선 보존**: `mockups/playce-installer-mockup-v0.8.html`(v0.8 목업 UI)을 보존한다. 현재 기본 화면은 `mockups/playce-builder-v0.9.html`이며 v0.8 화면은 `/mockups/playce-installer-mockup-v0.8.html`로 유지한다.
- UX 목업은 인터넷 없이 실행 가능해야 한다. 이전에 합의된 기능을 말없이 제거하지 않는다.
- **인증·인가 없이 개발 API를 localhost 밖으로 노출하지 않는다.**
- 초기 마일스톤은 계획 전용·비파괴로 유지한다(불변조건 1·8과 함께 적용).
- 시작 문서는 수정하지 않고 참조만 한다: [DEV_START_KO.md](DEV_START_KO.md), [START_HERE_KO.md](START_HERE_KO.md), [docs/prompts/CODEX_START.md](docs/prompts/CODEX_START.md), [docs/prompts/CLAUDE_START.md](docs/prompts/CLAUDE_START.md).
- 최초 코딩 과제 이력: `docs/12-dev-sprint-01.md`(Sprint 01~03f 완료, 경과는 `docs/15-dev-log-sprint-01.md`). 결정 기록은 `docs/adr/`.

## 구조와 명령
- 검증: `make test` (네트워크 없이 실행되는 비파괴 테스트)
- 로컬 실행: `make serve` (loopback 전용)
- 배포: 현재 없음. 목표는 Helm 차트 `deploy/helm/superbuildtiger` (docs/STATUS.md 참고)
