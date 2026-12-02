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

## Sprint 01b 추가 (2026-11-29, 같은 날 후속 지시)

| 항목 | 결과물 |
|---|---|
| 로그인 (비밀번호 파일 정책) | `auth.py`: `UsersFile`(0600 강제, PBKDF2-SHA256 600k, 이력 5개, 90일 만료), `PasswordFileAuth`(HttpOnly·SameSite=Strict 세션 쿠키, 5회 실패 시 15분 잠금, 유휴 30분·최대 8시간). CLI `superbuildtiger user add/passwd/disable/enable/list`(비밀번호는 프롬프트 또는 stdin, argv 금지). `serve`는 users 파일이 없으면 시작 거부 |
| 권한 | 계정 역할 admin/user, 고객별 owner/editor/viewer, viewer 쓰기 시 `403 READ_ONLY`, 마지막 owner 삭제 금지, `/v1/customers/{id}/grants` |
| Kubespray 릴리스 | `catalog/kubespray-releases.json` + `releases.py`. 고정 = 최신−1 (v2.31.0), 보유 = 최신~최신−5 (v2.32.0~v2.27.1). Build Plan에 tag·commit·역할·보유 정책 기록, 보유 범위 밖이면 BLOCKED, K8s 마이너 불일치면 BLOCKED. ADR 0005 |
| 서버 원본 wizard 전환 | 로그인 → `/v1/workspace/mockup-v0.8`로 서버 작업공간(서버 ID) 로드 → 편집은 1.2초 디바운스 자동 저장(내용이 같으면 revision을 만들지 않음) → 409 충돌 시 배너에서 "서버 최신 불러오기 / 내 변경을 새 revision으로" 선택 → 새로고침해도 Step 진행 상태(`ui_state`)까지 복원. 첫 로그인 때 브라우저에만 있던 설계를 서버로 옮길지 선택 |
| 기타 | 마이그레이션 v2(`ui_state_json`, `source_document_json`), `PATCH /v1/bastions/{id}`, import에 `cluster_id`(이름 변경/서비스 이동) |

전환 범위의 판단 기준: 서버를 단일 원본으로 만드는 데 필요한 경로(로드·저장·충돌·이전·복원)까지 전환했습니다. 화면 구조(12단계 질문, 구성도, Runner 시뮬레이션)는 v0.8을 그대로 둡니다. 화면을 API-native 컴포넌트로 다시 쓰는 일은 별도 UI 스프린트로 남깁니다.

검증: `python3 -m unittest discover -s tests -v` → **Ran 72 tests, OK**. `bash scripts/run_e2e.sh` → 8단계 통과, page error 0.

## 추후 개발 목록 (Backlog)

| 우선 | 항목 | 비고 |
|---|---|---|
| P1 | **저장소 암호화** (SQLite at-rest, 백업 파일 포함) | 2026-11-29 결정으로 이번에는 제외. 후보: SQLCipher 또는 애플리케이션 레벨 필드 암호화(IP·호스트명·스위치 포트), 키는 파일/키체인 분리, 키 교체 절차 |
| P1 | TLS 적용 후 원격 바인딩 허용 검토 | 현재 평문 HTTP라 loopback만 허용 |
| P1 | 세션·잠금 상태의 영속화 | 현재 메모리 보관이라 재시작하면 전원 로그아웃되고 잠금도 초기화됨 |
| P1 | Playce 검증 매트릭스 첫 항목 | 고정 릴리스 v2.31.0 × 대상 OS 조합부터 시작 |
| P2 | 릴리스 카탈로그 갱신 도구 | 현재는 `gh api`로 조회한 값을 수동 반영. v2.27.1의 K8s 마이너 값 보강 |
| P1 | 보유 6개 라인의 실제 자산 수집 실행 (`scripts/fetch-kubespray-assets.sh`) | 도구는 Sprint 02에서 구현, 실제 수집·반입은 운영자 실행 필요 |
| P2 | 클러스터/고객 삭제(보관) 흐름 | 지금은 화면에서 지워도 서버에 남음(비파괴) |
| P2 | Build Plan 비동기 큐, cancel/approve/events | |
| P3 | wizard의 API-native 화면 재작성 | localStorage를 캐시로만 남기던 것도 완전히 제거 |
| P3 | 비밀번호 셀프 변경 화면, 만료 사전 경고 | 현재는 운영자가 CLI로 변경 |

