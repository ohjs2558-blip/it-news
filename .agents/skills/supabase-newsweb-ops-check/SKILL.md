---
name: supabase-newsweb-ops-check
description: >-
  supabase 뉴스웹 운영 점검 절차. Use when the user asks to inspect Supabase connectivity,
  verify auth fallback mode (Supabase vs local_users.json), audit user usage/scrapbook/auto-mail
  data integrity, or troubleshoot login/withdrawal issues on the IT News service.
---

# Supabase 뉴스웹 운영 점검 절차

연결된 `newsweb-ops` MCP 서버와 관리자 페이지(`/admin.html`)의 운영 점검 API를 통해 Supabase Auth/API 연동 상태, 로컬 인증 폴백 모드 전환 여부, 회원·사용량·자동메일·감사로그 무결성을 점검하는 표준 절차입니다.

## 사전 조건
- MCP 설정: `~/.gemini/config/mcp_config.json`의 `newsweb-ops` MCP 서버가 활성화되어 있어야 합니다.
- 환경변수: `.env` 또는 Render 대시보드에 `SUPABASE_URL`, `SUPABASE_ANON_KEY`, (선택) `SUPABASE_SERVICE_ROLE_KEY`가 설정되어 있어야 합니다.

## 점검 절차

### 1단계: Supabase Auth 엔드포인트 및 로컬 폴백 점검 (`newsweb-ops` MCP)
1. `newsweb-ops` MCP의 `check_supabase_ops` 도구를 호출합니다.
2. 다음 항목을 순서대로 확인합니다:
   - `supabaseConfigured`: `SUPABASE_URL` 및 `SUPABASE_ANON_KEY` 존재 여부
   - `supabaseAuthSettings.ok`: `${SUPABASE_URL}/auth/v1/settings` HTTP `200` 응답 여부
   - `authMode`:
     - `"supabase"`: Supabase 정상 연결 모드
     - `"local_fallback"`: Supabase DNS/네트워크 불가로 로컬 인증(`/api/auth/signup`, `/api/auth/login`) 자동 전환 상태
   - `hasServiceRoleKey`: 회원 탈퇴 시 Supabase Auth 계정 영구 삭제(`delete_supabase_user`) 가능 여부

### 2단계: 뉴스웹 실서비스 반영 상태 교차 검증
1. `newsweb-ops` MCP의 `check_newsweb_live`를 실행해 `/api/config` 응답의 `supabaseAvailable` 및 `supabaseReason`을 확인합니다.
2. 프론트엔드(`/`) 헤더의 인증 상태 배지가 서버 판단과 일치하는지 확인합니다 (`Supabase 연결됨` 또는 `로컬 인증 모드`).
3. `playwright` MCP로 로그인 모달(`#open-login-btn`)을 열어 회원가입/로그인 및 새로고침 후 세션 유지(`/api/user/usage`)가 정상인지 확인합니다.

### 3단계: 운영 데이터 및 관리자 페이지 점검 (`/admin.html`)
1. `/admin.html` 관리자 대시보드에 접속해 **"MCP 연동 · 라이브 & Supabase 운영 점검 (SKILL.md)"** 섹션에서 **[Supabase 운영 점검 실행]**을 클릭합니다 (`/api/admin/ops-check?target=supabase`).
2. 다음 운영 데이터 무결성을 점검합니다:
   - `localStorageFiles`: `user_usage.json`, `local_users.json`, `user_scrapbook.json`, `auto_mail_subscriptions.json`, `activity_logs.json` 모두 `validJson: true`인지 확인
   - 감사 로그(`activity_logs.json`)의 최근 `LOGIN_FAIL`, `SIGNUP`, `WITHDRAW`, `AUTO_MAIL_SUBSCRIBE`, `AUTO_MAIL_UNSUBSCRIBE` 이상 여부 확인
   - 탈퇴 계정(`isWithdrawn: true`)이 차단/로그인 불가 상태로 유지되고 있는지 확인

### 4단계: 장애 대응 기준
- **Supabase `Name or service not known` / 타임아웃 발생 시**:
  1. Supabase 프로젝트 일시 중지(Paused) 또는 URL 변경 여부를 Supabase 대시보드에서 확인합니다.
  2. 프로젝트 복구 전까지 서비스는 `local_fallback` 모드로 자동 유지됩니다. 단, Render 무료 플랜(`plan: free`)에서는 재시작/재배포 시 로컬 파일(`local_users.json`)이 초기화될 수 있으므로 필요 시 Supabase 프로젝트 복구 후 `.env` 및 Render 환경변수를 갱신하고 재배포합니다.
- **최종 보고**: `authMode`, `supabaseAuthSettings` 응답 코드, `hasServiceRoleKey` 여부, 각 JSON 저장소 상태, 후속 조치 필요 여부를 보고합니다.

## 30분 주기 자동 점검 연동
- **백엔드 데몬 (`server.py`)**: 30분(`1800초`)마다 `check_supabase_available(force=True)` 및 운영 JSON 저장소(`user_usage.json`, `local_users.json`, `user_scrapbook.json`, `auto_mail_subscriptions.json`, `activity_logs.json`) 무결성을 자동 검증하여 `ops_check_history.json`에 기록합니다.
- **Antigravity 스케줄**: 에이전트 세션의 30분 주기 크론(`*/30 * * * *`)이 `check_supabase_ops`를 호출해 Supabase 연결 상태 및 저장소 무결성을 자동 점검합니다.
