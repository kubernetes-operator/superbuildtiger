# STATUS — superbuildtiger
갱신: 2026-12-30 · 역할: integrator · 브랜치: feature/standardize-2026-12

## 현재
- Builder v0.9(고객사 관리, 설계·Installer 생성 통합), kubeadm 에어갭 엔진, 설치 확인·성능 보고서, uninstall까지 main 반영(3031690, Sprint 03f).
- 배포 단위(Helm)·Argo CD·Gitea·web-standard 미적용, 인증은 부분 적용(비밀번호 파일 로그인).

## 다음
- [ ] Helm 차트 `deploy/helm/superbuildtiger` 작성(values.yaml·values-lab.yaml, sha 이미지 태그, `helm lint`·`helm template -f values-lab.yaml` 통과) — hub check 오류
- [ ] 오프라인 번들과 추가 앱의 배포 경계 문서화, 체크섬 검증 유지, 기존 설치 화면 보존 상태에서 공통 셸 연결 시험
- [ ] 신규 로컬 관리자 최초 비밀번호 변경을 서버에서 강제(기존 사용자 보존·변경 전 API 거부·변경 후 접근 자동 검증)
- [ ] web-standard 공통 웹 어댑터(메뉴·로그인·로그아웃·계정·변경 화면·테마) 연결과 기존 업무 화면 회귀 검사
- [ ] Gitea 배포 원본 버전 관리와 deploy/argocd 소스·revision·values 연결(승인된 Gitea 확정 후)
- [ ] `docs/09-open-decisions.md`의 미결정 항목 정리

## 막힘
- 없음

## 최근 검증
- 2026-12-30 `make test` → PASS (135 tests, skipped 1; 표준 정규화 워크트리)
- 2026-12-30 `/ai/scripts/hub check superbuildtiger --at <worktree>` → 문서 오류 0, Helm 차트 없음 1(이번 범위 아님)

## 참고
- 로드맵: [08-delivery-roadmap.md](08-delivery-roadmap.md) · 개발 로그: [15-dev-log-sprint-01.md](15-dev-log-sprint-01.md) · 미결정: [09-open-decisions.md](09-open-decisions.md) · ADR: [adr/](adr/)
