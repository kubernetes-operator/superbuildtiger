# Sprint 01 — 고객 자산 관리, 대화형 설계 저장, Installer 생성 계획 API

개발 경로: `/ai/superbuildtiger`

## 목적과 제한

기존 Playce Kube Installer v0.8 목업을 실제 로컬 API와 연계하는 첫 번째 수직 기능을 구현한다. **실제 Kubernetes 설치, 업그레이드, SSH, 다운로드, OS 변경은 금지**한다. "Installer 생성" 버튼은 이 단계에서 실제 설치 번들이 아닌 **계획(Build Plan)** 만 생성한다. UI에 이 차이를 명확히 표시한다.

## 1. 우선 개발 순서

| 순서 | 작업 ID | 결과물 | 통과 기준 |
|---|---|---|---|
| 1 | S01-01 | 고객/사업/사이트/서비스/클러스터/공용 Bastion 데이터 모델과 SQLite 마이그레이션 | 고객 ID 기반 격리, Bastion 1:N 참조 |
| 2 | S01-02 | REST API 및 OpenAPI 문서 | 로컬에서 API로 CRUD 및 validation 수행 |
| 3 | S01-03 | 설계 JSON 저장, revision, optimistic locking | 새 revision 생성, 충돌시 409 반환 |
| 4 | S01-04 | Release-pinned capability validation 인터페이스 | 엔진별 지원/미확정/불가능 구분 |
| 5 | S01-05 | Step 12 확정 → Installer 생성 → Build Plan 상태 표시 | 12단계 완료 후 CTA 노출, 계획 JSON 다운로드 |
| 6 | S01-06 | 테스트 및 개발 로그 | 기능/권한/변경 회귀 테스트 통과 |

## 2. 데이터 모델 요구

- `Customer` → `Project` → `Site` → `Service` → `Cluster` 순의 식별 체계. 실제 Site와 Service의 관계가 다양할 수 있으므로 복합 FK/참조 규칙은 설계서에 기록하고 전역 고유 ID로 관리한다.
- `Bastion`은 Customer/Site에 속하고 여러 Cluster가 참조한다. NIC/VLAN 입력은 Bastion의 필수 속성이 아니다.
- 클러스터별 물리 네트워크는 `NetworkSegment`와 노드별 `NetworkAttachment`로 분리하고 NIC/Bond/VLAN/IP/CIDR/MTU/Switch/Port를 명시적 필드로 관리한다.
- `DraftRevision`, `BuildPlanJob`, `AuditEvent`를 별도 Entity로 유지한다.
- `planned`, `applied`, `observed`를 구분하되 이 스프린트의 `applied/observed`는 값이 없을 수 있다.
- 실사용 자격 증명, kubeconfig, SSH key, 토큰, 인증서 개인키를 저장하지 않는다.

## 3. 보안/인증의 현실적 처리

- **중요: 개발용 사용자 시뮬레이션 헤더를 인증으로 오인하지 않는다.** 1차 구현에서 인증 Provider가 없다면 HTTP 서버는 반드시 localhost(127.0.0.1)로 제한한다.
- 클라이언트가 보내는 customer_id만으로 접근을 허용하면 안 된다. 접근 제어는 서버에서 사용자 주체와 고객 권한을 검증하는 확장 가능한 인터페이스로 분리한다.
- 인증 연동 이전에는 단일 개발 테넌트만 쓰거나, 테스트에서는 명시적인 Fake Principal 의존성을 주입해 교차 고객 접근 거부를 검증한다.
- 바인딩을 0.0.0.0으로 바꾸거나 고객망에 노출하는 기능은 이번 스프린트의 범위 밖이다.

## 4. API 초안

`docs/11-api-contract.md`를 기반으로 구현하되, API 공백/충돌 발견 시 문서를 먼저 갱신한다.

- `GET /healthz` (개발 서버 상태)
- `POST/GET /v1/customers` (개발 테넌트 관리)
- `POST/GET /v1/clusters/{clusterId}/draft` (설계 저장 및 버전)
- `POST /v1/build-plans` (설계 검증 → PLAN_ONLY 상태와 job id)
- `GET /v1/build-plans/{jobId}` (작업 결과, 차단 조건, 요구 자산)
- `GET /v1/build-plans/{jobId}/download` (JSON 내려받기)

상태는 `DRAFT → VALIDATING → PLAN_ONLY_NOT_READY_FOR_INSTALL` 또는 `BLOCKED`로 시작한다. 실제 파일을 받지 않았으므로 `VERIFIED`, `INSTALLABLE` 표시 금지.

## 5. UI 고정 요구사항

기존 v0.8 HTML의 고객 관리, 다중 클러스터, 네트워크 다중 NIC/VLAN, 공용 Bastion, 12단계 Wizard, 설치 Runner 시뮬레이션, Upgrade Discovery 경로, 5가지 연결형 구성도를 회귀 없이 유지한다.

- 확정된 질문은 한 줄로 접고 현재 질문을 강조한다.
- 설계 완료 후 명확한 `Installer 생성` CTA를 제공한다.
- 고객/사업/서비스/클러스터를 항상 식별 가능하게 한다.
- IP, 외부 CSI 등 일부 값은 설계 단계에서 미정 가능하지만 현장 실행 전 blockers로 표시한다.
- Bastion의 운영 경로는 설치/업그레이드/kubectl이며 서비스 트래픽 경로를 통과시키지 않는다.
- 성능 관련 수치는 `기본 예시이며 실제 장비 성능에 맞춰 튜닝됩니다`로 안내하고 임의의 측정값을 만들지 않는다.
- Bastion NFS 기본 경로 `/playcecloud/data/nfsshare`; 검증 전용. 외부 CSI가 없을 때 결과에 `Bastion NFS (검증 전용)` 출처가 반드시 표시되어야 한다.

## 6. 검증 테스트 (필수)

1. `python3 -m unittest discover -s tests -v` 기존 테스트 회귀 통과.
2. 동일 고객, 동일 Site에서 2개 Cluster가 동일 Bastion 참조.
3. 다른 고객 Bastion 참조는 항상 거부.
4. 동일 노드에서 물리 NIC 2개 이상과 VLAN Segment 2개 이상 저장·복원.
5. 신규 고객을 저장해도 다른 고객의 목록에는 나타나지 않음.
6. OS 버전/이미지 Digest가 미확정이면 계획은 생성 가능하되 설치 가능한 패키지로 표시 불가.
7. CP 3대의 HA API VIP 미정은 설계 저장 가능하지만 설치 전 차단.
8. Step 12 확정 → 생성 화면 → 계획 API 응답 → 다운로드.
9. `install`, `upgrade`, `kubectl`, `ansible`, `ssh` 라이브 작업은 실행되지 않아야 한다.
10. 정식 API/테스트를 변경하면 README 및 API 계약 갱신.

## 7. 결과 보고 형식

- 변경 파일 목록 및 변경 요지
- 실행 명령/출력(실제 테스트 수)
- UI 스크린샷 또는 열 수 있는 URL
- 미완료/운영 위험 사항
- 다음 스프린트 착수 조건

**정의된 완료 상태:** 개발자가 로컬에서 실제 입력/저장/Build Plan 다운로드를 할 수 있으나 운영 클러스터와 고객 환경은 수정하지 않는다.
