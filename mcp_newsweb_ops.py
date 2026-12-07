#!/usr/bin/env python3
"""
IT News 웹 서비스 및 Supabase 운영 점검용 Stdio MCP 서버 (JSON-RPC 2.0).

외부 패키지 없이 Python 표준 라이브러리만으로 동작하며,
뉴스웹 라이브 상태 점검, 관리자 API 인증 점검, Supabase 연동 상태 점검,
로컬 인증/스크랩/자동메일 데이터 무결성 점검 및 E2E 테스트 실행 도구를 제공합니다.
"""

import json
import os
import subprocess
import sys
import time
import urllib.error
import urllib.request
from pathlib import Path

BASE_DIR = Path(__file__).resolve().parent
ENV_PATH = BASE_DIR / ".env"
DEFAULT_LIVE_URL = "https://it-news-gemini.onrender.com"


def _load_env():
    env_map = dict(os.environ)
    if ENV_PATH.exists():
        for line in ENV_PATH.read_text(encoding="utf-8").splitlines():
            line = line.strip()
            if not line or line.startswith("#") or "=" not in line:
                continue
            k, v = line.split("=", 1)
            env_map.setdefault(k.strip(), v.strip().strip("'\""))
    return env_map


def _http_get_json(url, headers=None, timeout=10):
    req = urllib.request.Request(url, headers=headers or {})
    start = time.time()
    try:
        with urllib.request.urlopen(req, timeout=timeout) as res:
            body = res.read().decode("utf-8", errors="replace")
            elapsed_ms = round((time.time() - start) * 1000)
            try:
                parsed = json.loads(body)
            except Exception:
                parsed = body[:500]
            return {"ok": 200 <= res.status < 400, "status": res.status, "elapsedMs": elapsed_ms, "data": parsed}
    except urllib.error.HTTPError as e:
        elapsed_ms = round((time.time() - start) * 1000)
        body = e.read().decode("utf-8", errors="replace")
        return {"ok": False, "status": e.code, "elapsedMs": elapsed_ms, "error": body[:400]}
    except Exception as e:
        elapsed_ms = round((time.time() - start) * 1000)
        return {"ok": False, "status": 0, "elapsedMs": elapsed_ms, "error": str(e)}


def _http_post_json(url, payload, headers=None, timeout=10):
    hdrs = {"Content-Type": "application/json"}
    if headers:
        hdrs.update(headers)
    req = urllib.request.Request(
        url,
        data=json.dumps(payload).encode("utf-8"),
        headers=hdrs,
        method="POST",
    )
    start = time.time()
    try:
        with urllib.request.urlopen(req, timeout=timeout) as res:
            body = res.read().decode("utf-8", errors="replace")
            elapsed_ms = round((time.time() - start) * 1000)
            try:
                parsed = json.loads(body)
            except Exception:
                parsed = body[:500]
            return {"ok": 200 <= res.status < 400, "status": res.status, "elapsedMs": elapsed_ms, "data": parsed}
    except urllib.error.HTTPError as e:
        elapsed_ms = round((time.time() - start) * 1000)
        body = e.read().decode("utf-8", errors="replace")
        return {"ok": False, "status": e.code, "elapsedMs": elapsed_ms, "error": body[:400]}
    except Exception as e:
        elapsed_ms = round((time.time() - start) * 1000)
        return {"ok": False, "status": 0, "elapsedMs": elapsed_ms, "error": str(e)}


