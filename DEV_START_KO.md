# SuperBuildTiger 개발 시작 — 1페이지 요약

**개발 경로** `/ai/superbuildtiger`  
**소스 기준** 기존 v0.8 목업 + 0.9 개발 인계 문서  
**첫 개발 목표** 고객/클러스터 관리, 대화형 설계 저장, Installer 생성(Build Plan) API  
**금지** 실제 Kubernetes/OS 설치 및 업그레이드, SSH, 자산 다운로드, 비밀값 저장

## 개발 서버로 이전

ZIP에는 최상위 `superbuildtiger/` 폴더가 있다. 기존 `/ai/superbuildtiger`에 데이터가 있다면 덮어쓰기 전에 백업하고 변경 사항을 병합한다.

```bash
mkdir -p /ai
cd /ai
unzip superbuildtiger-dev-handoff-v0.9.zip
cd /ai/superbuildtiger
bash scripts/check_environment.sh
```

## 화면 보기

```bash
python3 scripts/serve_mockup.py --port 8765
```

로컬: `http://127.0.0.1:8765/playce-installer-mockup-v0.8.html`  
원격: `ssh -L 8765:127.0.0.1:8765 USER@DEV-SERVER` (작업 PC에서 실행)

## 개발 시작 — 둘 중 하나

```bash
cd /ai/superbuildtiger
codex
# 또는
claude
```

- Codex: `docs/prompts/CODEX_START.md` 실행 요청
- Claude: `docs/prompts/CLAUDE_START.md` 실행 요청
- 공통 실제 작업 지시: `docs/12-dev-sprint-01.md`

상세 매뉴얼: `docs/13-codex-claude-runbook-ko.md`