## 알려진 제한 / 운영 위험

- ~~인증 Provider 없음~~ → Sprint 01b에서 비밀번호 파일 로그인으로 해소. 다만 TLS가 없어 loopback 전용.
- SQLite 평문 저장 (P1 backlog). 자격 증명 키는 거부하지만, IP·호스트명 등 인프라 정보는 기밀로 취급해야 함 (`out/`, `var/`는 gitignore 대상).
- Build Plan 처리는 요청 안에서 동기로 수행됨. 비동기 큐, cancel/approve/events는 미구현.
- ~~브라우저 → 서버 단방향~~ → Sprint 01b에서 서버를 원본으로 전환(로드·자동 저장·충돌 처리). localStorage는 기존 v0.7 코드가 캐시로 계속 기록함.
- v0.8 변환기는 미지 필드를 `ui_extra`에 보존하고 알림만 남김 (거부하지 않음).
- `scripts/test_mockup.py`(Python Playwright)는 이 서버에 Python playwright가 없어 실행하지 못함. 같은 흐름을 Node E2E 정적 모드에서 검증함.
- Capability 카탈로그가 비어 있으므로 모든 계획은 `CAPABILITY_UNCONFIRMED`, `ARTIFACTS_NOT_RESOLVED` 차단 조건을 가짐 (의도된 동작).

## 다음 스프린트 착수 조건

1. 인증/인가 Provider 결정 (OIDC/LDAP 등)과 역할 모델(owner/editor/viewer) 승인 → 0.0.0.0 바인딩 논의는 그 이후.
2. 저장소 암호화 방식과 고객 데이터 보관·삭제 정책 결정.
3. Kubespray 릴리스 pin과 release-pinned capability 카탈로그의 최초 항목 (Playce 검증 결과 기반).
4. API-native wizard 전환 범위 결정 (localStorage 원본 → 서버 원본, 서버 → UI 불러오기).


## Sprint 02 — 설치 가능한 Kubespray 번들 (2026-11-30, ADR 0006)

- `bundle.py`: 준비 점검(`check_readiness`) → 인벤토리/group_vars/offline.yml/install.sh/README/SHA256SUMS 생성 → tar 패키징.
- `assets.py`: 오프라인 자산 디렉터리 읽기 + SHA-256 검증(크기·mtime 캐시). 다운로드 없음.
- `scripts/fetch-kubespray-assets.sh`: 빌드 호스트용 자산 수집(릴리스 tarball commit 검증, runner 이미지, files.list, images.list, registry/nginx).
- DB v3 `installer_bundles` (installable=1은 READY+sha256일 때만). API: readiness / bundles / download / assets.
- UI: Installer 생성 화면에 「설치 번들 생성」 패널 (노드 표, SSH 사용자, Bastion, 점검, 승인, 생성, 다운로드, 서버 경로, 이력).
- 테스트: 단위 86개(신규 14), 브라우저 E2E 9단계(번들 생성·다운로드·현장 `install.sh verify` 포함).

### 아직 검증하지 않은 것 (정직한 한계)
- 실제 노드에서 `install.sh repo/deploy` end-to-end 실행 — 하드웨어/VM 검증 환경 필요 (Playce 검증 매트릭스 P1).
- `fetch-kubespray-assets.sh` 실제 실행 (수 GB 다운로드) — 운영자 승인 후 빌드 호스트에서 실행.
- 노드 OS 패키지 오프라인 미러, CSI/모니터링/Gateway 애드온, 외부 API LB 구성은 번들 범위 밖.

### Sprint 02 이후 백로그
| 우선 | 항목 | 비고 |
|---|---|---|
| P1 | 실제 VM 3+2 노드에서 Air-gap 설치 검증 (v2.31.0, Ubuntu 24.04 / Rocky 9) | 결과를 카탈로그 `playce_verified`에 반영 |
| P1 | OS 패키지 오프라인 저장소 번들링 (deb/rpm 의존성 폐쇄) | ADR 0004 OS baseline |
| P2 | 애드온 단계(모니터링·Gateway·CSI) Helm 차트·이미지 번들링 | |
| P2 | 번들 생성 비동기화 + 진행률, 오래된 번들 정리 | 대용량 자산 시 요청 시간 |
| P2 | 번들 서명(cosign/minisign) | 현재 SHA-256만 |
| P3 | kubeadm 엔진 번들 | ADR 0001 |