def tool_check_newsweb_live(args):
    """뉴스웹 라이브(또는 지정 URL) 헬스, 설정, 관리자 로그인 및 통계 API 점검."""
    env = _load_env()
    base_url = str(args.get("baseUrl") or DEFAULT_LIVE_URL).rstrip("/")

    health = _http_get_json(f"{base_url}/health")
    config = _http_get_json(f"{base_url}/api/config")
    admin_page = _http_get_json(f"{base_url}/admin.html")

    admin_check = {"skipped": True, "reason": "ADMIN_USERNAME/ADMIN_PASSWORD 미설정"}
    admin_user = env.get("ADMIN_USERNAME", "").strip()
    admin_pw = env.get("ADMIN_PASSWORD", "").strip()
    if admin_user and admin_pw:
        login_res = _http_post_json(
            f"{base_url}/api/admin/login",
            {"username": admin_user, "password": admin_pw},
        )
        if login_res.get("ok") and isinstance(login_res.get("data"), dict):
            token = login_res["data"].get("token", "")
            stats_res = _http_get_json(
                f"{base_url}/api/admin/stats",
                headers={"Authorization": f"Bearer {token}"},
            )
            admin_check = {
                "loginOk": True,
                "statsOk": stats_res.get("ok", False),
                "stats": stats_res.get("data", {}).get("stats") if isinstance(stats_res.get("data"), dict) else None,
            }
        else:
            admin_check = {"loginOk": False, "status": login_res.get("status"), "error": login_res.get("error")}

    overall_ok = bool(health.get("ok") and config.get("ok") and admin_page.get("ok"))
    return {
        "targetUrl": base_url,
        "overallOk": overall_ok,
        "health": health,
        "config": config,
        "adminPageStatus": admin_page.get("status"),
        "adminApiCheck": admin_check,
    }


def tool_check_supabase_ops(args):
    """Supabase Auth/REST 연결 상태 및 로컬 폴백 운영 파일 무결성 점검."""
    env = _load_env()
    sb_url = env.get("SUPABASE_URL", "").strip().rstrip("/")
    sb_anon = env.get("SUPABASE_ANON_KEY", "").strip()
    has_service_key = bool(env.get("SUPABASE_SERVICE_ROLE_KEY", "").strip())

    auth_settings = None
    if sb_url and sb_anon:
        auth_settings = _http_get_json(
            f"{sb_url}/auth/v1/settings",
            headers={"apikey": sb_anon, "Content-Type": "application/json"},
            timeout=5,
        )
    else:
        auth_settings = {"ok": False, "status": 0, "error": "SUPABASE_URL 또는 SUPABASE_ANON_KEY 미설정"}

    local_files = {}
    for name in [
        "user_usage.json",
        "local_users.json",
        "user_scrapbook.json",
        "auto_mail_subscriptions.json",
        "activity_logs.json",
    ]:
        p = BASE_DIR / name
        if not p.exists():
            local_files[name] = {"exists": False, "count": 0}
            continue
        try:
            data = json.loads(p.read_text(encoding="utf-8"))
            count = len(data) if isinstance(data, (dict, list)) else 0
            local_files[name] = {"exists": True, "validJson": True, "count": count}
        except Exception as e:
            local_files[name] = {"exists": True, "validJson": False, "error": str(e)}

    active_mail_subs = 0
    subs_path = BASE_DIR / "auto_mail_subscriptions.json"
    if subs_path.exists():
        try:
            subs_data = json.loads(subs_path.read_text(encoding="utf-8"))
            for user_subs in subs_data.values():
                if isinstance(user_subs, dict):
                    active_mail_subs += sum(1 for s in user_subs.values() if isinstance(s, dict) and s.get("active"))
        except Exception:
            pass

    return {
        "supabaseConfigured": bool(sb_url and sb_anon),
        "supabaseUrl": sb_url,
        "hasServiceRoleKey": has_service_key,
        "supabaseAuthSettings": auth_settings,
        "authMode": "supabase" if auth_settings.get("ok") else "local_fallback",
        "localStorageFiles": local_files,
        "activeAutoMailSubscriptions": active_mail_subs,
    }


def tool_run_newsweb_e2e(args):
    """Playwright 기반 뉴스웹 E2E 검사(test_news_page.py) 실행."""
    target_url = str(args.get("baseUrl") or DEFAULT_LIVE_URL).rstrip("/")
    test_script = BASE_DIR / "test_news_page.py"
    if not test_script.exists():
        return {"ok": False, "error": "test_news_page.py 파일을 찾을 수 없습니다."}
    try:
        proc = subprocess.run(
            [sys.executable, str(test_script), "--url", target_url],
            cwd=str(BASE_DIR),
            capture_output=True,
            text=True,
            timeout=90,
        )
        return {
            "ok": proc.returncode == 0,
            "exitCode": proc.returncode,
            "targetUrl": target_url,
            "output": (proc.stdout or "") + ("\n" + proc.stderr if proc.stderr else ""),
        }
    except Exception as e:
        return {"ok": False, "error": str(e)}


