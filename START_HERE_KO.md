# Playce Kube Installer (SuperBuildTiger) 개발 착수 안내

기준 경로: `/ai/superbuildtiger` · 기획 및 UI 목업 v0.8 · 개발 인계용

## 1. 이번 준비물의 범위

이번 패키지는 Codex 또는 Claude Code가 개발을 바로 시작하도록 돕는 **PRD·아키텍처·데이터 계약·기술 결정·테스트·화면 목업 및 안전한 계획 생성 예제**입니다.

실제 Kubernetes/OS를 설치할 수 있는 정식 Installer는 아닙니다. 이미지, OS Repository, Helm Chart도 아직 다운로드하거나 포함하지 않았으며, CLI의 `install`/`upgrade`는 의도적으로 막혀 있습니다.

### 기존 v0.7에서 발견된 UX 결함

기존 대화형 설계의 **12단계** 버튼은 `확정 · 구성도 및 구축정보 보기`였고, 별도 Installer 생성 화면이나 버튼이 **없었습니다**. 구현이 숨어 있던 것이 아니라 누락되어 있었습니다.

v0.8 목업에서는 12단계를 확정하면 **Installer 생성** 화면이 열립니다. 화면 상단에 `Installer 생성 (목업)` 버튼이 표시되고, 다른 페이지로 이동한 뒤에도 왼쪽 메뉴의 `Installer 생성`으로 돌아올 수 있습니다. 시뮬레이션 후 실제 다운로드 가능한 것은 `설계 명세 JSON`이며 실행 가능한 설치 패키지는 아직 없습니다.

## 2. 구현 목표

| 영역 | 먼저 개발 | 이후 확장 |
|---|---|---|
| 고객 관리 | 고객·사업·현장·서비스·클러스터·공용 Bastion CRUD/RBAC | 다중 Site, 부서별 권한 |
| Wizard | 12단계 대화형 + 확정 후 생성 화면 | 엔진별 실시간 질문 정책 |
| 엔진 | Kubespray 전용 검증·자산 산정 | kubeadm → Cluster API/CMP |
| Air-gap | 필요한 이미지/파일/Chart 의존성 확인과 해시 검증 | Delta 및 서명된 패키지 |
| 현장 Runner | 승인된 타깃·사전점검·예외 검토 | OS 변경, Kubernetes/Helm 설치, 재시도 |
| 업그레이드 | 고객 명세 조회 + 외부 환경 읽기 전용 조사 | 호환성 판정·패치·업그레이드 |
| 구축 결과 | 계획/적용/관측값 분리, 5종 구성도 | 모니터링과 실제 상태 비교 |

## 3. 저장소 구성과 책임

```text
/ai/superbuildtiger/
├── START_HERE_KO.md            # 이 문서
├── README.md / AGENTS.md       # 프로젝트 / Codex 원칙
├── docs/                       # PRD, 아키텍처, 안전, 수용 기준, 일정, ADR
├── specs/                      # JSON Schema 및 예시 구성
├── catalog/                    # 엔진, 네트워크, Add-on, 향후 Capability 매트릭스
├── mockups/                    # Installer 대화형 v0.8 화면
├── src/superbuildtiger/        # 실제 변경 없는 planning-only CLI
├── tests/                      # 비파괴 검증 테스트
├── scripts/                    # 브라우저 목업 테스트 (Playwright 선택 설치)
└── .github/workflows/          # 테스트 자동화 예시
```

**경로를 고객 설치 서버에 그대로 사용하라는 뜻은 아닙니다.** `/ai/superbuildtiger`는 Package Builder 소스/개발 작업 공간이며, Bastion의 실제 배포 경로와 고객별 자산 저장 경로는 별도 설계해야 합니다.

## 4. 서버에 복사한 뒤 수행하는 명령

