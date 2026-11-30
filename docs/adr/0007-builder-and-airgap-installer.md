# ADR 0007 — Builder (인터넷 환경) / Air-gap Installer (Bastion) 분리

- 상태: 채택 (2026-11-30). ADR 0006 확장.
- 사용자 요구: "build는 인터넷 환경에서 파일과 이미지를 가져오고, 만들어진 installer는 airgap 환경에서 기동되어 클러스터를 설치.
  Deploy 서버(Bastion)에서 레포지터리·레지스트리 구성 후 지정 서버들에 각 클러스터 설치. CLI 대화로 설정 확인, IP·접속 테스트,
  필요한 파일 설치, 서버 튜닝 후 클러스터 설치. 설치 후 Bastion에서 kubectl config로 클러스터 전환."

## 결정
1. **Builder** (`superbuildtiger builder`, `serve --builder`의 웹 빌드 작업): 인터넷 빌드 호스트에서만 실행.
   - Kubespray 릴리스 tarball(commit 검증), 공식 실행 이미지, `generate_list.sh` 기반 files.list 전체 바이너리, images.list 전체 이미지,
     registry/nginx 이미지 → `kubespray/<tag>/<arch>/k8s-<ver>/` + `asset-manifest.json`(SHA-256)
   - 노드·Bastion용 **오프라인 OS 저장소**: 대상 OS 컨테이너(ubuntu 22.04/24.04, Rocky 8/9)에서 Kubespray `system_packages`
     + Playce 튜닝·부트스트랩 패키지(podman, chrony, nfs 클라이언트, lvm2 …)의 **전체 의존성 폐쇄**를 내려받아
     deb flat repo(`Packages.gz`) / rpm repo(`createrepo_c`)로 만든다 → `os/<key>/<arch>/` + `os-repo-manifest.json`
   - 웹 빌드는 admin만, 한 번에 1개, 로그 tail 제공. 기본 비활성(`--builder`로만 활성).
2. **Installer** (번들 안 `install.sh` → `installer/playce_installer.py`, Python 3.6+ 표준 라이브러리, root):
   1) SHA256SUMS 검증 2) Bastion 주소 확인(현장 변경 가능) → 컨테이너 런타임(없으면 번들 OS 저장소로 podman 설치) →
   nginx(:8080: `/offline-files`, `/os/<key>`) + registry(:5000) → 이미지 등록 → kubectl 설치
   3) 클러스터별: 설정 확인·수정 → 사전 테스트(ping, TCP22, 키 인증, sudo, python3, OS 일치, 자원, 시간차, 노드→Bastion 저장소/레지스트리)
   → `ssh-copy-id` 제안 → 노드 준비(`prepare.yml`: OS 저장소 전환·백업, 패키지, swap·모듈·sysctl·limits, hostname·hosts,
   방화벽·SELinux, NTP) → Kubespray `cluster.yml` → kubeconfig 병합(context=클러스터 이름, 기존 context 유지, 백업)
   - 상태(`state.json`)로 재개, 단계별 명령, 로그 `logs/`.
3. **멀티 클러스터 번들**: 같은 Site·Bastion의 여러 클러스터를 한 번들로. 이름(=context) 고유, 노드 IP 비중복, 동일 릴리스/K8s 자산은 공유.
4. 검사 규칙 `test_source_has_no_live_execution_primitives`는 서버/API 모듈에 계속 적용하고, builder.py와 현장 installer만 명시적 허용.

## 한계 (정직하게)
- 실제 노드에서의 prepare/deploy end-to-end는 아직 수행 전. 실제 빌드 실행(수 GB)도 운영자 실행 필요.
- RHEL은 Rocky 저장소(EL 호환)로 대체 — 고객 RHEL 정책에 따라 별도 확인.