## Sprint 03 — Builder(인터넷) / Air-gap Installer(Bastion) (2026-11-30, ADR 0007)

- `builder.py`: Kubespray 자산 세트 + 오프라인 OS 저장소(ubuntu-22.04/24.04, el8/el9; Kubespray system_packages + Playce 패키지, 의존성 폐쇄) 수집. CLI `builder build|kubespray|os`, 웹 빌드 작업(`serve --builder`, admin, 로그 tail).
- 인스톨러 v2: `installer/playce_installer.py`(대화형, 재개 가능) + `prepare.yml`(저장소 전환·패키지·튜닝). kubeconfig 병합·context 전환.
- 멀티 클러스터 번들(`cluster_ids`), Bastion OS 저장소로 podman 오프라인 설치.
- UI: 함께 넣을 클러스터 선택, Bastion OS, 자산 누락 시 인터넷 빌드 실행/안내 + 진행 로그.
- 테스트: 단위 91개(1개는 root 환경에서 skip), 브라우저 E2E 9단계(OS 저장소 누락 → 빌드 안내 → READY → 다운로드 → 현장 verify). 인스톨러 접속 테스트 흐름을 응답 없는 TEST-NET IP로 확인.
- 미수행: 실제 빌드 실행(수 GB 다운로드 — 이 세션에서 권한 정책으로 차단됨), 실제 노드 prepare/deploy.

## Sprint 03b — 현장 입력 (site inputs)

- 노드 이름·IP, SSH 사용자, Bastion 주소는 **비워 두고 번들을 생성**할 수 있다. 준비 점검에서 차단(blocker)이 아니라
  `SITE_INPUT` 경고로 표시되며, 입력된 값은 여전히 형식·중복 검사를 받는다. 역할별 대수(설계 토폴로지)는 그대로 필수.
- 번들: `bundle.json`의 빈 값 유지 + `clusters[].site_inputs`, `design_node_counts`. Bastion 미정이면 group_vars에
  `PLAYCE_BASTION_HOST` 자리표시자를 쓰고 `install.sh`가 치환한다. README에 "현장에서 입력할 값" 섹션.
- 인스톨러: Bastion 주소(감지 IP 기본값) → 클러스터별 빈 이름·IP·SSH 사용자 입력 → 메뉴(노드 수정/추가/삭제·역할 변경,
  SSH 사용자·키, Bastion 주소) → 검증(이름 RFC1123·IP 형식·번들 전체 IP 중복·CP 홀수). 설계와 대수가 다르면 경고 후
  `site_changed_topology`로 기록. SSH 키 미등록 노드는 **노드 비밀번호로 키 자동 등록**(OpenSSH `SSH_ASKPASS`, sshpass 불필요),
  sudo 비밀번호가 필요하면 입력받아 Ansible 실행 동안만 0600 임시 파일(`-e @become.json`)로 전달 후 삭제.
  비밀번호는 `state.json`·로그에 저장하지 않는다. `--yes`(비대화형)에서 필수 값이 비면 중단.
- 상단 「Installer 생성」 버튼은 Build Plan이 아니라 설치 번들 준비 점검으로 연결 (Build Plan은 검토용 보조 버튼).

## Sprint 03c — Deploy Node 표준 구조 (/playcecloud), 환경 점검, 기존 자원 재사용, 로컬 저장소·버전 고정

- 기본 경로 `/playcecloud` (`--base`/`PLAYCE_BASE`로 변경 가능): `conf/{registry,repository}`, `data/registry(/docker)`,
  `data/repositories/{kubernetes,helm-chart,os,certs}`, `data/nfsshare`, `playcekube/(script/install_playcekube, installer,
  playbooks, state/<번들>.json, logs)`, `srcdata`(번들 압축 해제 위치), `kubespray`(마지막 사용 릴리스, `inventory/<클러스터>`).
  `kubespray/venv`는 예약 경로 — 실행은 번들의 Kubespray runner 이미지가 `/playcecloud/kubespray`를 마운트해 수행
  (venv 오프라인 구성은 Deploy Node Python 버전별 wheel 수집이 필요해 후속).