TOOLS = [
    {
        "name": "check_newsweb_live",
        "description": "뉴스웹 라이브 또는 로컬 서버의 /health, /api/config, /admin.html, 관리자 로그인 및 통계를 점검합니다.",
        "inputSchema": {
            "type": "object",
            "properties": {
                "baseUrl": {
                    "type": "string",
                    "description": f"점검 대상 Base URL (기본값: {DEFAULT_LIVE_URL})"
                }
            }
        },
    },
    {
        "name": "check_supabase_ops",
        "description": "Supabase Auth(/auth/v1/settings) 연결 상태와 로컬 폴백 운영 파일(회원/사용량/스크랩/자동메일/로그) 무결성을 점검합니다.",
        "inputSchema": {
            "type": "object",
            "properties": {}
        },
    },
    {
        "name": "run_newsweb_e2e",
        "description": "test_news_page.py를 실행하여 메인 페이지, 검색 UI, 다이어그램, 모바일 뷰포트, 관리자 페이지(/admin.html) E2E 상태를 검증합니다.",
        "inputSchema": {
            "type": "object",
            "properties": {
                "baseUrl": {
                    "type": "string",
                    "description": f"E2E 테스트 대상 URL (기본값: {DEFAULT_LIVE_URL})"
                }
            }
        },
    },
]

TOOL_HANDLERS = {
    "check_newsweb_live": tool_check_newsweb_live,
    "check_supabase_ops": tool_check_supabase_ops,
    "run_newsweb_e2e": tool_run_newsweb_e2e,
}


def _send_response(msg):
    sys.stdout.write(json.dumps(msg, ensure_ascii=False) + "\n")
    sys.stdout.flush()


def main():
    for raw_line in sys.stdin:
        line = raw_line.strip()
        if not line:
            continue
        try:
            req = json.loads(line)
        except Exception:
            continue

        req_id = req.get("id")
        method = req.get("method", "")
        params = req.get("params") or {}

        # Notifications (no id) do not receive responses
        if req_id is None:
            continue

        if method == "initialize":
            client_version = params.get("protocolVersion", "2024-11-05")
            _send_response({
                "jsonrpc": "2.0",
                "id": req_id,
                "result": {
                    "protocolVersion": client_version,
                    "capabilities": {"tools": {}},
                    "serverInfo": {"name": "newsweb-ops", "version": "1.0.0"},
                },
            })
        elif method == "ping":
            _send_response({"jsonrpc": "2.0", "id": req_id, "result": {}})
        elif method == "tools/list":
            _send_response({"jsonrpc": "2.0", "id": req_id, "result": {"tools": TOOLS}})
        elif method == "tools/call":
            tool_name = params.get("name", "")
            tool_args = params.get("arguments") or {}
            handler = TOOL_HANDLERS.get(tool_name)
            if not handler:
                _send_response({
                    "jsonrpc": "2.0",
                    "id": req_id,
                    "error": {"code": -32601, "message": f"Unknown tool: {tool_name}"},
                })
                continue
            try:
                result = handler(tool_args)
                _send_response({
                    "jsonrpc": "2.0",
                    "id": req_id,
                    "result": {
                        "content": [{"type": "text", "text": json.dumps(result, ensure_ascii=False, indent=2)}],
                        "isError": False,
                    },
                })
            except Exception as e:
                _send_response({
                    "jsonrpc": "2.0",
                    "id": req_id,
                    "result": {
                        "content": [{"type": "text", "text": f"Error: {e}"}],
                        "isError": True,
                    },
                })
        else:
            _send_response({
                "jsonrpc": "2.0",
                "id": req_id,
                "error": {"code": -32601, "message": f"Method not found: {method}"},
            })


if __name__ == "__main__":
    main()