```bash
# ZIP에서 추출된 superbuildtiger 디렉터리를 개발 서버로 복사했다고 가정
cd /ai/superbuildtiger
python3 -m unittest discover -s tests -v
PYTHONPATH=src python3 -m superbuildtiger.cli validate specs/examples/ha-airgap.json
PYTHONPATH=src python3 -m superbuildtiger.cli build-plan \
  specs/examples/ha-airgap.json --output ./out/demo
cat out/demo/package-plan.json
```

출력은 계획 파일 4개이며, `bundle_installable=false`와 `planning_only=true`가 포함됩니다. 이후 Codex/Claude에게 `docs/prompts/CODEX_START.md` 내용을 실행하도록 요청하면 됩니다.

## 5. Installer 생성 버튼의 실제 제품 흐름

`설계 확정 → 생성 가능 여부 검토 → Installer 생성 → 자산 수집·체크섬 검증 → Bundle 생성 → 생성 결과·파일 목록·용량·지원 범위 → 현장 Runner에서 설치 및 검증`.

12단계 설계에서는 Bastion IP, Gateway 외부 IP, 미정 CSI 등을 입력하지 않고 패키지 계획을 생성할 수 있지만, 실제 설치에 필수인 IP/SSH/HA LB 정보는 실행 전 반드시 확정하고 별도 검증해야 합니다.

기본 프로파일은 CP3 + Worker2, 단일 노드도 지원합니다. Network/Infra 전용 Node에 일반 업무 Pod가 스케줄되지 않도록 Taint/Toleration과 Affinity 등을 함께 고려합니다. 필수 시스템 DaemonSet은 예외로 합니다.

## 6. 지금 추가로 권장하는 설계 항목

| 항목 | 이유 |
|---|---|
| **플러그인 Capability 계약** | Kubespray 설치 옵션/OS 버전이 달라질 때 질문 동적 처리 |
| **공급망 보안/재배포 라이선스** | OCI 이미지, Helm, RPM/DEB 외부 반입 적법성·무결성 |
| **패키지 상태와 설치 상태 분리** | 생성한 파일이 검증되지 않았는데 '설치 가능'으로 표시하는 문제 예방 |
| **OS Baseline Drift 검사** | 증설·재설치 시 표준 구성 유지 |
| **오프라인 인증서 만료 정책** | 자동 갱신과 CA 소유권·쿼럼 충돌 예방 |
| **지원 조합 매트릭스** | 업스트림 OS 지원과 Playce 지원 보증을 분리 |
| **잘못된 kubeconfig Context 방어** | 멀티 클러스터 사고 예방 |
| **성능 시험 승인 범위** | 최대 성능 시험의 고객 서비스 영향·스토리지 결과 오인 방지 |
| **설치 패키지 보관/삭제 정책** | 고객사·프로젝트별 자산 용량과 버전 증가 관리 |
| **고객 데이터 격리/권한 관리** | 다수 고객의 네트워크·자산·구축 정보 보호 |

## 7. 프로젝트 개발 순서

**1차:** 데이터 모델과 API, 대화형 화면, 생성 Plan, 테스트 → **2차:** 실제 Kubespray 의존성 계산과 무결성 검증 → **3차:** Bastion Runner의 설치/검증 → **4차:** 업그레이드 → **5차:** kubeadm/CAPI 확장.

사람이 승인하기 전의 원격 OS 변경이나 Kubernetes 변경은 수행하지 않도록 해야 합니다.

## 8. 개발 인계 v0.9 보강

최신 개발 인계용 진입점은 `DEV_START_KO.md`입니다. 기본 프로젝트 설계와 v0.8 HTML 목업은 유지합니다. `docs/12-dev-sprint-01.md`는 최초 구현 범위와 테스트 조건, `docs/13-codex-claude-runbook-ko.md`는 Codex/Claude 실행을 설명합니다.

`make preview` 또는 `python3 scripts/serve_mockup.py`로 localhost에 목업을 띄울 수 있으며, `bash scripts/check_environment.sh`는 기존 테스트와 설치 환경을 읽기 전용으로 점검합니다.