- 번들 group_vars의 저장소·레지스트리 주소는 자리표시자(`PLAYCE_REGISTRY`, `PLAYCE_REGISTRY_HOSTPORT`, `PLAYCE_REGISTRY_URL`,
  `PLAYCE_FILES_URL`)이며 install.sh가 현장 선택(이 Deploy Node / 기존 저장소·레지스트리, 포트 변경)으로 치환.
  `files_repo` = `<저장소>/kubernetes` (offline-files 아카이브의 최상위 디렉터리를 벗겨 `data/repositories/kubernetes`에 해제).
- install.sh 2단계 `env`: OS·커널, CPU, 메모리, 디스크(번들 자산 ×2.2 + 5GiB), 인터페이스·IP, 기본 경로, 노드 IP별 `ip route get`,
  DNS(nameserver·hostname 해석), NTP 동기화·TZ, SELinux, 방화벽, 포트 사용 여부(소유 프로세스), 런타임, 필수 명령 → 표 + JSON 보고서.
- 3단계 Deploy Node 구성: 로컬 OS 저장소를 기본 저장소로 등록(기존 설정은 `conf/repository/os-backup-*`), 유틸리티는 로컬 저장소에서만
  설치 후 버전 고정(apt-mark hold / dnf versionlock, 없으면 dnf.conf exclude; `conf/repository/pinned-packages.txt`).
  기존 Docker(중지 시 시작 제안)/Podman 사용, 없을 때만 podman 설치. 저장소·레지스트리는 포트가 사용 중이면 동작 중인 Playce 저장소/
  레지스트리 재사용·다른 포트·기존 자원 지정 중 선택. 기존 저장소는 `playce-repo.json`의 번들 ID로 동기화 확인, 기존 레지스트리는
  `/v2/` 확인 + (인증 필요 시) 운영자가 미리 `docker/podman login`. Docker + http 외부 레지스트리는 insecure-registries 등록 제안.
- 노드 준비(prepare.yml)도 설치 패키지 버전 고정(기본 예, 질문으로 끌 수 있음).
- 빌드 서버: 번들 옆에 `<archive>.README.md` 저장, `GET /v1/bundles/{id}/readme`(파일이 없으면 manifest로 재생성),
  웹 화면 「설명서 보기/다운로드」와 생성 이력의 「설명서」. 설치 안내는 `/playcecloud/srcdata` 기준.

## Sprint 03d — 실제 자산으로 Air-gap Deploy Node 검증, 이미지 수집 방식 교체

- 실제 v2.31.0 / K8s 1.35.4 자산(3.4GB)으로 번들을 만들고, `docker network --internal`(인터넷 차단) 컨테이너를 Deploy Node로 삼아
  `install.sh verify → env → repo`를 실제 실행해 발견한 결함:
  1. **`docker save`(Docker 29, containerd 이미지 저장소)가 레이어 blob을 누락** — 48개 중 4개 이미지(kube-apiserver/controller-manager/
     scheduler, metrics-server)가 불완전, 단일 이미지 save도 동일. → `imagefetch.py`: Registry HTTP API v2로 직접 수집
     (익명 bearer 토큰, index→linux/<arch>, blob sha256 검증, blob CDN 리다이렉트에 토큰 미전달, 공유 레이어 1회 저장,
     **완전한 이름의 RepoTags**). 저장 후 `verify_archive`로 manifest가 참조하는 blob 전부 존재 확인. `builder kubespray --images-only`로
     기존 세트의 이미지 아카이브만 재수집.
  2. Docker가 docker.io 이미지를 짧은 이름으로 저장 → podman이 `localhost/nginx`로 적재. → 인스톨러 `local_image()`로 실제 이름 해석
     (기존 번들 호환) + 새 수집기는 완전한 이름 기록.
  3. 고정(hold)된 패키지의 상태가 `hold ok installed`라 미설치로 판단 → 판정 수정.
  4. 최소 설치 OS에서 podman(netavark)의 포트 게시에 필요한 iptables/nftables 부재 → 로컬 저장소에서 자동 설치, OS 저장소에
     aardvark-dns/netavark/crun/conmon/uidmap/openssh-client 추가.
  5. CLI `builder os`가 Kubespray system packages를 빠뜨림(웹 빌드는 정상) → 자산 저장소의 모든 세트에서 수집.
