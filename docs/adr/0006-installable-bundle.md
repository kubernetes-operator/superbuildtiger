# ADR 0006 — Installable Kubespray bundle (Sprint 02)

- 상태: 채택 (2026-11-30, 사용자 요청: "웹 화면에서 선택한 대로 인스톨러가 생성되면 다운로드·복사해서 현장에서 설치")
- 대체/수정: ADR 0003(Installer CTA)의 "계획 전용" 범위를 확장. AGENTS.md 불변식 1·2를 아래와 같이 구체화.

## 결정
1. **생성기와 실행기의 분리.** SuperBuildTiger 서버는 설치 번들을 *생성*만 한다. SSH·ansible·컨테이너 런타임·다운로드를
   서버나 개발 도구가 실행하지 않는다. 번들의 `install.sh`는 운영자가 현장 Bastion에서 직접 실행한다.
2. **엔진은 Kubespray만.** 공식 실행 이미지 `quay.io/kubespray/kubespray:<tag>`로 `cluster.yml`을 실행한다
   (Bastion에 ansible/pip 설치 불필요, Air-gap에서 이미지 tar로 반입). kubeadm·CAPI는 후속.
3. **설치 가능 표시는 준비 점검을 전부 통과할 때만.** `check_readiness`의 blocker가 하나라도 남으면 `409 BUNDLE_NOT_READY`이고
   파일을 쓰지 않는다. DB는 `installable=1`을 `state=READY` + SHA-256과 함께만 허용한다(CHECK).
4. **Air-gap 자산은 사전 수집·체크섬 검증본만.** 인터넷 가능한 빌드 호스트에서 `scripts/fetch-kubespray-assets.sh`가
   릴리스의 `contrib/offline/generate_list.sh` 결과(files.list / images.list) 전체를 받아 `asset-manifest.json`(SHA-256)을 만든다.
   서버는 자산 디렉터리를 읽고 검증만 한다. 버전 키: (release, arch, Kubernetes x.y.z).
5. **오프라인 설정은 릴리스 자체 샘플에서 유도.** `offline.yml`은 고정 릴리스 tarball의
   `inventory/sample/group_vars/all/offline.yml`에서 `files_repo`/`registry_host`를 참조하는 주석 항목만 활성화해 만든다
   (릴리스마다 다른 URL 레이아웃을 하드코딩하지 않음). Bastion에 `registry:2`(:5000)와 nginx 파일 저장소(:8080)를 띄운다.
6. **Playce 미검증 릴리스는 명시적 승인.** 카탈로그 `playce_verified=false`인 동안 `accept_unverified_release=true`가 있어야 생성되며
   번들 README·manifest와 감사 로그에 기록된다.
7. **자격 증명 비포함.** SSH 키는 현장에서 `SSH_KEY=` 경로로 지정, kubeconfig는 설치 후 현장에서 생성된다.

## 범위 밖 (번들 README에 명시)
- 노드 OS 패키지 미러(고객 내부 저장소 필요), CSI·모니터링·Gateway 등 애드온(후속 단계), 외부 API LB 구성.
- 실제 하드웨어/VM에서의 end-to-end 설치 검증은 아직 수행되지 않았다 → Playce 검증 매트릭스(P1).

## 결과
- `GET /v1/clusters/{id}/bundle-readiness`, `POST /v1/bundles`, `GET /v1/bundles/{id}/download`, `GET /v1/assets`.
- 웹 화면 「Installer 생성」에 노드 입력 → 점검 → 승인 → 생성 → 다운로드/서버 경로 복사.
