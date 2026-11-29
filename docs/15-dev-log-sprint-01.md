# 15. Sprint 01 개발 로그 (2026-11-29)

범위: `docs/12-dev-sprint-01.md` S01-01 ~ S01-06. 실제 설치/업그레이드/SSH/다운로드/OS 변경 없음.

## 구현 요약

| 작업 | 결과물 |
|---|---|
| S01-01 데이터 모델 | `src/superbuildtiger/db.py` (SQLite 마이그레이션 v1), 계층 Customer > Project > Site > Service > Cluster, 공용 Bastion(Customer/Site, 1:N), NetworkSegment/NetworkAttachment, DraftRevision, BuildPlanJob, AuditEvent, principal_grants |
| S01-02 REST API + OpenAPI | `src/superbuildtiger/api.py` (표준 라이브러리, loopback 전용), `/openapi.json`, `docs/11-api-contract.md` §0 |
| S01-03 설계 저장/revision/잠금 | 불변 revision, `base_revision` 또는 `If-Match`, 충돌 시 `409 REVISION_CONFLICT` |
| S01-04 Capability 인터페이스 | `src/superbuildtiger/capabilities.py` SUPPORTED / UNCONFIRMED / UNSUPPORTED. 기본 카탈로그는 비어 있으므로 항상 UNCONFIRMED |
| S01-05 Step 12 → Installer 생성 → Build Plan | 목업 끝에 API bridge 스크립트 추가 (기존 v0.8 코드 무변경). 서버로 실행하면 저장 → 확정 revision → `POST /v1/build-plans` → 상태/차단 조건/요구 자산 표시 → JSON 다운로드. 정적 파일로 열면 기존 시뮬레이션 유지 |
| S01-06 테스트 | `tests/test_sprint01_store.py`, `tests/test_sprint01_api.py`, `scripts/e2e_build_plan_ui.mjs` |

## Sprint 테스트 매핑 (docs/12 §6)

| # | 테스트 |
|---|---|
| 1 | `tests/test_plan.py` 8개 기존 테스트 회귀 통과 |
| 2 | `test_two_clusters_same_customer_site_share_one_bastion`, `test_import_is_idempotent_and_reuses_shared_bastion` |
| 3 | `test_other_customer_bastion_reference_always_refused` (같은 주체가 두 고객 권한을 가져도 거부), `test_bastion_other_site_of_same_customer_refused` |
| 4 | `test_two_physical_nics_and_two_vlan_segments_roundtrip`, `test_compound_slash_nic_value_rejected` |
| 5 | `test_new_customer_invisible_to_other_principals`, `test_customer_isolation_over_http`, `test_cross_customer_access_to_children_is_not_found` |
| 6 | `test_unresolved_os_release_and_digests_plan_but_not_installable` |
| 7 | `test_ha_without_vip_saves_but_blocks_install` |
| 8 | `test_step12_confirm_build_plan_and_download` (API) + `scripts/e2e_build_plan_ui.mjs` (Chromium 브라우저) |
| 9 | `test_full_flow_spawns_no_process_and_opens_no_outbound_socket`, `test_source_has_no_live_execution_primitives`, `test_live_operations_and_upgrade_refused`, CLI install/upgrade 거부 |
| 10 | `test_api_contract_documents_every_implemented_route` (OpenAPI 경로 ↔ 계약 문서/README 동기화) |

## 실행 결과

- `python3 -m unittest discover -s tests -v` → **Ran 50 tests, OK** (기존 8 + 신규 42)
- `make e2e NODE_PATH=<기존 playwright node_modules>` → `E2E OK` + `STATIC OK`, page error 0, 외부 요청 0
- `cli serve --host 0.0.0.0` → 시작 거부 (exit 1)

## 알려진 제한 / 운영 위험

- **인증 Provider 없음**: 단일 개발 주체(`dev-local`). loopback 바인딩 + Host/Origin/Content-Type 검사로만 보호. 공유 서버에서는 같은 호스트의 다른 로컬 사용자가 API에 접근할 수 있음.
- SQLite 평문 저장. 자격 증명 키는 거부하지만, IP·호스트명 등 인프라 정보는 기밀로 취급해야 하며 저장 시 암호화는 아직 없음 (`out/`는 gitignore 대상).
- Build Plan 처리는 요청 안에서 동기로 수행됨. 비동기 큐, cancel/approve/events는 미구현.
- 브라우저 → 서버 동기화는 명시적 저장/생성 시점에만 일어남. localStorage가 여전히 브라우저 쪽 원본이며, 서버에서 UI로 불러오기(역방향)는 미구현.
- v0.8 변환기는 미지 필드를 `ui_extra`에 보존하고 알림만 남김 (거부하지 않음).
- `scripts/test_mockup.py`(Python Playwright)는 이 서버에 Python playwright가 없어 실행하지 못함. 같은 흐름을 Node E2E 정적 모드에서 검증함.
- Capability 카탈로그가 비어 있으므로 모든 계획은 `CAPABILITY_UNCONFIRMED`, `ARTIFACTS_NOT_RESOLVED` 차단 조건을 가짐 (의도된 동작).

## 다음 스프린트 착수 조건

1. 인증/인가 Provider 결정 (OIDC/LDAP 등)과 역할 모델(owner/editor/viewer) 승인 → 0.0.0.0 바인딩 논의는 그 이후.
2. 저장소 암호화 방식과 고객 데이터 보관·삭제 정책 결정.
3. Kubespray 릴리스 pin과 release-pinned capability 카탈로그의 최초 항목 (Playce 검증 결과 기반).
4. API-native wizard 전환 범위 결정 (localStorage 원본 → 서버 원본, 서버 → UI 불러오기).