- Kubespray runner로 `prepare.yml`·`cluster.yml` syntax-check, 생성 인벤토리 그룹, offline 변수 해석, **Kubespray가 요청할 파일 URL 10개·
  이미지 12개가 번들(files_repo/레지스트리 경로)과 모두 일치(누락 0)** 확인.
- 노드 컨테이너(systemd+sshd, 비밀번호 sudo) 2대로 `check → prepare → deploy`까지 실제 실행:
  노드 비밀번호로 키 등록·sudo 비밀번호·사전 테스트 통과, prepare(저장소 전환·기본 패키지·버전 고정·튜닝) 통과,
  **Kubespray cluster.yml failed=0 (14분), kubeconfig context 'prod' 병합, kubectl로 노드 2대 확인**.
  추가로 발견·수정한 Air-gap 결함:
  6. 노드에 Kubespray 후보 패키지 전체를 설치하면 chrony/ntp/ntpsec 충돌 + 색인에 없는 이름(aufs-tools 등) → 노드는 Playce 기본
     패키지만, 로컬 저장소 색인으로 필터.
  7. cilium-cli가 Helm chart를 helm.cilium.io에서 받음 → 빌더가 릴리스의 cilium_version chart를 `helm-charts` 자산으로 수집,
     Deploy Node `data/repositories/helm-chart`에서 제공, prepare.yml이 control plane에 풀고 `--chart-directory`로 설치.
  8. chart가 upstream digest(@sha256)로 이미지를 참조 → 재등록 이미지와 불일치 → `useDigest: false`.
  9. operator 이미지명이 chart에서 `operator-generic`, Kubespray 수집은 `cilium/operator` → `operator.image.override`.
- 컨테이너 테스트 환경 한계(실서버에는 해당 없음, 테스트 번들에만 적용): 호스트 swap·커널 config 노출, docker의 /etc/hostname·
  hosts·resolv.conf bind mount, 중첩 netns의 nf_conntrack_max, Cilium agent의 bpffs/hostbin 마운트. Cilium agent·CoreDNS의 Ready는
  실제 VM/서버에서 확인 필요.

## Sprint 03e — 현장 설치 테스트 피드백 반영

- **비밀번호 변경**: `POST /v1/auth/password`(현재 비밀번호 확인, 8자 이상 + 기존 정책: 문자 종류 3종·사용자명 금지·최근 5개 재사용 금지),
  로그인 바의 「비밀번호 변경」, 만료된 비밀번호는 로그인 화면에서 바로 변경. 성공 시 그 사용자의 다른 세션 종료.
- **번들 생성 진행률**: `POST /v1/bundles {async:true}` → `202 BUILDING`, 백그라운드 생성, `percent`·`stage`(기록 바이트 기준) 폴링,
  UI 진행 막대·경과/남은 시간, 생성 이력에도 진행률 표시.
- **노드 수량 변경 허용**: 준비 상태 점검에서 설계와 노드 수가 달라도 통과(`NODE_COUNT` 경고), 짝수 control-plane은 `ETCD_ODD` 경고.
  인스톨러는 입력 시작 시 역할별 노드 수 변경, 설정 화면 `n`(역할별 노드 수), 짝수 etcd는 경고만, 새 노드 이름 자동 제안.
- **재실행 시 재구성 방지**: `install_playcekube`/새 번들 실행에서 이미 구성된 저장소·레지스트리(응답 확인)·로컬 OS 저장소·NTP를
  그대로 사용(다시 구성 여부 기본 "아니오"), 동작 중인 playce-repository 컨테이너를 지우고 다시 만들던 결함 수정, 새 번들은 이전
  번들 상태(endpoints·bastion·local_repo·pushed·ntp)를 이어받음, 등록 기록이 있어도 레지스트리에 없는 이미지는 다시 등록.
