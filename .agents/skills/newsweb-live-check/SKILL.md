---
name: newsweb-live-check
description: >-
  뉴스웹 라이브 점검 절차. Use when the user asks to inspect the live IT News web service,
  verify Render deployment health, check /admin.html dashboard functionality, or run MCP-based
  live checks and Playwright E2E validation.
---

# 뉴스웹 라이브 점검 절차

연결된 MCP 서버(`newsweb-ops`, `playwright`)와 뉴스웹 관리자 페이지(`/admin.html`)를 이용해 운영 중인 서비스의 가용성, 관리자 API, 핵심 UI 흐름을 점검하는 표준 절차입니다.

## 사전 조건
- MCP 설정: `~/.gemini/config/mcp_config.json`에 `newsweb-ops` 및 `playwright` MCP 서버가 등록되어 있어야 합니다.
- 점검 대상 기본 URL: `https://it-news-gemini.onrender.com` (로컬 점검 시 `http://localhost:8000`)

## 점검 절차

### 1단계: 백엔드 헬스 및 관리자 API 상태 점검 (`newsweb-ops` MCP)
1. `newsweb-ops` MCP의 `check_newsweb_live` 도구를 호출합니다 (`baseUrl` 생략 시 라이브 Render URL 점검).
2. 다음 항목이 모두 정상인지 확인합니다:
   - `health.status == 200` (`/health` 응답 `status: "ok"`)
   - `config.status == 200` (`/api/config` 응답 및 `dailyLimit`, `supabaseAvailable` 확인)
   - `adminPageStatus == 200` (`/admin.html` 접근 가능)
   - `adminApiCheck.loginOk == true` 및 `adminApiCheck.statsOk == true` (관리자 인증 및 통계 조회 정상)
   - `stats.hasGeminiKey == true` (Gemini API 키 주입 여부 확인)

### 2단계: 브라우저 기반 UI/콘솔 오류 점검 (`playwright` MCP 또는 E2E)
1. `newsweb-ops` MCP의 `run_newsweb_e2e` 도구를 호출해 `test_news_page.py` 6개 항목이 모두 `[✅ PASS]`인지 확인합니다:
   - 메인 페이지 로딩 및 타이틀 확인
   - 검색창·검색 버튼·인증 영역 렌더링 확인
   - 검색어 입력 및 추천 태그 상호작용 확인
   - API 동작 구조 다이어그램 토글 확인
   - 모바일 뷰포트(375x667) 반응형 렌더링 확인
   - `/admin.html` 로딩 및 로그인 폼 확인
2. 세부 DOM/네트워크 확인이 필요하면 `playwright` MCP로 `/` 및 `/admin.html`에 접속해 콘솔 에러(`console` error / `pageerror`)와 3개 이상 스크랩 자동메일 배너·스크랩북 모달 상태를 확인합니다.

### 3단계: 관리자 페이지 내 라이브 점검 대시보드 확인
1. `/admin.html`에 관리자 계정으로 로그인합니다.
2. **"MCP 연동 · 라이브 & Supabase 운영 점검 (SKILL.md)"** 섹션에서 **[뉴스웹 라이브 점검 실행]**을 눌러 `/api/admin/ops-check?target=live` 결과를 확인합니다.
3. 확인 지표:
   - 서비스 상태(`healthy`), Gemini API 키 설정 여부, SMTP 설정 여부
   - 활성 자동메일 구독 수(`autoMailActiveCount`), 오늘 AI 질문 수, 차단/탈퇴 계정 수

### 4단계: 이상 징후 조치 및 보고
- **Render 응답 지연/502**: Render 무료 플랜 슬립 상태일 수 있으므로 10~20초 후 재호출하여 콜드 스타트 복구를 확인합니다.
- **최신 커밋 미반영**: `.env`의 `RENDER_DEPLOY_HOOK`을 호출해 재배포를 트리거합니다.
- **최종 보고**: 점검 시각(KST), 대상 URL, 각 단계 Pass/Fail 여부, 발견된 오류 및 조치 내역을 요약해 보고합니다.

## 30분 주기 자동 점검 연동
- **백엔드 데몬 (`server.py`)**: 서버 기동 시 `_start_ops_check_background_scheduler()`가 30분(`1800초`)마다 본 절차의 라이브·API·설정 점검을 자동 실행하고 `ops_check_history.json` 및 감사 로그(`OPS_AUTO_CHECK`)에 기록합니다.
- **관리자 대시보드 (`/admin.html`)**: 30분 자동 점검 스케줄 상태·최근 점검 이력(최대 8건)을 표시하며 30분마다 화면을 자동 갱신합니다.
- **Antigravity 스케줄**: 에이전트 세션의 30분 주기 크론(`*/30 * * * *`)이 `check_newsweb_live`, `run_newsweb_e2e`를 호출해 자동 검증합니다.
