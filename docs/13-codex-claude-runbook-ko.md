# Codex / Claude Code 개발 시작 매뉴얼

## 1. 설치 디렉터리

개발 서버에서 `/ai/superbuildtiger`를 사용한다. 패키지 ZIP은 `superbuildtiger/` 최상위 폴더를 포함한다. 현재 경로에 이미 파일이 있다면 덮어쓰지 말고 먼저 Git 상태를 확인하거나 백업한다.

```bash
sudo mkdir -p /ai
# ZIP을 /ai 아래에 복사한 후 실행한다. 기존 디렉터리가 없을 때의 예시다.
cd /ai
unzip superbuildtiger-dev-handoff-v0.9.zip
cd /ai/superbuildtiger
bash scripts/check_environment.sh
```

root로 작업해야 할 이유가 없다면 개발 계정 소유로 운영한다. 스크립트가 서버의 `/ai`에 파일을 설치하지 않으며 ZIP 해제가 실제 설치 작업이다.

## 2. 설치 전 미리보기 (HTML 목업)

```bash
cd /ai/superbuildtiger
python3 scripts/serve_mockup.py --port 8765
```

로컬 브라우저 URL: `http://127.0.0.1:8765/playce-installer-mockup-v0.8.html`

원격 서버에서는 **작업 PC에서** SSH 터널을 연결한다.

```bash
ssh -L 8765:127.0.0.1:8765 <dev-user>@<dev-server>
```

브라우저는 작업 PC에서 위의 로컬 URL을 열면 된다. HTTP Preview는 127.0.0.1 전용이며, 목업은 아직 백엔드 저장 기능과 연결되지 않았다.

## 3. Git 초기화 및 기준선 저장

```bash
cd /ai/superbuildtiger
# 기존 Git 저장소라면 init 대신 git status만 확인
if [ ! -d .git ]; then git init; fi
git status --short
git add .
git commit -m "chore: import Playce Kube Installer starter v0.9"
```

Git 사용자 정보가 미설정이면 `git config user.name`, `git config user.email`을 먼저 설정한다. 고객 정보, kubeconfig, 키와 실제 비밀값을 커밋해서는 안 된다. 사내 GitHub 저장소 연계는 별도 수행한다.

## 4. Codex CLI로 개발 시작

```bash
cd /ai/superbuildtiger
codex
```

프롬프트:

```text
AGENTS.md와 docs/prompts/CODEX_START.md를 읽고, docs/12-dev-sprint-01.md의 Sprint 01을 구현해줘. 먼저 현재 코드를 분석하고 테스트를 실행한 후, 기존 목업을 유지하면서 고객 데이터 저장/API와 Step 12의 Installer 생성 Plan 연결부터 구현해. 실제 Kubernetes 및 OS 변경, SSH, 이미지 다운로드는 절대 수행하지 마. 완료 후 변경 파일, 테스트 결과, 미완료 항목을 보고해.
```

## 5. Claude Code로 개발 시작

```bash
cd /ai/superbuildtiger
claude
```

프롬프트:

```text
CLAUDE.md, AGENTS.md, docs/prompts/CLAUDE_START.md와 docs/12-dev-sprint-01.md를 읽고 첫 개발 Sprint를 실행해. 기존 사용자 화면과 다중 고객/클러스터/공용 Bastion/물리 네트워크 모델을 유지하고, 안전한 로컬 SQLite/API와 Build Plan 연결을 구현해. 실제 설치와 업그레이드는 실행하지 말고, 단위/회귀 테스트 결과를 제시해.
```

두 에이전트를 동일한 디렉터리/브랜치에서 동시에 실행하여 수정 충돌을 만들지 않는다. 한 에이전트로 구현하고 다른 에이전트는 별도 브랜치에서 리뷰하거나, 책임 파일과 worktree를 분리한다.

## 6. 작업 수용 전 점검

```bash
cd /ai/superbuildtiger
bash scripts/check_environment.sh
PYTHONPATH=src python3 -m superbuildtiger.cli build-plan \
  specs/examples/ha-airgap.json --output out/demo
cat out/demo/package-plan.json
```

`bundle_installable=false`가 정상이다. 실제 인터넷 의존성 취득/서명/Checksum/실환경 사전점검까지 끝나기 전에는 Installer 생성 성공이라고 표시하면 안 된다.

## 7. 개발 도구 설치 참고

Codex CLI와 Claude Code의 설치·로그인 절차는 각각 공식 문서를 따르고, 서버에서 각 계정으로 로그인한다. 도구 설치는 프로젝트 초기화 스크립트가 자동으로 수행하지 않는다. 설치 방법과 권한 정책은 사내 보안 요구사항에 맞춰 선택한다.