- **/etc/hosts**: Deploy Node 자기 hostname → Deploy Node IP, 입력한 클러스터 노드를 관리 블록으로 등록. 노드의 /etc/hosts에도
  Deploy Node hostname 등록.
- **NTP**: Deploy Node 구성 단계에서 chrony를 노드용 NTP 서버로 설정(상위 NTP에 동기화되어 있으면 그 시간, 없으면 현재 시간 기준
  `local stratum 10`, 시간 확인·수동 입력·현장 NTP 주소 입력 가능), UDP 123 방화벽. 노드 준비 시 모든 노드 chrony → Deploy Node
  (기존 pool/server 주석 처리, `ntp.yml`), 클러스터 설치 후 다시 적용하고 노드별 소스 출력, `install.sh ntp <클러스터>`.

## Sprint 03f — Builder 화면 재구성, kubeadm, 설치 확인·성능 시험, uninstall

- **웹 화면 v0.9** (`mockups/playce-builder-v0.9.html`, `/` 기본 페이지; v0.8 화면은 `/mockups/playce-installer-mockup-v0.8.html`로 유지)
  - 00 고객사 관리: 전체 요약(고객사·클러스터·Installer·Deploy Node), 고객사 추가(코드·이름·현장·첫 사업), 고객사별 클러스터(사업·연도 묶음).
  - 01 설계·Installer 생성 통합: 13단계(12단계 설계 + Installer 생성). 작업 대상 바(고객사 ▸ 사업 ▸ 클러스터)는 설계 화면에만.
  - 고객사 없음(코드 `STANDALONE`)으로 Installer만 구성 가능.
  - 01 클러스터 이름(context = 클러스터 이름), 운영환경 제거, 구축연도 선택. 02 Kubernetes 버전 → 지원 Kubespray 릴리스 선택.
  - 03 Deploy Node 여러 대(고객사별 추가·선택, 현장 입력 선택지). 04 노드 프로파일별 Deploy Node→CP→Worker 구성 그림, CP+Worker 통합 안내.
  - 05 운영체제는 Kubespray 릴리스 README에서 (빌더가 받을 때 갱신). 06 물리 네트워크는 Kubernetes Network 1개 기본 + 선택 추가.
  - 07 스토리지 NFS-CSI / Local (+ 검증용 Deploy Node NFS). 10 설치 확인 방법 안내. 12 최종 설계 그림·요약 → 확정 → Installer 생성.
  - Installer 생성: 「Cluster 상세 정보 선입력」, 점검, 하단 생성 버튼, 진행률, 전체 생성 이력(`GET /v1/bundles`). Build Plan·제작 절차 패널 제거.
- **비밀번호 정책 완화**: 8자 이상 · 문자 종류 2종 · 사용자명 금지 · 현재 비밀번호와 달라야 함. 기존 users 파일에 저장된 정책은
  `superbuildtiger user policy --min-character-classes 2 --history 1`(운영자 실행)로 변경.
- **Cilium kube_owner**: Kubespray 설정에 `kube_owner: root`.
- **kubeadm 엔진**: 같은 Kubespray 오프라인 자산(바이너리·이미지)으로 Air-gap 설치. `kubeadm.yml`(containerd mirror → Deploy Node
  레지스트리, init/join, 번들 차트 Cilium, operator 명령 보정, bpffs, kube-proxy conntrack, 루프백 resolver 제거·CoreDNS 업스트림 없음
  처리), `kubeadm-reset.yml`. 컨테이너 기반 Air-gap 실검증(2노드, CP+Worker 통합).
- **설치 확인·성능 시험**: `install.sh validate <클러스터>`/메뉴 6, 결과는 `<저장소>/reports/<클러스터>/<일시>/`(+`.tar.gz`).
- **인스톨러 메뉴**: Deploy Node 구성 / 클러스터 구성 / 삭제 구분, Enter = 다음 단계 자동. Y/N·메뉴 문자 대소문자 무시,
  노드 이름·IP Enter로 건너뛰기, 기존 클러스터 설정 파일 비교(덮어쓰기·유지·차이·편집), 같은 이름의 이전 클러스터 정보 가져오기,
  `install.sh config`(파일 보기·편집·변경 반영·노드 추가), `install.sh uninstall cluster|deploy`, `unprepare.yml`.
