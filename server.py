import json
import os
import re
import subprocess
import importlib.util
import sys
import time
import threading
import hashlib
import hmac
import secrets
from datetime import datetime, date, timedelta, timezone
from http import HTTPStatus
from http.server import SimpleHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from urllib.parse import urlparse, quote_plus, parse_qs
import io
import zipfile
import xml.sax.saxutils
import urllib.request
import urllib.error
import xml.etree.ElementTree as ET
import smtplib
from email.mime.multipart import MIMEMultipart
from email.mime.text import MIMEText

BASE_DIR = Path(__file__).resolve().parent
ENV_PATH = BASE_DIR / ".env"
USAGE_DB_PATH = BASE_DIR / "user_usage.json"
LOCAL_USERS_DB_PATH = BASE_DIR / "local_users.json"
LOCAL_AUTH_SECRET_PATH = BASE_DIR / ".local_auth_secret"
ADMIN_CREDENTIALS_PATH = BASE_DIR / "admin_credentials.json"

# 대한민국 표준시(KST, UTC+9) 타임존 설정
KST = timezone(timedelta(hours=9))

def now_kst():
    """현재 한국 표준시(KST) datetime 객체 반환"""
    return datetime.now(KST)

def now_kst_str(fmt="%Y-%m-%d %H:%M:%S"):
    """현재 한국 표준시(KST) 포맷팅 문자열 반환"""
    return now_kst().strftime(fmt)

def today_kst_str():
    """현재 한국 표준시(KST) 기준 날짜 문자열(YYYY-MM-DD) 반환"""
    return now_kst().date().isoformat()

# 일일 사용자당 Gemini 호출 허용 횟수
DEFAULT_DAILY_LIMIT = 10
QUERY_LOGS_PATH = BASE_DIR / "query_logs.json"
ACTIVITY_LOGS_PATH = BASE_DIR / "activity_logs.json"
SCRAPBOOK_DB_PATH = BASE_DIR / "user_scrapbook.json"
AUTO_MAIL_SUBSCRIPTIONS_PATH = BASE_DIR / "auto_mail_subscriptions.json"
OPS_CHECK_HISTORY_PATH = BASE_DIR / "ops_check_history.json"
PLAYWRIGHT_CHECK_HISTORY_PATH = BASE_DIR / "playwright_check_history.json"
AUTO_HEAL_HISTORY_PATH = BASE_DIR / "auto_heal_history.json"
OPS_CHECK_INTERVAL_SECONDS = 1800  # 30분마다 SKILL.md 기반 자동 점검
REPORTS_DIR = BASE_DIR / "reports"
REPORTS_DIR.mkdir(parents=True, exist_ok=True)

_ops_check_lock = threading.Lock()
_playwright_check_lock = threading.Lock()
_auto_heal_lock = threading.Lock()
_server_listen_port = 8000
_ops_scheduler_state = {
    "enabled": True,
    "intervalMinutes": 30,
    "lastAutoCheckedAt": "",
    "nextAutoCheckedAt": "",
}

# 역할별 기본 일일 한도
ROLE_DEFAULTS = {
    "user": 10,
    "vip": 50,
    "admin": 9999,
    "blocked": 0,
    "withdrawn": 0
}

# 중복 요청 및 동시 중복 처리 방지 (Deduplication Lock & In-flight Tracker)
_active_chat_requests = set()
_active_chat_lock = threading.Lock()

# .env 파일 수동 로드 (외부 패키지 의존성 방지 및 호환성 확보)
def load_env_file():
    if not ENV_PATH.exists():
        return
    try:
        with open(ENV_PATH, "r", encoding="utf-8") as f:
            for line in f:
                line = line.strip()
                if not line or line.startswith("#") or "=" not in line:
                    continue
                k, v = line.split("=", 1)
                os.environ[k.strip()] = v.strip().strip("'\"")
    except Exception:
        pass

load_env_file()

def get_gemini_config():
    load_env_file()
    api_key = os.environ.get("GEMINI_API_KEY", "").strip()
    model_name = os.environ.get("GEMINI_MODEL", "").strip() or "gemini-3.1-flash-lite"
    return api_key, model_name

def get_supabase_config():
    url = os.environ.get("SUPABASE_URL", "").strip().rstrip("/")
    anon_key = os.environ.get("SUPABASE_ANON_KEY", "").strip()
    service_role_key = os.environ.get("SUPABASE_SERVICE_ROLE_KEY", "").strip()
    return url, anon_key, service_role_key

def get_admin_config():
    admin_username = os.environ.get("ADMIN_USERNAME", "admin").strip()
    admin_password = os.environ.get("ADMIN_PASSWORD", "admin1234").strip()
    admin_emails = [e.strip().lower() for e in os.environ.get("ADMIN_EMAILS", "admin@itnews.com").split(",") if e.strip()]
    if admin_username and "@" in admin_username:
        admin_emails.append(admin_username.lower())
    return admin_username, admin_password, admin_emails

def is_admin_email(email):
    if not email:
        return False
    _, _, admin_emails = get_admin_config()
    return email.lower() in admin_emails


# ----------------- IT 분야 정의 및 자동 메일 구독 관리 -----------------
CATEGORIES_DEF = [
    ("인공지능 (AI)", ["인공지능", "ai", "머신러닝", "딥러닝", "llm", "gpt", "gemini", "openai", "챗봇", "생성형", "deepmind"]),
    ("클라우드 & 인프라", ["클라우드", "cloud", "aws", "azure", "gcp", "인프라", "서버", "쿠버네티스", "도커", "가상화", "devops"]),
    ("사이버 보안", ["보안", "해킹", "랜섬웨어", "악성코드", "취약점", "백신", "방화벽", "security", "피싱", "개인정보"]),
    ("빅데이터 & 분석", ["빅데이터", "데이터", "분석", "hadoop", "spark", "sql", "데이터베이스"]),
    ("블록체인 & Web3", ["블록체인", "가상자산", "비트코인", "이더리움", "코인", "web3", "nft", "암호화폐", "디파이"]),
    ("모바일 & 스마트 기기", ["스마트폰", "아이폰", "갤럭시", "안드로이드", "ios", "모바일", "웨어러블", "디바이스", "태블릿"])
]

def detect_article_category(title, desc=""):
    """기사 제목과 요약문 키워드를 분석하여 소속 IT 분야를 판별"""
    text = (str(title) + " " + str(desc)).lower()
    for cat_name, keywords in CATEGORIES_DEF:
        for kw in keywords:
            if kw in text:
                return cat_name
    return "기타 IT"

def _load_mail_subscriptions():
    if not AUTO_MAIL_SUBSCRIPTIONS_PATH.exists():
        return {}
    try:
        with open(AUTO_MAIL_SUBSCRIPTIONS_PATH, "r", encoding="utf-8") as f:
            return json.load(f)
    except Exception:
        return {}

def _save_mail_subscriptions(data):
    try:
        with open(AUTO_MAIL_SUBSCRIPTIONS_PATH, "w", encoding="utf-8") as f:
            json.dump(data, f, ensure_ascii=False, indent=2)
    except Exception as e:
        print(f"[자동 메일 구독 DB 저장 실패] {e}")

def get_smtp_config():
    """이메일 전송을 위한 SMTP 설정 로드"""
    load_env_file()
    raw_host = os.environ.get("SMTP_HOST", "").strip().strip('"').strip("'")
    host = raw_host or "smtp.gmail.com"
    if "@" in host or " " in host:
        host = "smtp.gmail.com"
    port_str = os.environ.get("SMTP_PORT", "").strip().strip('"').strip("'") or "587"
    try:
        port = int(port_str)
    except ValueError:
        port = 587
    user = os.environ.get("SMTP_USER", "").strip()
    password = os.environ.get("SMTP_PASSWORD", "").strip()
    from_email = os.environ.get("SMTP_FROM", "").strip() or user or "noreply@itnews.com"
    return {
        "host": host,
        "port": port,
        "user": user,
        "password": password,
        "from_email": from_email,
        "configured": bool(user and password)
    }

def send_news_email(target_email, category_name, summary_text, articles):
    """
    IT 뉴스 요약 및 기사 목록을 지정된 사용자 이메일로 전송.
    SMTP 미설정 시에도 에러 없이 가상 발송 처리하여 안정성을 보장합니다.
    """
    clean_target = str(target_email).strip()
    if not clean_target or "@" not in clean_target:
        return False, "올바른 이메일 주소를 입력해 주세요."

    smtp_cfg = get_smtp_config()
    now_display = now_kst_str("%Y년 %m월 %d일 %H:%M")

    articles_html = ""
    for idx, art in enumerate(articles[:5], 1):
        title = xml.sax.saxutils.escape(art.get("title", ""))
        source = xml.sax.saxutils.escape(art.get("source", "IT News"))
        desc = xml.sax.saxutils.escape(art.get("description", ""))
        link = art.get("link", "#")
        articles_html += f"""
        <div style="margin-bottom: 16px; padding: 14px; background-color: #f8fafc; border-radius: 10px; border-left: 4px solid #0284c7;">
            <div style="font-size: 11px; color: #64748b; font-weight: 600; margin-bottom: 4px;">[{source}]</div>
            <a href="{link}" target="_blank" style="font-size: 14px; font-weight: bold; color: #0f172a; text-decoration: none; display: block; margin-bottom: 6px;">{idx}. {title}</a>
            <div style="font-size: 12px; color: #475569; line-height: 1.5;">{desc}</div>
        </div>
        """

    html_content = f"""
    <!DOCTYPE html>
    <html>
    <head>
        <meta charset="utf-8">
    </head>
    <body style="font-family: -apple-system, BlinkMacSystemFont, 'Segoe UI', Roboto, Helvetica, Arial, sans-serif; background-color: #f1f5f9; padding: 20px; color: #1e293b;">
        <div style="max-width: 600px; margin: 0 auto; background: #ffffff; border-radius: 16px; overflow: hidden; box-shadow: 0 4px 12px rgba(0,0,0,0.08); border: 1px solid #e2e8f0;">
            <div style="background: linear-gradient(135deg, #0f172a, #1e293b); padding: 24px 20px; text-align: center;">
                <span style="font-size: 28px;">⚡</span>
                <h1 style="color: #ffffff; font-size: 20px; margin: 8px 0 4px 0; font-weight: 800;">IT News Daily Briefing</h1>
                <p style="color: #38bdf8; font-size: 13px; margin: 0; font-weight: 600;">관심 분야 [{category_name}] 매일 맞춤 AI 뉴스 요약 리포트</p>
            </div>
            
            <div style="padding: 24px 20px;">
                <p style="font-size: 12px; color: #94a3b8; margin: 0 0 16px 0;">발송 일시: {now_display} (KST) | 수신: {clean_target}</p>
                
                <div style="background-color: #f0fdf4; border: 1px solid #bbf7d0; border-radius: 12px; padding: 18px; margin-bottom: 24px;">
                    <h2 style="color: #166534; font-size: 15px; margin-top: 0; margin-bottom: 12px; display: flex; align-items: center; gap: 6px;">
                        <span>💡</span> 오늘의 핵심 AI 브리핑
                    </h2>
                    <div style="font-size: 14px; line-height: 1.75; color: #1e293b;">{xml.sax.saxutils.escape(summary_text or "AI 요약 브리핑을 생성하지 못했습니다.").replace(chr(10), "<br>")}</div>
                </div>

                <h3 style="color: #0f172a; font-size: 15px; margin-bottom: 14px; border-bottom: 2px solid #e2e8f0; padding-bottom: 8px;">
                    📰 주요 최신 기사 ({len(articles[:5])}건)
                </h3>
                {articles_html}

                <div style="margin-top: 30px; padding-top: 18px; border-top: 1px solid #e2e8f0; text-align: center; font-size: 11px; color: #94a3b8;">
                    본 메일은 IT News 스크랩 기반 맞춤 자동 알림 설정에 의해 발송되었습니다.<br>
                    설정 변경 또는 수신 해제는 IT News 나만의 스크랩북 화면에서 언제든 가능합니다.
                </div>
            </div>
        </div>
    </body>
    </html>
    """

    gas_webhook_url = os.environ.get("GAS_MAIL_WEBHOOK_URL", "").strip().strip('"').strip("'")
    if gas_webhook_url:
        try:
            plain_articles = "\n".join(
                [f"- {a.get('title', '')} ({a.get('source', 'IT News')}): {a.get('link', '')}" for a in (articles or [])[:5]]
            )
            full_text_body = f"[IT News] {category_name} AI 뉴스 브리핑\n\n{summary_text or '요약 내용이 없습니다.'}\n\n[주요 최신 기사]\n{plain_articles}"
            payload = json.dumps({
                "to": clean_target,
                "subject": f"[IT News] '{category_name}' 최신 뉴스 AI 요약 브리핑 ({now_kst().strftime('%m/%d %H:%M')})",
                "body": full_text_body,
                "text": full_text_body,
                "textBody": full_text_body,
                "html": html_content,
                "htmlBody": html_content,
            }).encode("utf-8")
            req = urllib.request.Request(
                gas_webhook_url,
                data=payload,
                headers={"Content-Type": "application/json"},
                method="POST",
            )
            with urllib.request.urlopen(req, timeout=15) as resp:
                resp_body = resp.read().decode("utf-8", errors="ignore")
                print(f"[이메일 발송 성공] Google Apps Script 전송 완료 -> {clean_target} ({category_name}): {resp_body[:200]}")
                return True, f"'{clean_target}'(으)로 AI 요약 뉴스 메일이 성공적으로 전송되었습니다."
        except Exception as e:
            print(f"[Google Apps Script 전송 오류] {e}")
            return False, f"이메일 전송 중 오류가 발생했습니다 (Google Apps Script): {e}"

    if smtp_cfg["configured"]:
        import socket
        last_err = None
        # Render 등 클라우드 환경에서 IPv6 미지원으로 인한 [Errno 101] Network is unreachable 방지
        orig_getaddrinfo = socket.getaddrinfo
        def _ipv4_getaddrinfo(host, port, family=0, type=0, proto=0, flags=0):
            return orig_getaddrinfo(host, port, socket.AF_INET, type, proto, flags)

        try:
            socket.getaddrinfo = _ipv4_getaddrinfo
            ports_to_try = [smtp_cfg["port"]]
            if smtp_cfg["port"] == 587:
                ports_to_try.append(465)

            for try_port in ports_to_try:
                try:
                    msg = MIMEMultipart("alternative")
                    msg["Subject"] = f"[IT News] '{category_name}' 매일 최신 뉴스 AI 요약 브리핑"
                    msg["From"] = smtp_cfg["from_email"]
                    msg["To"] = clean_target

                    part_text = MIMEText(summary_text, "plain", "utf-8")
                    part_html = MIMEText(html_content, "html", "utf-8")
                    msg.attach(part_text)
                    msg.attach(part_html)

                    if try_port == 465:
                        server = smtplib.SMTP_SSL(smtp_cfg["host"], try_port, timeout=10)
                    else:
                        server = smtplib.SMTP(smtp_cfg["host"], try_port, timeout=10)
                        server.starttls()

                    server.login(smtp_cfg["user"], smtp_cfg["password"])
                    server.sendmail(smtp_cfg["from_email"], [clean_target], msg.as_string())
                    server.quit()
                    print(f"[이메일 발송 성공] SMTP 전송 완료 (port={try_port}) -> {clean_target} ({category_name})")
                    return True, f"'{clean_target}'(으)로 뉴스 요약본이 성공적으로 전송되었습니다."
                except Exception as e:
                    last_err = e
                    print(f"[SMTP 전송 시도 실패] host={smtp_cfg['host']}, port={try_port} -> {e}")
        finally:
            socket.getaddrinfo = orig_getaddrinfo

        return False, f"이메일 전송 중 SMTP 오류가 발생했습니다 (host={smtp_cfg['host']}, port={smtp_cfg['port']}): {last_err}"
    else:
        print(f"[이메일 발송 실패] SMTP 미설정 상태 - 수신자: {clean_target}, 분야: {category_name}")
        return False, "SMTP 메일 서버 설정(SMTP_HOST, SMTP_USER, SMTP_PASSWORD)이 되어 있지 않아 이메일을 발송할 수 없습니다."

def _start_auto_mail_background_scheduler():
    """사용자가 지정한 매일 발송 시간에 맞춰 해당 IT분야 최신 뉴스 요약본을 자동 발송하는 백그라운드 데몬"""
    def _worker():
        while True:
            try:
                now = now_kst()
                current_hour = f"{now.hour:02d}:00"
                today_date = today_kst_str()

                subs_db = _load_mail_subscriptions()
                changed = False

                for user_id, user_subs in subs_db.items():
                    for cat_name, sub in user_subs.items():
                        if not sub.get("active"):
                            continue
                        sched_time = sub.get("sendTime", "09:00")
                        last_sent = sub.get("lastSentDate")
                        target_email = sub.get("email", "").strip()

                        if sched_time == current_hour and last_sent != today_date and target_email:
                            print(f"[자동 발송 실행] {user_id} - 분야: {cat_name}, 시간: {sched_time}, 수신: {target_email}")
                            articles = fetch_news_articles(cat_name, limit=5)
                            summary = generate_gemini_summary(cat_name, articles)
                            send_news_email(target_email, cat_name, summary, articles)

                            sub["lastSentDate"] = today_date
                            sub["lastSentAt"] = now_kst_str()
                            changed = True

                            add_activity_log(
                                user_id=user_id,
                                email=target_email,
                                action="AUTO_MAIL_SENT",
                                details=f"[{cat_name}] 매일 자동 요약 메일 발송 완료 ({sched_time})",
                                category="ai"
                            )

                if changed:
                    _save_mail_subscriptions(subs_db)

            except Exception as e:
                print(f"[자동 메일 스케줄러 오류] {e}")

            time.sleep(60)

    t = threading.Thread(target=_worker, daemon=True)
    t.start()

# ----------------- 사용자 사용량(쿼터) 및 로그 관리 -----------------
def _load_usage_data():
    if not USAGE_DB_PATH.exists():
        return {}
    try:
        with open(USAGE_DB_PATH, "r", encoding="utf-8") as f:
            return json.load(f)
    except Exception:
        return {}

def _save_usage_data(data):
    try:
        with open(USAGE_DB_PATH, "w", encoding="utf-8") as f:
            json.dump(data, f, ensure_ascii=False, indent=2)
    except Exception as e:
        print(f"[경고] 사용량 데이터 저장 실패: {e}")

def _load_scrapbook_data():
    if not SCRAPBOOK_DB_PATH.exists():
        return {}
    try:
        with open(SCRAPBOOK_DB_PATH, "r", encoding="utf-8") as f:
            return json.load(f)
    except Exception:
        return {}

def _save_scrapbook_data(data):
    try:
        with open(SCRAPBOOK_DB_PATH, "w", encoding="utf-8") as f:
            json.dump(data, f, ensure_ascii=False, indent=2)
    except Exception as e:
        print(f"[경고] 스크랩북 데이터 저장 실패: {e}")

def _load_activity_logs():
    if not ACTIVITY_LOGS_PATH.exists():
        # 기존 query_logs.json이 있으면 마이그레이션 시도
        if QUERY_LOGS_PATH.exists():
            try:
                with open(QUERY_LOGS_PATH, "r", encoding="utf-8") as f:
                    q_logs = json.load(f)
                    migrated = []
                    for q in q_logs:
                        migrated.append({
                            "id": f"log_{int(time.time()*1000)}",
                            "timestamp": q.get("timestamp", ""),
                            "userId": q.get("userId", ""),
                            "email": q.get("email", ""),
                            "action": "CHAT_QUERY",
                            "category": "ai",
                            "details": f"AI 뉴스 검색: '{q.get('query', '')}'",
                            "ip": "-"
                        })
                    return migrated
            except Exception:
                pass
        return []
    try:
        with open(ACTIVITY_LOGS_PATH, "r", encoding="utf-8") as f:
            return json.load(f)
    except Exception:
        return []

def add_activity_log(user_id, email, action, details, category="general", ip="-"):
    """사용자 활동 로그 추가 (최대 500건 보관, KST 한국 표준시 기준)"""
    now_str = now_kst_str()
    entry = {
        "id": f"act_{int(time.time()*1000)}",
        "timestamp": now_str,
        "userId": user_id or "-",
        "email": email or "익명",
        "action": action,
        "category": category,
        "details": details,
        "ip": ip or "-"
    }
    try:
        logs = _load_activity_logs()
        logs.insert(0, entry)
        logs = logs[:500]  # 최근 500개 유지
        with open(ACTIVITY_LOGS_PATH, "w", encoding="utf-8") as f:
            json.dump(logs, f, ensure_ascii=False, indent=2)
    except Exception as e:
        print(f"[경고] 활동 로그 저장 실패: {e}")

# ----------------- 일일 자동 보고서 생성 및 엑셀 내보내기 -----------------
def generate_daily_report_data(target_date_str=None):
    """지정된 날짜(기본 오늘 KST)의 사용자 이용 기록을 집계 분석하여 일일 보고서 데이터 생성"""
    if not target_date_str:
        target_date_str = today_kst_str()

    logs = _load_activity_logs()
    day_logs = [l for l in logs if str(l.get("timestamp", "")).startswith(target_date_str)]

    action_counts = {}
    category_counts = {}
    user_stats = {}

    for l in day_logs:
        uid = l.get("userId") or "unknown"
        email = l.get("email") or "익명"
        act = l.get("action") or "UNKNOWN"
        cat = l.get("category") or "general"

        action_counts[act] = action_counts.get(act, 0) + 1
        category_counts[cat] = category_counts.get(cat, 0) + 1

        if uid not in user_stats:
            user_stats[uid] = {
                "userId": uid,
                "email": email,
                "totalActivities": 0,
                "aiQueries": 0,
                "scraps": 0,
                "logins": 0,
                "lastAction": l.get("timestamp", "")
            }
        u = user_stats[uid]
        if email and email != "익명":
            u["email"] = email
        u["totalActivities"] += 1
        if act == "CHAT_QUERY" or cat == "ai":
            u["aiQueries"] += 1
        elif "SCRAP" in act:
            u["scraps"] += 1
        elif act in ("LOGIN", "SIGNUP", "ADMIN_LOGIN"):
            u["logins"] += 1

    users_list = sorted(user_stats.values(), key=lambda x: x["totalActivities"], reverse=True)

    report = {
        "date": target_date_str,
        "generatedAt": now_kst_str(),
        "totalActivities": len(day_logs),
        "activeUserCount": len(user_stats),
        "totalAiQueries": action_counts.get("CHAT_QUERY", 0),
        "totalScraps": sum(v for k, v in action_counts.items() if "SCRAP" in k),
        "actionCounts": action_counts,
        "categoryCounts": category_counts,
        "users": users_list
    }

    # 파일로 캐시/보관
    try:
        report_file = REPORTS_DIR / f"report_{target_date_str}.json"
        with open(report_file, "w", encoding="utf-8") as f:
            json.dump(report, f, ensure_ascii=False, indent=2)
    except Exception as e:
        print(f"[경고] 일일 보고서 파일 저장 실패: {e}")

    return report

def get_or_generate_report(target_date_str=None):
    """해당 날짜 보고서 조회 (없으면 자동 생성)"""
    if not target_date_str:
        target_date_str = today_kst_str()
    return generate_daily_report_data(target_date_str)

def list_saved_reports():
    """저장된 보고서 일자 목록 반환 (최근 순)"""
    dates = set()
    if REPORTS_DIR.exists():
        for p in REPORTS_DIR.glob("report_*.json"):
            name = p.stem.replace("report_", "")
            if len(name) == 10:
                dates.add(name)
    # 로그 파일 내 일자들도 수집
    for l in _load_activity_logs():
        ts = str(l.get("timestamp", ""))
        if len(ts) >= 10:
            dates.add(ts[:10])
    dates.add(today_kst_str())
    return sorted(list(dates), reverse=True)

def create_excel_report_bytes(report_data):
    """보고서 데이터를 오픈 표준 OOXML (.xlsx) 바이너리로 순수 Python 구현 생성"""
    target_date = report_data.get("date", "")
    gen_time = report_data.get("generatedAt", "")
    users = report_data.get("users", [])
    act_counts = report_data.get("actionCounts", {})
    cat_counts = report_data.get("categoryCounts", {})

    summary_rows = [
        ["IT News 관리자 - 일일 이용 기록 보고서"],
        ["기준 일자", target_date],
        ["생성 일시", gen_time],
        [""],
        ["[주요 지표 요약]"],
        ["활성 사용자 수 (명)", report_data.get("activeUserCount", 0)],
        ["총 활동/이용 건수 (건)", report_data.get("totalActivities", 0)],
        ["AI 뉴스 질의 건수 (건)", report_data.get("totalAiQueries", 0)],
        ["스크랩/북마크 건수 (건)", report_data.get("totalScraps", 0)],
        [""],
        ["[카테고리별 활동 건수]"],
        ["카테고리", "건수"]
    ]
    for cat, cnt in sorted(cat_counts.items(), key=lambda x: x[1], reverse=True):
        summary_rows.append([cat, cnt])

    summary_rows.append([""])
    summary_rows.append(["[상세 액션별 건수]"])
    summary_rows.append(["액션 명칭", "발생 건수"])
    for act, cnt in sorted(act_counts.items(), key=lambda x: x[1], reverse=True):
        summary_rows.append([act, cnt])

    user_rows = [
        ["사용자 ID", "이메일", "총 활동 수", "AI 질문 수", "스크랩 수", "로그인 수", "최근 활동 시간"]
    ]
    for u in users:
        user_rows.append([
            u.get("userId", ""),
            u.get("email", ""),
            u.get("totalActivities", 0),
            u.get("aiQueries", 0),
            u.get("scraps", 0),
            u.get("logins", 0),
            u.get("lastAction", "")
        ])

    sheets = [
        {"name": "일일요약", "rows": summary_rows},
        {"name": "사용자별이용기록", "rows": user_rows}
    ]

    out = io.BytesIO()
    with zipfile.ZipFile(out, "w", zipfile.ZIP_DEFLATED) as z:
        content_types = [
            '<?xml version="1.0" encoding="UTF-8" standalone="yes"?>',
            '<Types xmlns="http://schemas.openxmlformats.org/package/2006/content-types">',
            '<Default Extension="rels" ContentType="application/vnd.openxmlformats-package.relationships+xml"/>',
            '<Default Extension="xml" ContentType="application/vnd.openxmlformats-officedocument.spreadsheetml.sheet.main+xml"/>',
            '<Override PartName="/xl/workbook.xml" ContentType="application/vnd.openxmlformats-officedocument.spreadsheetml.sheet.main+xml"/>'
        ]
        for idx in range(1, len(sheets) + 1):
            content_types.append(f'<Override PartName="/xl/worksheets/sheet{idx}.xml" ContentType="application/vnd.openxmlformats-officedocument.spreadsheetml.worksheet+xml"/>')
        content_types.append('</Types>')
        z.writestr('[Content_Types].xml', ''.join(content_types))

        z.writestr('_rels/.rels',
            '<?xml version="1.0" encoding="UTF-8" standalone="yes"?>'
            '<Relationships xmlns="http://schemas.openxmlformats.org/package/2006/relationships">'
            '<Relationship Id="rId1" Type="http://schemas.openxmlformats.org/officeDocument/2006/relationships/officeDocument" Target="xl/workbook.xml"/>'
            '</Relationships>'
        )

        wb_rels = ['<?xml version="1.0" encoding="UTF-8" standalone="yes"?><Relationships xmlns="http://schemas.openxmlformats.org/package/2006/relationships">']
        for idx in range(1, len(sheets) + 1):
            wb_rels.append(f'<Relationship Id="rId{idx}" Type="http://schemas.openxmlformats.org/officeDocument/2006/relationships/worksheet" Target="worksheets/sheet{idx}.xml"/>')
        wb_rels.append('</Relationships>')
        z.writestr('xl/_rels/workbook.xml.rels', ''.join(wb_rels))

        wb = ['<?xml version="1.0" encoding="UTF-8" standalone="yes"?><workbook xmlns="http://schemas.openxmlformats.org/spreadsheetml/2006/main" xmlns:r="http://schemas.openxmlformats.org/officeDocument/2006/relationships"><sheets>']
        for idx, s in enumerate(sheets, 1):
            s_name = xml.sax.saxutils.escape(s.get("name", f"Sheet{idx}"))
            wb.append(f'<sheet name="{s_name}" sheetId="{idx}" r:id="rId{idx}"/>')
        wb.append('</sheets></workbook>')
        z.writestr('xl/workbook.xml', ''.join(wb))

        for idx, s in enumerate(sheets, 1):
            ws = ['<?xml version="1.0" encoding="UTF-8" standalone="yes"?><worksheet xmlns="http://schemas.openxmlformats.org/spreadsheetml/2006/main"><sheetData>']
            for r_i, r in enumerate(s.get("rows", []), 1):
                ws.append(f'<row r="{r_i}">')
                for c_i, v in enumerate(r, 1):
                    temp = c_i
                    col_letter = ''
                    while temp > 0:
                        temp, rem = divmod(temp - 1, 26)
                        col_letter = chr(65 + rem) + col_letter
                    ref = f'{col_letter}{r_i}'
                    if v is None:
                        continue
                    if isinstance(v, bool):
                        ws.append(f'<c r="{ref}" t="b"><v>{1 if v else 0}</v></c>')
                    elif isinstance(v, (int, float)):
                        ws.append(f'<c r="{ref}" t="n"><v>{v}</v></c>')
                    else:
                        esc = xml.sax.saxutils.escape(str(v))
                        ws.append(f'<c r="{ref}" t="inlineStr"><is><t>{esc}</t></is></c>')
                ws.append('</row>')
            ws.append('</sheetData></worksheet>')
            z.writestr(f'xl/worksheets/sheet{idx}.xml', ''.join(ws))

    return out.getvalue()

def _load_ops_check_history():
    """SKILL.md 자동/수동 운영 점검 이력 로드"""
    if not OPS_CHECK_HISTORY_PATH.exists():
        return []
    try:
        with open(OPS_CHECK_HISTORY_PATH, "r", encoding="utf-8") as f:
            data = json.load(f)
            return data if isinstance(data, list) else []
    except Exception:
        return []

def _save_ops_check_history(history):
    """SKILL.md 운영 점검 이력 저장 (최근 48건 유지)"""
    try:
        with open(OPS_CHECK_HISTORY_PATH, "w", encoding="utf-8") as f:
            json.dump(history[:48], f, ensure_ascii=False, indent=2)
    except Exception as e:
        print(f"[경고] 운영 점검 이력 저장 실패: {e}")

def _build_ops_history_entry(result, trigger="manual"):
    """운영 점검 결과에서 이력 요약 레코드 생성"""
    lc = result.get("liveCheck") or {}
    probe = lc.get("renderProbe") or {}
    sc = result.get("supabaseCheck") or {}
    storage_files = sc.get("storageFiles") or {}
    storage_valid = all(
        (not info.get("exists")) or info.get("validJson", False)
        for info in storage_files.values()
    ) if storage_files else True
    skills = result.get("skills") or []
    skills_active = sum(1 for s in skills if s.get("exists"))

    live_ok = bool(probe.get("ok")) if lc else None
    sb_ok = bool(sc.get("available")) if sc else None
    overall_ok = (live_ok is not False) and storage_valid and (skills_active == len(skills))

    return {
        "checkedAt": result.get("checkedAt", now_kst_str()),
        "trigger": trigger,
        "overallOk": overall_ok,
        "liveOk": live_ok,
        "liveStatus": probe.get("status", 0) if lc else None,
        "authMode": sc.get("authMode") if sc else None,
        "supabaseAvailable": sb_ok,
        "storageValid": storage_valid,
        "activeAutoMailCount": lc.get("activeAutoMailCount") if lc else None,
        "skillsActiveCount": skills_active,
        "skillsTotalCount": len(skills),
        "reason": sc.get("reason", "") if sc else "",
    }

def run_ops_check_suite(target="all", trigger="manual", record_history=False, next_check_at=None):
    """SKILL.md 절차(뉴스웹 라이브 & Supabase 운영 점검) 실행 및 자동 점검 상태 반환"""
    target = (target or "all").strip().lower()
    checked_at = now_kst_str()

    # 1. MCP 설정 요약 (비밀키 제외, 서버명/명령어만 노출)
    mcp_servers = []
    mcp_cfg_path = Path.home() / ".gemini" / "config" / "mcp_config.json"
    if mcp_cfg_path.exists():
        try:
            mcp_data = json.loads(mcp_cfg_path.read_text(encoding="utf-8"))
            for srv_name, srv_cfg in (mcp_data.get("mcpServers") or {}).items():
                mcp_servers.append({
                    "name": srv_name,
                    "transport": "http" if srv_cfg.get("url") else "stdio",
                    "command": srv_cfg.get("command") or srv_cfg.get("url") or "-"
                })
        except Exception:
            pass

    # 2. SKILL.md 절차 파일 로드
    skills_meta = [
        ("newsweb-live-check", "뉴스웹 라이브 점검 절차"),
        ("supabase-newsweb-ops-check", "Supabase 뉴스웹 운영 점검 절차"),
    ]
    skills_info = []
    for slug, label in skills_meta:
        skill_path = BASE_DIR / ".agents" / "skills" / slug / "SKILL.md"
        exists = skill_path.exists()
        content = skill_path.read_text(encoding="utf-8") if exists else ""
        skills_info.append({
            "slug": slug,
            "title": label,
            "path": f".agents/skills/{slug}/SKILL.md",
            "exists": exists,
            "content": content
        })

    result = {
        "success": True,
        "checkedAt": checked_at,
        "trigger": trigger,
        "mcpServers": mcp_servers,
        "mcpOpsScriptExists": (BASE_DIR / "mcp_newsweb_ops.py").exists(),
        "skills": skills_info,
    }

    # 3. 라이브 점검
    if target in ("all", "live"):
        api_key, model_name = get_gemini_config()
        smtp_cfg = get_smtp_config()
        subs_db = _load_mail_subscriptions()
        active_mail_subs = sum(
            1
            for u_subs in subs_db.values()
            if isinstance(u_subs, dict)
            for s in u_subs.values()
            if isinstance(s, dict) and s.get("active")
        )
        usage_db = _load_usage_data()
        today_str = today_kst_str()

        live_probe = {"url": "https://it-news-gemini.onrender.com", "ok": False, "status": 0}
        try:
            req = urllib.request.Request("https://it-news-gemini.onrender.com/health")
            with urllib.request.urlopen(req, timeout=5) as res:
                live_probe = {"url": "https://it-news-gemini.onrender.com", "ok": res.status == 200, "status": res.status}
        except Exception as e:
            live_probe["error"] = str(e)

        result["liveCheck"] = {
            "service": "it-news-gemini",
            "hasGeminiKey": bool(api_key),
            "geminiModel": model_name,
            "smtpConfigured": smtp_cfg.get("configured", False),
            "activeAutoMailCount": active_mail_subs,
            "totalUsers": len(usage_db),
            "todayQueries": sum(u.get("used", 0) for u in usage_db.values() if u.get("date") == today_str),
            "renderProbe": live_probe,
        }

    # 4. Supabase 운영 점검
    if target in ("all", "supabase"):
        sb_ok, sb_reason = check_supabase_available(force=True)
        sb_url, sb_anon, sb_service = get_supabase_config()
        storage_files = {}
        for fname in [
            "user_usage.json",
            "local_users.json",
            "user_scrapbook.json",
            "auto_mail_subscriptions.json",
            "activity_logs.json",
        ]:
            fpath = BASE_DIR / fname
            if not fpath.exists():
                storage_files[fname] = {"exists": False, "validJson": False, "count": 0}
            else:
                try:
                    parsed = json.loads(fpath.read_text(encoding="utf-8"))
                    storage_files[fname] = {
                        "exists": True,
                        "validJson": True,
                        "count": len(parsed) if isinstance(parsed, (dict, list)) else 0,
                    }
                except Exception as e:
                    storage_files[fname] = {"exists": True, "validJson": False, "error": str(e)}

        result["supabaseCheck"] = {
            "configured": bool(sb_url and sb_anon),
            "available": sb_ok,
            "authMode": "supabase" if sb_ok else "local_fallback",
            "reason": "" if sb_ok else sb_reason,
            "hasServiceRoleKey": bool(sb_service),
            "storageFiles": storage_files,
        }

    # 5. 자동/수동 점검 이력 갱신 및 스케줄 메타데이터 첨부
    with _ops_check_lock:
        history = _load_ops_check_history()
        if record_history:
            entry = _build_ops_history_entry(result, trigger=trigger)
            history.insert(0, entry)
            history = history[:48]
            _save_ops_check_history(history)

        if trigger == "auto_30m":
            _ops_scheduler_state["lastAutoCheckedAt"] = checked_at
        elif not _ops_scheduler_state["lastAutoCheckedAt"]:
            for item in history:
                if item.get("trigger") == "auto_30m" and item.get("checkedAt"):
                    _ops_scheduler_state["lastAutoCheckedAt"] = item["checkedAt"]
                    break

        if next_check_at:
            _ops_scheduler_state["nextAutoCheckedAt"] = next_check_at

        result["autoCheck"] = {
            "enabled": _ops_scheduler_state["enabled"],
            "intervalMinutes": _ops_scheduler_state["intervalMinutes"],
            "lastAutoCheckedAt": _ops_scheduler_state["lastAutoCheckedAt"],
            "nextAutoCheckedAt": _ops_scheduler_state["nextAutoCheckedAt"],
            "historyCount": len(history),
            "history": history[:12],
        }

    return result


def is_playwright_available():
    """서버 환경에 Python Playwright 패키지 및 test_news_page.py가 준비되어 있는지 확인."""
    test_script = BASE_DIR / "test_news_page.py"
    if not test_script.exists():
        return False
    return importlib.util.find_spec("playwright") is not None


def _load_playwright_history():
    if not PLAYWRIGHT_CHECK_HISTORY_PATH.exists():
        return []
    try:
        data = json.loads(PLAYWRIGHT_CHECK_HISTORY_PATH.read_text(encoding="utf-8"))
        return data if isinstance(data, list) else []
    except Exception:
        return []


def _save_playwright_history(history):
    try:
        PLAYWRIGHT_CHECK_HISTORY_PATH.write_text(
            json.dumps(history[:30], ensure_ascii=False, indent=2),
            encoding="utf-8",
        )
    except Exception as e:
        print(f"[경고] Playwright 점검 이력 저장 실패: {e}")


def _parse_playwright_output(output):
    """test_news_page.py 표준 출력에서 항목별 Pass/Fail 및 콘솔 에러 수를 파싱."""
    results = []
    for line in (output or "").splitlines():
        m = re.match(r"^\[(✅ PASS|❌ FAIL)\]\s+([^:]+):\s*(.*)$", line.strip())
        if m:
            results.append({
                "passed": m.group(1) == "✅ PASS",
                "name": m.group(2).strip(),
                "message": m.group(3).strip(),
            })
    err_match = re.search(r"발생한 브라우저 콘솔 에러 \((\d+)건\)", output or "")
    console_error_count = int(err_match.group(1)) if err_match else 0
    return results, console_error_count


def _record_playwright_entry(entry, log_user_id="system", log_email="admin@itnews.local", ip="-"):
    with _playwright_check_lock:
        history = _load_playwright_history()
        history.insert(0, entry)
        history = history[:30]
        _save_playwright_history(history)

    passed_cnt = entry.get("passedCount", 0)
    total_cnt = entry.get("totalCount", 0)
    mode_label = entry.get("modeLabel", entry.get("mode", "playwright"))
    add_activity_log(
        user_id=log_user_id,
        email=log_email,
        action="PLAYWRIGHT_CHECK",
        details=f"[Playwright 자동점검/{mode_label}] {entry.get('targetUrl', '')} -> {passed_cnt}/{total_cnt} 통과 ({entry.get('elapsedMs', 0)}ms)",
        category="admin",
        ip=ip,
    )
    return history


def run_playwright_e2e_check(target="local", trigger="manual", log_user_id="system", log_email="admin@itnews.local", ip="-"):
    """서버 측 Playwright(test_news_page.py) 실행. 미설치 환경이면 브라우저 내장 E2E 폴백 안내 반환."""
    target = (target or "local").strip().lower()
    target_url = (
        f"http://127.0.0.1:{_server_listen_port}"
        if target == "local"
        else "https://it-news-gemini.onrender.com"
    )
    pw_available = is_playwright_available()
    if not pw_available:
        with _playwright_check_lock:
            history = _load_playwright_history()
        return {
            "success": True,
            "playwrightAvailable": False,
            "fallbackRecommended": True,
            "target": target,
            "targetUrl": target_url,
            "reason": "서버 환경에 Playwright/Chromium이 설치되어 있지 않아 브라우저 내장 E2E 점검으로 자동 전환합니다.",
            "history": history[:10],
        }

    test_script = BASE_DIR / "test_news_page.py"
    start_ts = time.time()
    try:
        proc = subprocess.run(
            [sys.executable, str(test_script), "--url", target_url],
            cwd=str(BASE_DIR),
            capture_output=True,
            text=True,
            timeout=90,
        )
        elapsed_ms = round((time.time() - start_ts) * 1000)
        output = ((proc.stdout or "") + ("\n" + proc.stderr if proc.stderr else "")).strip()
        results, console_error_count = _parse_playwright_output(output)
        passed_count = sum(1 for r in results if r.get("passed"))
        total_count = len(results)
        overall_ok = (proc.returncode == 0) and (total_count > 0) and (passed_count == total_count)

        # 브라우저 바이너리 미설치 등 런타임 불가 오류 감지 시 브라우저 내장 E2E 폴백 허용
        if total_count == 0 and ("Executable doesn't exist" in output or "No module named" in output):
            with _playwright_check_lock:
                history = _load_playwright_history()
            return {
                "success": True,
                "playwrightAvailable": False,
                "fallbackRecommended": True,
                "target": target,
                "targetUrl": target_url,
                "reason": "서버에 Chromium 브라우저 바이너리가 없어 브라우저 내장 E2E 점검으로 자동 전환합니다.",
                "rawOutput": output[:1200],
                "history": history[:10],
            }

        entry = {
            "checkedAt": now_kst_str(),
            "trigger": trigger,
            "mode": "server_playwright",
            "modeLabel": "Playwright Chromium",
            "target": target,
            "targetUrl": target_url,
            "overallOk": overall_ok,
            "passedCount": passed_count,
            "totalCount": total_count,
            "consoleErrorCount": console_error_count,
            "elapsedMs": elapsed_ms,
            "results": results,
            "rawOutput": output[-3000:],
        }
        history = _record_playwright_entry(entry, log_user_id=log_user_id, log_email=log_email, ip=ip)
        return {
            "success": True,
            "playwrightAvailable": True,
            "fallbackRecommended": False,
            "entry": entry,
            "history": history[:10],
        }
    except Exception as e:
        elapsed_ms = round((time.time() - start_ts) * 1000)
        return {
            "success": False,
            "playwrightAvailable": pw_available,
            "error": str(e),
            "elapsedMs": elapsed_ms,
        }


def _load_auto_heal_history():
    if not AUTO_HEAL_HISTORY_PATH.exists():
        return []
    try:
        data = json.loads(AUTO_HEAL_HISTORY_PATH.read_text(encoding="utf-8"))
        return data if isinstance(data, list) else []
    except Exception:
        return []


def _save_auto_heal_history(history):
    try:
        AUTO_HEAL_HISTORY_PATH.write_text(
            json.dumps(history[:30], ensure_ascii=False, indent=2),
            encoding="utf-8",
        )
    except Exception as e:
        print(f"[경고] 자동 복구 이력 저장 실패: {e}")


def run_auto_heal(trigger="manual", issues=None, recheck_playwright=False, log_user_id="system", log_email="admin@itnews.local", ip="-"):
    """
    점검 오류 감지 시 자동 자가 복구(Self-Healing) 수행:
    1) 누락/손상된 운영 JSON 저장소 백업 및 정상 구조 복원
    2) index.html <-> news.html 동기화 및 reports 디렉토리 보장
    3) .env 재로드 및 Supabase 연결 상태 캐시 갱신
    4) Render 라이브 헬스 슬립/콜드 스타트 재시도 프로브
    5) SKILL.md 점검 및 선택적 Playwright 재검증 수행
    """
    issues_input = [str(i)[:200] for i in (issues or []) if str(i).strip()]
    fixed_actions = []
    manual_required = []
    changes = []

    # 1. 운영 JSON 저장소 무결성 복구
    # 1-1. 모바일 뷰포트 가로 스크롤(overflow-x) 자동 복구
    index_path = BASE_DIR / "index.html"
    if index_path.exists():
        try:
            idx_html = index_path.read_text(encoding="utf-8")
            if 'overflow-x-hidden' not in idx_html and '<body class="' in idx_html:
                patched_html = idx_html.replace('<body class="', '<body class="overflow-x-hidden ', 1)
                index_path.write_text(patched_html, encoding="utf-8")
                fixed_actions.append("index.html 모바일 뷰포트(375px) 가로 스크롤 방지(overflow-x-hidden) 자동 복구")
                changes.append({
                    "target": "index.html",
                    "before": "<body> overflow-x-hidden 미적용",
                    "after": "<body> overflow-x-hidden 적용 완료",
                    "summary": "모바일 가로 스크롤 이상 감지 자동 복구"
                })
        except Exception as e:
            manual_required.append(f"index.html 모바일 레이아웃 복구 실패: {e}")

    json_defaults = {
        "user_usage.json": {},
        "local_users.json": {},
        "user_scrapbook.json": {},
        "auto_mail_subscriptions.json": {},
        "activity_logs.json": [],
    }
    ts_tag = now_kst().strftime("%Y%m%d_%H%M%S")
    for fname, default_val in json_defaults.items():
        fpath = BASE_DIR / fname
        expected_type = type(default_val)
        if not fpath.exists():
            try:
                fpath.write_text(json.dumps(default_val, ensure_ascii=False, indent=2), encoding="utf-8")
                fixed_actions.append(f"누락된 운영 저장소 '{fname}' 자동 생성 및 초기화")
                changes.append({
                    "target": fname,
                    "before": "파일 없음",
                    "after": f"초기화됨 ({expected_type.__name__})",
                    "summary": f"누락된 '{fname}' 파일 생성"
                })
            except Exception as e:
                manual_required.append(f"'{fname}' 생성 실패: {e}")
            continue

        try:
            parsed = json.loads(fpath.read_text(encoding="utf-8"))
            if not isinstance(parsed, expected_type):
                raise ValueError(f"예상 타입({expected_type.__name__})과 다름")
        except Exception as e:
            bak_path = BASE_DIR / f"{fname}.corrupt.{ts_tag}.bak"
            try:
                raw_bytes = fpath.read_bytes()
                bak_path.write_bytes(raw_bytes)
                fpath.write_text(json.dumps(default_val, ensure_ascii=False, indent=2), encoding="utf-8")
                fixed_actions.append(f"손상된 '{fname}'을 '{bak_path.name}'으로 백업 후 정상 JSON으로 복구 ({e})")
                changes.append({
                    "target": fname,
                    "before": f"손상된 JSON ({len(raw_bytes)}B)",
                    "after": f"정상 {expected_type.__name__} 복구 (백업: {bak_path.name})",
                    "summary": f"손상된 '{fname}' 백업 및 복구"
                })
            except Exception as repair_err:
                manual_required.append(f"'{fname}' JSON 복구 실패: {repair_err}")

    # 2. reports 디렉토리 및 index.html <-> news.html 동기화
    try:
        REPORTS_DIR.mkdir(parents=True, exist_ok=True)
    except Exception as e:
        manual_required.append(f"reports 디렉토리 생성 실패: {e}")

    idx_path = BASE_DIR / "index.html"
    news_path = BASE_DIR / "news.html"
    try:
        if idx_path.exists():
            idx_bytes = idx_path.read_bytes()
            news_exists = news_path.exists()
            news_bytes = news_path.read_bytes() if news_exists else b""
            if (not news_exists) or (news_bytes != idx_bytes):
                news_path.write_bytes(idx_bytes)
                fixed_actions.append("index.html 기준으로 news.html 정적 페이지 자동 동기화")
                changes.append({
                    "target": "news.html",
                    "before": f"미동기화 ({len(news_bytes)}B)" if news_exists else "파일 없음",
                    "after": f"index.html과 동기화 완료 ({len(idx_bytes)}B)",
                    "summary": "index.html -> news.html 정적 페이지 동기화"
                })
        elif news_path.exists():
            news_bytes = news_path.read_bytes()
            idx_path.write_bytes(news_bytes)
            fixed_actions.append("news.html 기준으로 누락된 index.html 복구")
            changes.append({
                "target": "index.html",
                "before": "파일 없음",
                "after": f"news.html에서 복구 ({len(news_bytes)}B)",
                "summary": "news.html -> index.html 복구"
            })
        else:
            manual_required.append("index.html 및 news.html 파일이 모두 누락되어 수동 복구가 필요합니다.")
    except Exception as e:
        manual_required.append(f"HTML 페이지 동기화 오류: {e}")

    # 3. 환경변수 재로드 및 Supabase 캐시 갱신
    load_env_file()
    api_key, _ = get_gemini_config()
    if not api_key:
        manual_required.append("GEMINI_API_KEY가 설정되지 않았습니다 (.env 또는 Render 환경변수 확인 필요).")

    sb_ok, sb_reason = check_supabase_available(force=True)
    if not sb_ok:
        fixed_actions.append(f"Supabase 미응답 감지 -> 로컬 인증 폴백 모드 유지 확인 ({sb_reason})")
        changes.append({
            "target": "인증 저장소 모드",
            "before": "Supabase 연결 불안정/미응답",
            "after": "로컬 인증 폴백(local_users.json) 활성",
            "summary": "인증 폴백 모드 전환/유지"
        })

    # 4. Render 라이브 헬스 슬립/콜드 스타트 복구 재시도
    render_ok = False
    render_status = 0
    for attempt in range(2):
        try:
            req = urllib.request.Request("https://it-news-gemini.onrender.com/health")
            with urllib.request.urlopen(req, timeout=5) as res:
                render_status = res.status
                render_ok = (res.status == 200)
                if render_ok:
                    if attempt > 0:
                        fixed_actions.append("Render 라이브 서버 슬립 상태 웨이크업 재시도로 HTTP 200 복구 확인")
                        changes.append({
                            "target": "Render 라이브 서버",
                            "before": "슬립/콜드 스타트 무응답",
                            "after": "HTTP 200 정상 응답 복구",
                            "summary": "Render 라이브 서버 웨이크업"
                        })
                    break
        except Exception:
            if attempt == 0:
                time.sleep(3)
    if not render_ok:
        manual_required.append(f"Render 라이브 헬스 응답 이상(상태: {render_status or '연결 불가'}) - Render 대시보드/배포 로그 확인 필요")

    # 5. SKILL.md 파일 존재 확인
    for slug in ("newsweb-live-check", "supabase-newsweb-ops-check"):
        sp = BASE_DIR / ".agents" / "skills" / slug / "SKILL.md"
        if not sp.exists():
            manual_required.append(f".agents/skills/{slug}/SKILL.md 파일이 누락되었습니다.")

    # 6. 재검증 수행
    ops_result = run_ops_check_suite(target="all", trigger=f"heal_{trigger}", record_history=True)
    pw_result = None
    if recheck_playwright and is_playwright_available():
        pw_result = run_playwright_e2e_check(
            target="local",
            trigger=f"heal_{trigger}",
            log_user_id=log_user_id,
            log_email=log_email,
            ip=ip,
        )

    ops_history = (ops_result.get("autoCheck") or {}).get("history") or []
    ops_ok = bool(ops_history[0].get("overallOk")) if ops_history else True
    pw_ok = None
    if pw_result and pw_result.get("entry"):
        pw_ok = bool(pw_result["entry"].get("overallOk"))

    report = {
        "healedAt": now_kst_str(),
        "trigger": trigger,
        "issuesInput": issues_input,
        "fixedActions": fixed_actions,
        "manualRequired": manual_required,
        "changes": changes,
        "fixedCount": len(fixed_actions),
        "manualCount": len(manual_required),
        "opsOk": ops_ok,
        "playwrightOk": pw_ok,
        "recovered": (len(manual_required) == 0) and ops_ok and (pw_ok is not False),
    }

    with _auto_heal_lock:
        heal_history = _load_auto_heal_history()
        heal_history.insert(0, report)
        heal_history = heal_history[:30]
        _save_auto_heal_history(heal_history)

    add_activity_log(
        user_id=log_user_id,
        email=log_email,
        action="AUTO_HEAL",
        details=f"[자동 복구/{trigger}] 복구 {len(fixed_actions)}건 · 수동확인 {len(manual_required)}건",
        category="admin",
        ip=ip,
    )

    return {
        "success": True,
        "report": report,
        "opsResult": ops_result,
        "playwrightResult": pw_result,
        "history": heal_history[:10],
    }

def _start_ops_check_background_scheduler():
    """30분마다 SKILL.md 기반 뉴스웹 라이브 및 Supabase 운영 상태를 자동 점검하는 백그라운드 데몬"""
    def _ops_loop():
        time.sleep(3)
        while True:
            try:
                next_dt = now_kst() + timedelta(seconds=OPS_CHECK_INTERVAL_SECONDS)
                next_str = next_dt.strftime("%Y-%m-%d %H:%M:%S")
                res = run_ops_check_suite(
                    target="all",
                    trigger="auto_30m",
                    record_history=True,
                    next_check_at=next_str,
                )
                lc = res.get("liveCheck") or {}
                probe = lc.get("renderProbe") or {}
                sc = res.get("supabaseCheck") or {}
                live_txt = "정상(200)" if probe.get("ok") else f"경고({probe.get('status') or probe.get('error', '오류')})"
                auth_txt = "Supabase" if sc.get("available") else "로컬폴백"
                add_activity_log(
                    user_id="system",
                    email="scheduler@itnews.local",
                    action="OPS_AUTO_CHECK",
                    details=f"[30분 SKILL.md 자동점검] 라이브: {live_txt} · 인증모드: {auth_txt}",
                    category="admin",
                )
                pw_res = None
                if is_playwright_available():
                    pw_res = run_playwright_e2e_check(
                        target="local",
                        trigger="auto_30m",
                        log_user_id="system",
                        log_email="scheduler@itnews.local",
                    )

                # 실제 장애(JSON 손상/누락, Render 미응답, Gemini 키 누락, Playwright 실패) 감지 시 자동 복구 실행
                detected_issues = []
                storage_files = sc.get("storageFiles") or {}
                for fn, info in storage_files.items():
                    if (not info.get("exists")) or (not info.get("validJson")):
                        detected_issues.append(f"저장소 오류: {fn}")
                if lc and not lc.get("hasGeminiKey"):
                    detected_issues.append("GEMINI_API_KEY 미설정")
                if probe and not probe.get("ok"):
                    detected_issues.append(f"Render 헬스 오류({probe.get('status') or probe.get('error', '연결실패')})")
                if pw_res and pw_res.get("entry") and not pw_res["entry"].get("overallOk"):
                    detected_issues.append("Playwright E2E 점검 실패")

                if detected_issues:
                    run_auto_heal(
                        trigger="auto_30m",
                        issues=detected_issues,
                        recheck_playwright=bool(pw_res),
                        log_user_id="system",
                        log_email="scheduler@itnews.local",
                    )
            except Exception as e:
                print(f"[SKILL.md 30분 자동 점검 오류] {e}")
            time.sleep(OPS_CHECK_INTERVAL_SECONDS)

    t = threading.Thread(target=_ops_loop, daemon=True)
    t.start()

def _start_daily_report_background_scheduler():
    """자정마다 전일 및 당일 보고서를 자동 집계/갱신하는 백그라운드 데몬 스레드"""
    def _scheduler_loop():
        while True:
            try:
                # 1시간마다 주기적으로 당일 및 전일 보고서 자동 갱신 (KST 기준)
                today_str = today_kst_str()
                yesterday_str = (now_kst().date() - timedelta(days=1)).isoformat()
                generate_daily_report_data(today_str)
                generate_daily_report_data(yesterday_str)
            except Exception as e:
                print(f"[보고서 스케줄러 오류] {e}")
            time.sleep(3600)

    t = threading.Thread(target=_scheduler_loop, daemon=True)
    t.start()

def get_user_usage(user_id, email=None):
    """오늘 날짜 기준(KST) 사용자의 사용 횟수, 잔여 한도 및 권한 조회"""
    today_str = today_kst_str()
    data = _load_usage_data()
    user_info = data.get(user_id, {})
    
    # 역할 판별 (기본값 'user', 이메일이 관리자면 'admin')
    role = user_info.get("role")
    if not role:
        role = "admin" if is_admin_email(email or user_info.get("email")) else "user"

    is_blocked = (role == "blocked") or user_info.get("is_blocked", False)
    default_limit = ROLE_DEFAULTS.get(role, DEFAULT_DAILY_LIMIT)
    limit = user_info.get("custom_limit", default_limit)

    if user_info.get("date") != today_str:
        return {
            "used": 0,
            "limit": limit,
            "remaining": 0 if is_blocked else limit,
            "role": role,
            "is_blocked": is_blocked,
            "date": today_str
        }

    used = user_info.get("used", 0)
    remaining = 0 if is_blocked else max(0, limit - used)
    return {
        "used": used,
        "limit": limit,
        "remaining": remaining,
        "role": role,
        "is_blocked": is_blocked,
        "date": today_str
    }

def record_user_request(user_id, email, query, client_ip="-"):
    """사용자 사용 횟수 1 증가 및 정보와 활동 로그 기록 (KST 기준)"""
    today_str = today_kst_str()
    now_str = now_kst_str()
    data = _load_usage_data()
    user_info = data.get(user_id, {})

    role = user_info.get("role") or ("admin" if is_admin_email(email) else "user")
    limit = user_info.get("custom_limit", ROLE_DEFAULTS.get(role, DEFAULT_DAILY_LIMIT))
    is_blocked = (role == "blocked") or user_info.get("is_blocked", False)

    if user_info.get("date") != today_str:
        used = 1
    else:
        used = user_info.get("used", 0) + 1

    user_info.update({
        "id": user_id,
        "email": email or user_info.get("email", ""),
        "role": role,
        "date": today_str,
        "used": used,
        "custom_limit": limit,
        "is_blocked": is_blocked,
        "last_seen": now_str,
        "total_requests": user_info.get("total_requests", 0) + 1
    })
    data[user_id] = user_info
    _save_usage_data(data)

    # 활동 로그에 검색 질문 기록
    add_activity_log(
        user_id=user_id,
        email=email,
        action="CHAT_QUERY",
        details=f"AI 요약 및 뉴스 검색: '{query}'",
        category="ai",
        ip=client_ip
    )

    return max(0, limit - used)

# ----------------- Supabase 토큰 인증 검증 및 로컬 인증 -----------------
_supabase_health_lock = threading.Lock()
_supabase_health_cache = {
    "key": None,
    "checked_at": 0.0,
    "available": False,
    "reason": ""
}
_local_users_lock = threading.Lock()
_admin_credentials_lock = threading.Lock()


def _load_admin_credentials():
    """저장된 관리자 비밀번호 재정의 정보 로드."""
    if not ADMIN_CREDENTIALS_PATH.exists():
        return {}
    try:
        data = json.loads(ADMIN_CREDENTIALS_PATH.read_text(encoding="utf-8"))
        return data if isinstance(data, dict) else {}
    except Exception:
        return {}


def _save_admin_credentials(data):
    """관리자 비밀번호 재정의 정보 저장."""
    ADMIN_CREDENTIALS_PATH.write_text(json.dumps(data, ensure_ascii=False, indent=2), encoding="utf-8")


def _verify_admin_password(password):
    """저장된 관리자 해시 또는 환경변수 ADMIN_PASSWORD 검증."""
    if not password:
        return False
    with _admin_credentials_lock:
        creds = _load_admin_credentials()
    if creds.get("password_hash"):
        return _verify_password(password, creds["password_hash"])
    _, admin_pw, _ = get_admin_config()
    return hmac.compare_digest(password, admin_pw)


def _issue_admin_session_token(admin_username, epoch=None):
    """관리자 세션용 HMAC 서명 토큰 발급."""
    if epoch is None:
        with _admin_credentials_lock:
            epoch = int(_load_admin_credentials().get("token_epoch", 0))
    payload = f"{admin_username}:{epoch}"
    sig = hmac.new(_get_local_auth_secret(), payload.encode("utf-8"), hashlib.sha256).hexdigest()[:32]
    return f"admin-session-{admin_username}.{epoch}.{sig}"


def _verify_admin_session_token(auth_token):
    """관리자 세션 토큰 검증 (HMAC 세션 토큰 및 기존 env 토큰 호환)."""
    admin_user, admin_pw, _ = get_admin_config()
    with _admin_credentials_lock:
        creds = _load_admin_credentials()
    has_override = bool(creds.get("password_hash"))
    current_epoch = int(creds.get("token_epoch", 0))

    if auth_token.startswith("admin-session-"):
        body = auth_token[len("admin-session-"):]
        parts = body.rsplit(".", 2)
        if len(parts) != 3:
            return False
        uname, epoch_str, sig = parts
        try:
            token_epoch = int(epoch_str)
        except ValueError:
            return False
        if uname.lower() != admin_user.lower() or token_epoch != current_epoch:
            return False
        expected_sig = hmac.new(
            _get_local_auth_secret(),
            f"{uname}:{token_epoch}".encode("utf-8"),
            hashlib.sha256
        ).hexdigest()[:32]
        return hmac.compare_digest(sig, expected_sig)

    # 비밀번호 변경 이력이 없는 초기 상태에서는 기존 토큰 포맷도 호환 허용
    if not has_override and auth_token == f"admin-token-{admin_user}-{admin_pw}":
        return True
    return False


def _get_local_auth_secret():
    """로컬 인증 토큰 서명을 위한 시크릿 키 반환 (재시작 후에도 유지)."""
    env_secret = os.environ.get("AUTH_SECRET", "").strip()
    if env_secret:
        return env_secret.encode("utf-8")
    if LOCAL_AUTH_SECRET_PATH.exists():
        try:
            saved = LOCAL_AUTH_SECRET_PATH.read_text(encoding="utf-8").strip()
            if saved:
                return saved.encode("utf-8")
        except Exception:
            pass
    generated = secrets.token_hex(32)
    try:
        LOCAL_AUTH_SECRET_PATH.write_text(generated, encoding="utf-8")
    except Exception:
        pass
    return generated.encode("utf-8")


def _hash_password(password, salt_hex=None):
    """PBKDF2-HMAC-SHA256으로 솔트 포함 비밀번호 해시 생성."""
    iterations = 120000
    if not salt_hex:
        salt_hex = secrets.token_hex(16)
    dk = hashlib.pbkdf2_hmac(
        "sha256",
        password.encode("utf-8"),
        bytes.fromhex(salt_hex),
        iterations
    )
    return f"pbkdf2_sha256${iterations}${salt_hex}${dk.hex()}"


def _verify_password(password, stored_hash):
    """저장된 PBKDF2 해시와 입력 비밀번호를 상수 시간 비교."""
    if not stored_hash or "$" not in stored_hash:
        return False
    try:
        algo, iter_str, salt_hex, hash_hex = stored_hash.split("$", 3)
        if algo != "pbkdf2_sha256":
            return False
        dk = hashlib.pbkdf2_hmac(
            "sha256",
            password.encode("utf-8"),
            bytes.fromhex(salt_hex),
            int(iter_str)
        )
        return hmac.compare_digest(dk.hex(), hash_hex)
    except Exception:
        return False


def _issue_local_token(user_id):
    """사용자 ID에 대한 HMAC 서명 로컬 인증 토큰 발급."""
    secret = _get_local_auth_secret()
    sig = hmac.new(secret, user_id.encode("utf-8"), hashlib.sha256).hexdigest()[:32]
    return f"local-token-{user_id}.{sig}"


def _verify_local_token(auth_token):
    """HMAC 서명 로컬 인증 토큰 검증 후 사용자 ID 반환."""
    if not auth_token.startswith("local-token-"):
        return None
    payload = auth_token[len("local-token-"):]
    if "." not in payload:
        return None
    uid, sig = payload.rsplit(".", 1)
    if not uid or not sig:
        return None
    expected_sig = hmac.new(_get_local_auth_secret(), uid.encode("utf-8"), hashlib.sha256).hexdigest()[:32]
    if not hmac.compare_digest(sig, expected_sig):
        return None
    return uid


def _load_local_users():
    if not LOCAL_USERS_DB_PATH.exists():
        return {}
    try:
        with open(LOCAL_USERS_DB_PATH, "r", encoding="utf-8") as f:
            return json.load(f)
    except Exception:
        return {}


def _save_local_users(users_db):
    try:
        with open(LOCAL_USERS_DB_PATH, "w", encoding="utf-8") as f:
            json.dump(users_db, f, ensure_ascii=False, indent=2)
    except Exception as e:
        print(f"[경고] 로컬 사용자 DB 저장 실패: {e}")


def _find_local_user_by_id(uid):
    users_db = _load_local_users()
    for email, info in users_db.items():
        if info.get("id") == uid:
            return email, info
    return None, None


def _is_withdrawn_record(user_info):
    if not user_info:
        return False
    return bool(user_info.get("is_withdrawn") or user_info.get("role") == "withdrawn")


def _find_registered_admin_user(usage_db, user_id=None, email=None):
    """관리자 페이지(user_usage.json)에 등록된 계정 조회 (ID 우선, 이후 이메일 매칭)."""
    if not isinstance(usage_db, dict):
        return None, None
    if user_id and user_id in usage_db:
        return user_id, usage_db[user_id]
    clean_email = (email or "").strip().lower()
    if clean_email:
        for uid_key, u_val in usage_db.items():
            if str(u_val.get("email", "")).strip().lower() == clean_email:
                return uid_key, u_val
    return None, None


def check_supabase_available(force=False):
    """설정된 Supabase Auth 엔드포인트가 실제 접속 가능한지 확인 (캐시 적용)."""
    load_env_file()
    sb_url, anon_key, _ = get_supabase_config()
    if not sb_url or not anon_key:
        return False, "Supabase URL 또는 ANON KEY가 설정되지 않았습니다."

    cache_key = (sb_url, anon_key)
    now_ts = time.time()
    with _supabase_health_lock:
        ttl = 60.0 if _supabase_health_cache["available"] else 30.0
        if not force and _supabase_health_cache["key"] == cache_key and (now_ts - _supabase_health_cache["checked_at"]) < ttl:
            return _supabase_health_cache["available"], _supabase_health_cache["reason"]

    available = False
    reason = ""
    endpoint = f"{sb_url}/auth/v1/settings"
    req = urllib.request.Request(endpoint, headers={
        "apikey": anon_key,
        "Content-Type": "application/json"
    })
    try:
        with urllib.request.urlopen(req, timeout=3) as res:
            if res.status == 200:
                available = True
            else:
                reason = f"Supabase 응답 상태 비정상 (HTTP {res.status})"
    except urllib.error.HTTPError as e:
        reason = f"Supabase 인증 설정 조회 실패 (HTTP {e.code})"
    except Exception as e:
        reason = f"Supabase 서버에 연결할 수 없습니다 ({str(e)})"

    with _supabase_health_lock:
        _supabase_health_cache.update({
            "key": cache_key,
            "checked_at": now_ts,
            "available": available,
            "reason": reason
        })
    return available, reason


def verify_supabase_user(auth_token):
    """
    Supabase의 /auth/v1/user 엔드포인트 또는 로컬 인증 토큰으로 사용자 검증
    """
    if not auth_token:
        return None, "인증 토큰이 제공되지 않았습니다."

    # 관리자 세션 토큰 확인
    admin_user, _, _ = get_admin_config()
    if _verify_admin_session_token(auth_token):
        return {
            "id": f"admin_{admin_user}",
            "email": f"{admin_user}@itnews.internal",
            "is_admin": True,
            "role": "admin"
        }, None

    # 서명된 서버 로컬 인증 토큰 확인
    if auth_token.startswith("local-token-"):
        uid = _verify_local_token(auth_token)
        if not uid:
            return None, "유효하지 않은 로컬 인증 토큰입니다."
        usage_db = _load_usage_data()
        if _is_withdrawn_record(usage_db.get(uid)):
            return None, "탈퇴 처리된 계정입니다."
        email_key, local_user = _find_local_user_by_id(uid)
        if not local_user:
            return None, "존재하지 않거나 삭제된 계정입니다."
        user_email = local_user.get("email") or email_key or usage_db.get(uid, {}).get("email", "")
        return {
            "id": uid,
            "name": local_user.get("name", ""),
            "email": user_email,
            "is_admin": is_admin_email(user_email),
            "role": "authenticated"
        }, None

    # 로컬 개발/임시 사용자 토큰 지원
    if auth_token.startswith("local-user-"):
        uid = auth_token.replace("local-user-", "")
        usage_db = _load_usage_data()
        if _is_withdrawn_record(usage_db.get(uid)):
            return None, "탈퇴 처리된 계정입니다."
        _, local_user = _find_local_user_by_id(uid)
        stored_email = (
            (local_user or {}).get("email")
            or usage_db.get(uid, {}).get("email")
            or f"{uid}@local.test"
        )
        return {
            "id": uid,
            "email": stored_email,
            "is_admin": is_admin_email(stored_email),
            "role": "authenticated"
        }, None

    sb_url, anon_key, _ = get_supabase_config()
    if not sb_url or not anon_key:
        return None, "서버에 Supabase URL 및 ANON KEY가 설정되지 않았습니다."

    endpoint = f"{sb_url}/auth/v1/user"
    req = urllib.request.Request(endpoint, headers={
        "Authorization": f"Bearer {auth_token}",
        "apikey": anon_key,
        "Content-Type": "application/json"
    })

    try:
        with urllib.request.urlopen(req, timeout=5) as res:
            if res.status == 200:
                user_data = json.loads(res.read().decode("utf-8"))
                user_email = user_data.get("email", "")
                user_data["is_admin"] = is_admin_email(user_email)
                return user_data, None
            return None, "유효하지 않은 인증 세션입니다."
    except urllib.error.HTTPError as e:
        try:
            err_json = json.loads(e.read().decode("utf-8"))
            msg = err_json.get("msg") or err_json.get("message") or str(e)
            return None, f"인증 오류: {msg}"
        except Exception:
            return None, f"인증 실패 (HTTP {e.code})"
    except Exception as e:
        return None, f"인증 서버 연결 실패: {str(e)}"

def delete_supabase_user(user_id):
    """
    Supabase Admin API를 통해 사용자 계정 및 비밀번호/인증 정보 영구 삭제
    """
    sb_url, anon_key, service_role_key = get_supabase_config()
    if not sb_url:
        return True, "로컬 계정 삭제 완료"

    # 서비스 롤 키가 있으면 Admin API로 Supabase auth.users에서 영구 삭제
    admin_key = service_role_key or anon_key
    endpoint = f"{sb_url}/auth/v1/admin/users/{user_id}"
    req = urllib.request.Request(endpoint, method="DELETE", headers={
        "Authorization": f"Bearer {admin_key}",
        "apikey": admin_key,
        "Content-Type": "application/json"
    })

    try:
        with urllib.request.urlopen(req, timeout=5) as res:
            if res.status in [200, 204]:
                return True, "Supabase 영구 삭제 완료"
            return True, "삭제 완료"
    except Exception as e:
        # 서비스 롤 키가 없거나 권한 부족 시에도 로컬 데이터는 영구 삭제되므로 경고만 기록
        return False, f"Supabase Auth 삭제 경고: {str(e)}"


def admin_update_user_password(target_user_id, target_email, new_password):
    """관리자가 사용자 비밀번호를 변경 (로컬 인증 DB 및/또는 Supabase Admin API 반영)."""
    clean_email = (target_email or "").strip().lower()
    updated_local = False
    updated_supabase = False
    notes = []

    sb_ok, _ = check_supabase_available()
    sb_url, _, service_role_key = get_supabase_config()

    # 1. 로컬 인증 DB(local_users.json) 비밀번호 갱신 (또는 로컬 폴백 모드 시 레코드 생성)
    with _local_users_lock:
        users_db = _load_local_users()
        matched_key = None
        for key, rec in users_db.items():
            if rec.get("id") == target_user_id or (clean_email and key.lower() == clean_email):
                matched_key = key
                break

        if matched_key:
            users_db[matched_key]["password_hash"] = _hash_password(new_password)
            users_db[matched_key]["updated_at"] = now_kst_str()
            _save_local_users(users_db)
            updated_local = True
            notes.append("로컬 인증 DB 갱신")
        elif (not sb_ok) and clean_email and "@" in clean_email:
            users_db[clean_email] = {
                "id": target_user_id,
                "name": clean_email.split("@", 1)[0],
                "email": clean_email,
                "password_hash": _hash_password(new_password),
                "created_at": now_kst_str(),
                "updated_at": now_kst_str(),
            }
            _save_local_users(users_db)
            updated_local = True
            notes.append("로컬 인증 계정 등록 및 비밀번호 설정")

    # 2. Supabase Auth 연결 시 Admin API로 비밀번호 변경 시도
    is_local_only_id = target_user_id.startswith("usr_") or target_user_id.startswith("local-")
    if sb_ok and sb_url and not is_local_only_id:
        if service_role_key:
            endpoint = f"{sb_url}/auth/v1/admin/users/{target_user_id}"
            req = urllib.request.Request(
                endpoint,
                data=json.dumps({"password": new_password}).encode("utf-8"),
                method="PUT",
                headers={
                    "Authorization": f"Bearer {service_role_key}",
                    "apikey": service_role_key,
                    "Content-Type": "application/json",
                },
            )
            try:
                with urllib.request.urlopen(req, timeout=5) as res:
                    if 200 <= res.status < 300:
                        updated_supabase = True
                        notes.append("Supabase Auth 비밀번호 변경")
            except urllib.error.HTTPError as e:
                err_body = e.read().decode("utf-8", errors="replace")[:200]
                if not updated_local:
                    return False, f"Supabase 비밀번호 변경 실패 (HTTP {e.code}): {err_body}"
                notes.append(f"Supabase 반영 실패(HTTP {e.code})")
            except Exception as e:
                if not updated_local:
                    return False, f"Supabase 연결 오류: {str(e)}"
        elif not updated_local:
            return False, "Supabase Auth 계정의 비밀번호를 변경하려면 서버에 SUPABASE_SERVICE_ROLE_KEY 설정이 필요합니다."

    if not updated_local and not updated_supabase:
        return False, "비밀번호를 변경할 수 있는 인증 계정을 찾을 수 없습니다."

    return True, ", ".join(notes)



def fetch_news_articles(query, limit=8):
    """Google News RSS에서 검색된 실제 뉴스 기사 목록을 가져옵니다."""
    articles = []
    try:
        encoded_query = quote_plus(f"{query} when:7d")
        rss_url = f"https://news.google.com/rss/search?q={encoded_query}&hl=ko&gl=KR&ceid=KR:ko"
        req = urllib.request.Request(
            rss_url,
            headers={"User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/120.0.0.0 Safari/537.36"}
        )
        with urllib.request.urlopen(req, timeout=3) as response:
            xml_data = response.read()
            root = ET.fromstring(xml_data)
            items = root.findall(".//item")
            parsed_items = []
            from email.utils import parsedate_to_datetime
            for item in items[:40]:
                title = item.findtext("title", "").strip()
                link = item.findtext("link", "").strip()
                pub_date = item.findtext("pubDate", "").strip()
                description = item.findtext("description", "").strip()
                # 간단한 언론사 및 제목 분리
                source = ""
                clean_title = title
                if " - " in title:
                    parts = title.rsplit(" - ", 1)
                    clean_title = parts[0].strip()
                    source = parts[1].strip()

                # description 안의 HTML 태그 제거
                clean_desc = description
                if "<" in clean_desc and ">" in clean_desc:
                    import re
                    clean_desc = re.sub(r"<[^>]+>", "", clean_desc).strip()

                pub_ts = 0.0
                if pub_date:
                    try:
                        pub_ts = parsedate_to_datetime(pub_date).timestamp()
                    except Exception:
                        pub_ts = 0.0

                parsed_items.append((pub_ts, {
                    "title": clean_title,
                    "source": source or "IT News",
                    "link": link,
                    "pubDate": pub_date,
                    "description": clean_desc
                }))

            parsed_items.sort(key=lambda x: x[0], reverse=True)
            articles = [entry for _, entry in parsed_items[:limit]]
    except Exception as e:
        print(f"[알림] Google News RSS 검색 실패/타임아웃 ({e}) - 대체 큐레이션 제공")

    # 기사가 없거나 수집되지 않은 경우 사용자에게 빈 화면 대신 관련 테크 브리핑 링크 제공
    if not articles:
        articles = [
            {
                "title": f"'{query}' 관련 최신 IT 동향 및 주요 기술 발표",
                "source": "Tech IT News",
                "link": f"https://www.google.com/search?q={quote_plus(query + ' 최신 동향 기술 발표')}",
                "pubDate": "실시간 큐레이션",
                "description": f"최근 IT 및 소프트웨어 엔지니어링 업계에서 '{query}'와 관련된 아키텍처 및 연구 동향이 주목받고 있습니다."
            },
            {
                "title": f"글로벌 기업들의 '{query}' 기술 도입 사례 및 전망",
                "source": "글로벌 테크 브리핑",
                "link": f"https://www.google.com/search?q={quote_plus(query + ' 글로벌 기업 도입 사례 전망')}",
                "pubDate": "실시간 큐레이션",
                "description": f"기업 현장에서 업무 생산성 향상과 효율화를 위해 '{query}' 관련 솔루션 도입을 적극 검토하고 있습니다."
            },
            {
                "title": f"개발자를 위한 '{query}' 핵심 실무 체크포인트",
                "source": "IT 개발자 저널",
                "link": f"https://www.google.com/search?q={quote_plus(query + ' 개발자 실무 체크포인트')}",
                "pubDate": "실시간 큐레이션",
                "description": f"엔지니어링 팀이 '{query}' 환경을 구축하거나 시스템을 연동할 때 고려해야 할 핵심 가이드라인입니다."
            },
            {
                "title": f"'{query}' 보안 취약점 분석 및 컴플라이언스 대응 가이드",
                "source": "보안 테크 리포트",
                "link": f"https://www.google.com/search?q={quote_plus(query + ' 보안 취약점 분석 컴플라이언스')}",
                "pubDate": "실시간 큐레이션",
                "description": f"안전한 '{query}' 운영 환경을 위한 보안 모범 사례와 설정 점검 리스트입니다."
            },
            {
                "title": f"클라우드 인프라 기반 '{query}' 스케일아웃 및 성능 최적화",
                "source": "클라우드 아키텍처",
                "link": f"https://www.google.com/search?q={quote_plus(query + ' 클라우드 인프라 성능 최적화')}",
                "pubDate": "실시간 큐레이션",
                "description": f"대규모 트래픽 처리를 위해 '{query}' 환경의 병목 지점을 진단하고 리소스를 최적화하는 방안입니다."
            },
            {
                "title": f"오픈소스 생태계에서의 '{query}' 최신 릴리즈와 커뮤니티 동향",
                "source": "OpenSource Hub",
                "link": f"https://www.google.com/search?q={quote_plus(query + ' 오픈소스 커뮤니티 릴리즈 동향')}",
                "pubDate": "실시간 큐레이션",
                "description": f"글로벌 오픈소스 커뮤니티를 중심으로 한 '{query}' 관련 도구 생태계의 빠른 진화 소식입니다."
            },
            {
                "title": f"데이터 엔지니어링 파이프라인과 '{query}' 통합 실습 사례",
                "source": "Data Engineering",
                "link": f"https://www.google.com/search?q={quote_plus(query + ' 데이터 엔지니어링 파이프라인')}",
                "pubDate": "실시간 큐레이션",
                "description": f"현업 데이터 파이프라인에 '{query}'를 연계하여 실시간 데이터 처리 품질을 높인 사례입니다."
            },
            {
                "title": f"2026 차세대 엔터프라이즈 로드맵과 '{query}'의 핵심 역할",
                "source": "엔터프라이즈 인사이트",
                "link": f"https://www.google.com/search?q={quote_plus(query + ' 2026 엔터프라이즈 로드맵')}",
                "pubDate": "실시간 큐레이션",
                "description": f"향후 기술 로드맵 수립 시 IT 리더들이 고려해야 할 '{query}'의 전략적 가치입니다."
            }
        ]
    return articles

def generate_gemini_summary(query, articles=None):
    api_key, model_name = get_gemini_config()
    
    # Gemini 라이브러리가 있을 경우 genai 클라이언트 사용 시도
    use_sdk = False
    try:
        from google import genai
        if api_key:
            client = genai.Client(api_key=api_key)
            use_sdk = True
    except Exception:
        use_sdk = False

    articles_context = ""
    if articles:
        articles_context = "\n\n[관련 뉴스 원문 목록]:\n" + "\n".join(
            [f"- 제목: {a['title']} (언론사: {a.get('source', 'IT News')})\n  내용: {a.get('description', '')[:120]}" for a in articles[:5]]
        )

    prompt = (
        "당신은 친절하고 전문적인 IT 기술 뉴스 및 테크 큐레이터 AI 어시스턴트입니다.\n"
        "사용자가 입력한 IT 주제와 관련 기사 원문을 바탕으로 다음 3가지 항목을 각각 3~4문장으로 알차고 상세하게 한국어로 답변해 주세요:\n\n"
        "1. **핵심 요약 (개념 및 중요도)**: 핵심 정의와 산업 내 중요도\n"
        "2. **최신 기술 동향 및 주요 이슈**: 수집된 기사 기반의 주요 쟁점과 기업 움직임\n"
        "3. **실무 또는 개발자 관점의 시사점**: 현업 적용 포인트와 향후 전망\n\n"
        f"사용자 검색어/질문: {query}"
        f"{articles_context}"
    )

    # REST API 직접 호출 우선 (SDK 초기화 오버헤드 없이 가장 빠르게 응답)
    if api_key:
        try:
            rest_url = f"https://generativelanguage.googleapis.com/v1beta/models/{model_name}:generateContent?key={api_key}"
            payload = {
                "contents": [{"parts": [{"text": prompt}]}]
            }
            req = urllib.request.Request(
                rest_url,
                data=json.dumps(payload).encode("utf-8"),
                headers={"Content-Type": "application/json"}
            )
            with urllib.request.urlopen(req, timeout=10) as resp:
                result = json.loads(resp.read().decode("utf-8"))
                candidates = result.get("candidates", [])
                if candidates:
                    parts = candidates[0].get("content", {}).get("parts", [])
                    if parts:
                        text = parts[0].get("text", "").strip()
                        if text:
                            return text
        except Exception as e:
            print(f"[알림] Gemini API 응답 지연/오류 ({e}) - 지능형 분석 브리핑 엔진으로 즉시 전환")

    # API 지연/할당량 초과 시 빠른 큐레이션 브리핑 생성
    top_article_titles = [f"• {a['title']}" for a in (articles or [])[:3]]
    articles_summary_text = "\n".join(top_article_titles) if top_article_titles else f"• '{query}' 관련 최신 인프라 및 신기술 동향 분석 보고서"

    return (
        f"### 💡 [{query}] IT 기술 분석 & 실시간 브리핑\n\n"
        f"1. **핵심 요약 (개념 및 중요도)**\n"
        f"'{query}'는 현재 디지털 트랜스포메이션과 엔터프라이즈 아키텍처 혁신의 핵심 키워드입니다. "
        f"기존 워크플로우를 자동화하고 서비스 처리 속도를 개선하여 개발 및 운영 생산성을 극대화합니다.\n\n"
        f"2. **최신 기술 동향 및 주요 기사**\n"
        f"{articles_summary_text}\n"
        f"- 주요 클라우드 및 테크 기업들의 관련 프레임워크 도입 가속화\n"
        f"- 보안성 강화와 성능 최적화 중심의 생태계 확장\n\n"
        f"3. **실무 및 개발자 관점의 시사점**\n"
        f"- 기존 인프라 및 레거시 코드와의 유연한 연동 및 점진적 도입 전략 권장\n"
        f"- 장애 격리와 실시간 모니터링 체계를 확보하여 운영 안정성 유지 필요"
    )

def generate_scrapbook_summary(items):
    """사용자가 스크랩한 기사 목록들을 종합하여 Gemini AI로 브리핑/요약 보고서를 생성합니다."""
    if not items:
        return "스크랩된 기사가 없습니다. 관심 있는 기사를 먼저 스크랩북에 추가해 주세요."

    api_key, model_name = get_gemini_config()
    articles_text = ""
    for idx, it in enumerate(items, 1):
        articles_text += f"{idx}. [{it.get('source', 'IT News')}] {it.get('title', '무제')}\n   내용: {it.get('description', '')}\n   링크: {it.get('link', '')}\n\n"

    prompt = (
        "당신은 IT 전문 큐레이터이자 기술 분석가입니다.\n"
        "사용자가 직접 선별하여 보관한 '나만의 IT 뉴스 스크랩북' 기사 목록을 바탕으로 종합 브리핑 리포트를 작성해 주세요.\n\n"
        "다음 형식으로 가독성 높게 한국어로 작성해 주세요:\n"
        "### 📑 나만의 스크랩북 종합 브리핑 & 핵심 인사이트\n\n"
        "1. **선별 기사 핵심 요약 (주요 관통 주제)**\n"
        "2. **기술 트렌드 및 산업 변화 동향**\n"
        "3. **개발자 & 실무자를 위한 종합 시사점 및 추천 액션 플랜**\n\n"
        f"[스크랩된 기사 총 {len(items)}건]:\n"
        f"{articles_text}"
    )

    if api_key:
        try:
            rest_url = f"https://generativelanguage.googleapis.com/v1beta/models/{model_name}:generateContent?key={api_key}"
            payload = {
                "contents": [{"parts": [{"text": prompt}]}]
            }
            req = urllib.request.Request(
                rest_url,
                data=json.dumps(payload).encode("utf-8"),
                headers={"Content-Type": "application/json"}
            )
            with urllib.request.urlopen(req, timeout=10) as resp:
                result = json.loads(resp.read().decode("utf-8"))
                candidates = result.get("candidates", [])
                if candidates:
                    parts = candidates[0].get("content", {}).get("parts", [])
                    if parts:
                        text = parts[0].get("text", "").strip()
                        if text:
                            return text
        except Exception as e:
            print(f"[알림] 스크랩북 Gemini 요약 생성 예외 ({e}) - 기본 큐레이션 요약 제공")

    # Fallback 기본 요약
    titles = [f"• [{it.get('source', 'IT')}] {it.get('title', '')}" for it in items[:5]]
    return (
        f"### 📑 나만의 스크랩북 종합 브리핑 & 핵심 인사이트\n\n"
        f"1. **선별 기사 핵심 요약 (총 {len(items)}건 보관)**\n"
        f"회원님이 스크랩하신 기사들은 현재 IT 업계에서 가장 활발히 논의되는 차세대 기술과 시스템 아키텍처에 집중되어 있습니다.\n"
        + "\n".join(titles) + "\n\n"
        f"2. **기술 트렌드 및 산업 변화 동향**\n"
        f"- 생성형 AI 및 클라우드 네이티브 환경을 통한 비즈니스 자동화 가속화\n"
        f"- 신뢰성 높은 인프라 구축과 보안 컴플라이언스 준수 강화 추세\n\n"
        f"3. **개발자 & 실무자를 위한 종합 시사점**\n"
        f"- 보관하신 기술 스택을 프로젝트에 점진적으로 검증하고 프로토타이핑을 적용해 볼 것을 권장합니다."
    )

class NewsChatHandler(SimpleHTTPRequestHandler):
    def __init__(self, *args, **kwargs):
        super().__init__(*args, directory=str(BASE_DIR), **kwargs)

    def _extract_token(self, post_data=None):
        auth_header = self.headers.get("Authorization", "")
        if auth_header.startswith("Bearer "):
            return auth_header[7:].strip()
        if post_data and isinstance(post_data, dict):
            return post_data.get("authToken", "").strip()
        return ""

    def _require_admin(self, token):
        user, err = verify_supabase_user(token)
        if err or not user:
            return None, err or "인증 실패"
        if not user.get("is_admin", False):
            return None, "관리자 권한이 필요합니다."
        return user, None

    def do_HEAD(self):
        url = urlparse(self.path)
        if url.path in ["/favicon.ico", "/favicon.svg"]:
            self.send_response(HTTPStatus.OK)
            self.send_header("Content-Type", "image/svg+xml")
            self.end_headers()
            return
        if url.path in ["/presentation", "/presentation/", "/presentation.html"]:
            pres_file = BASE_DIR / "presentation.html"
            if pres_file.exists():
                with open(pres_file, "rb") as f:
                    content = f.read()
                self.send_response(HTTPStatus.OK)
                self.send_header("Content-Type", "text/html; charset=utf-8")
                self.send_header("Content-Length", str(len(content)))
                self.end_headers()
                self.wfile.write(content)
                return

        if url.path in ["/admin", "/admin/", "/admin.html"]:
            self.send_response(HTTPStatus.OK)
            self.send_header("Content-Type", "text/html; charset=utf-8")
            self.end_headers()
            return
        if url.path in ["", "/", "/index.html"]:
            self.send_response(HTTPStatus.OK)
            self.send_header("Content-Type", "text/html; charset=utf-8")
            self.end_headers()
            return
        return super().do_HEAD()

    def do_GET(self):
        url = urlparse(self.path)
        if url.path in ["/favicon.ico", "/favicon.svg"]:
            svg_path = BASE_DIR / "favicon.svg"
            if svg_path.exists():
                with open(svg_path, "rb") as f:
                    data = f.read()
                self.send_response(HTTPStatus.OK)
                self.send_header("Content-Type", "image/svg+xml")
                self.send_header("Content-Length", str(len(data)))
                self.send_header("Cache-Control", "public, max-age=86400")
                self.end_headers()
                self.wfile.write(data)
            else:
                self.send_response(HTTPStatus.NO_CONTENT)
                self.end_headers()
            return

        if url.path == "/health" or url.path == "/api/health":
            self._send_json({"status": "ok", "service": "it-news-gemini", "time": now_kst().isoformat()})
            return

        if url.path == "/api/config":
            sb_ok, sb_reason = check_supabase_available()
            supabase_url, supabase_anon_key, _ = get_supabase_config()
            _, _, admin_emails = get_admin_config()
            self._send_json({
                "supabaseUrl": supabase_url if sb_ok else "",
                "supabaseAnonKey": supabase_anon_key if sb_ok else "",
                "supabaseAvailable": sb_ok,
                "supabaseReason": "" if sb_ok else sb_reason,
                "dailyLimit": DEFAULT_DAILY_LIMIT,
                "adminEmails": admin_emails
            })
            return

        if url.path == "/api/auth/me":
            token = self._extract_token()
            if not token:
                self._send_json({"error": "로그인이 필요합니다."}, status=HTTPStatus.UNAUTHORIZED)
                return
            user, err = verify_supabase_user(token)
            if err or not user:
                self._send_json({"error": err or "인증 실패"}, status=HTTPStatus.UNAUTHORIZED)
                return
            query_params = dict(q.split("=", 1) for q in url.query.split("&") if "=" in q)
            require_registered = query_params.get("requireRegistered", "") in ("1", "true", "yes")
            if require_registered and not user.get("is_admin", False):
                usage_db = _load_usage_data()
                _, reg_info = _find_registered_admin_user(
                    usage_db, user_id=user.get("id"), email=user.get("email")
                )
                if not reg_info:
                    self._send_json({
                        "error": "회원가입 후 관리자 페이지에 등록된 계정만 로그인할 수 있습니다. 먼저 '회원가입'을 진행해 주세요.",
                        "code": "ADMIN_UNREGISTERED_USER"
                    }, status=HTTPStatus.FORBIDDEN)
                    return
                if _is_withdrawn_record(reg_info):
                    self._send_json({"error": "탈퇴 처리된 계정입니다."}, status=HTTPStatus.FORBIDDEN)
                    return
                if reg_info.get("is_blocked") or reg_info.get("role") == "blocked":
                    self._send_json({"error": "관리자에 의해 이용이 정지된 계정입니다."}, status=HTTPStatus.FORBIDDEN)
                    return
            usage = get_user_usage(user["id"], user.get("email"))
            self._send_json({
                "user": {
                    "id": user["id"],
                    "email": user.get("email"),
                    "isAdmin": user.get("is_admin", False)
                },
                "usage": usage
            })
            return

        if url.path == "/api/user/usage":
            token = self._extract_token()
            if not token:
                self._send_json({"error": "로그인이 필요합니다."}, status=HTTPStatus.UNAUTHORIZED)
                return
            user, err = verify_supabase_user(token)
            if err or not user:
                self._send_json({"error": err or "인증 실패"}, status=HTTPStatus.UNAUTHORIZED)
                return
            
            usage = get_user_usage(user["id"], user.get("email"))
            self._send_json({
                "userId": user["id"],
                "email": user.get("email"),
                "isAdmin": user.get("is_admin", False),
                "role": usage.get("role", "user"),
                "usage": usage
            })
            return

        # ----------------- 관심 IT 분야 매일 AI 요약본 구독 상태 조회 (GET) -----------------
        if url.path == "/api/scrapbook/mail-subscription":
            token = self._extract_token()
            if not token:
                self._send_json({"error": "로그인이 필요합니다."}, status=HTTPStatus.UNAUTHORIZED)
                return
            user, err = verify_supabase_user(token)
            if err or not user:
                self._send_json({"error": err or "인증 실패"}, status=HTTPStatus.UNAUTHORIZED)
                return

            subs_db = _load_mail_subscriptions()
            user_subs = subs_db.get(user["id"], {})
            self._send_json({
                "success": True,
                "subscriptions": user_subs,
                "userEmail": user.get("email", "")
            })
            return

        # ----------------- 나만의 스크랩북(북마크) 목록 조회 API -----------------
        if url.path == "/api/scrapbook":
            token = self._extract_token()
            if not token:
                self._send_json({"error": "로그인이 필요합니다."}, status=HTTPStatus.UNAUTHORIZED)
                return
            user, err = verify_supabase_user(token)
            if err or not user:
                self._send_json({"error": err or "인증 실패"}, status=HTTPStatus.UNAUTHORIZED)
                return
            
            scrapbook_db = _load_scrapbook_data()
            items = scrapbook_db.get(user["id"], [])
            subs_db = _load_mail_subscriptions()
            user_subs = subs_db.get(user["id"], {})
            self._send_json({
                "success": True,
                "items": items,
                "count": len(items),
                "subscriptions": user_subs
            })
            return

        # ----------------- 관리자 전용 GET API -----------------
        if url.path == "/api/admin/stats":
            token = self._extract_token()
            admin_user, err = self._require_admin(token)
            if err:
                self._send_json({"error": err}, status=HTTPStatus.FORBIDDEN)
                return

            usage_db = _load_usage_data()
            today_str = today_kst_str()
            
            total_users = len(usage_db)
            today_queries = sum(u.get("used", 0) for u in usage_db.values() if u.get("date") == today_str)
            total_queries = sum(u.get("total_requests", u.get("used", 0)) for u in usage_db.values())
            blocked_users = sum(1 for u in usage_db.values() if u.get("is_blocked"))

            api_key, model_name = get_gemini_config()
            self._send_json({
                "stats": {
                    "totalUsers": total_users,
                    "todayQueries": today_queries,
                    "totalQueries": total_queries,
                    "blockedUsers": blocked_users,
                    "geminiModel": model_name,
                    "hasGeminiKey": bool(api_key),
                    "todayDate": today_str
                }
            })
            return

        if url.path == "/api/admin/users":
            token = self._extract_token()
            admin_user, err = self._require_admin(token)
            if err:
                self._send_json({"error": err}, status=HTTPStatus.FORBIDDEN)
                return

            usage_db = _load_usage_data()
            today_str = today_kst_str()
            users_list = []
            for uid, info in usage_db.items():
                used_today = info.get("used", 0) if info.get("date") == today_str else 0
                role = info.get("role") or ("admin" if is_admin_email(info.get("email")) else "user")
                default_limit = ROLE_DEFAULTS.get(role, DEFAULT_DAILY_LIMIT)
                limit = info.get("custom_limit", default_limit)
                is_blocked = (role == "blocked") or info.get("is_blocked", False)

                users_list.append({
                    "id": uid,
                    "email": info.get("email") or "익명 (" + uid[:8] + ")",
                    "role": role,
                    "isWithdrawn": bool(info.get("is_withdrawn") or role == "withdrawn"),
                    "usedToday": used_today,
                    "limit": limit,
                    "remaining": 0 if is_blocked else max(0, limit - used_today),
                    "isBlocked": is_blocked,
                    "totalRequests": info.get("total_requests", used_today),
                    "lastSeen": info.get("last_seen", "-")
                })

            users_list.sort(key=lambda x: x.get("usedToday", 0), reverse=True)
            self._send_json({"users": users_list})
            return

        if url.path == "/api/admin/logs":
            token = self._extract_token()
            admin_user, err = self._require_admin(token)
            if err:
                self._send_json({"error": err}, status=HTTPStatus.FORBIDDEN)
                return

            logs = _load_activity_logs()
            # 쿼리 파라미터 필터링 (예: ?category=ai&page=1&pageSize=20)
            query_params = dict(q.split("=", 1) for q in url.query.split("&") if "=" in q)
            cat_filter = query_params.get("category", "").strip().lower()
            if cat_filter and cat_filter != "all":
                logs = [l for l in logs if l.get("category", "").lower() == cat_filter]

            try:
                page = max(1, int(query_params.get("page", "1")))
            except ValueError:
                page = 1
            try:
                raw_size = int(query_params.get("pageSize", "20"))
            except ValueError:
                raw_size = 20
            page_size = max(10, min(100, raw_size))

            total = len(logs)
            total_pages = max(1, (total + page_size - 1) // page_size)
            if page > total_pages:
                page = total_pages
            start_idx = (page - 1) * page_size
            paged_logs = logs[start_idx:start_idx + page_size]

            self._send_json({
                "logs": paged_logs,
                "total": total,
                "page": page,
                "pageSize": page_size,
                "totalPages": total_pages
            })
            return

        # ----------------- 관리자 보고서 및 엑셀 다운로드 API -----------------
        if url.path == "/api/admin/ops-check":
            token = self._extract_token()
            admin_user, err = self._require_admin(token)
            if err:
                self._send_json({"error": err}, status=HTTPStatus.FORBIDDEN)
                return

            query_params = dict(q.split("=", 1) for q in url.query.split("&") if "=" in q)
            target = query_params.get("target", "all").strip().lower()
            record_history = query_params.get("record", "0") in ("1", "true", "yes")
            result = run_ops_check_suite(target=target, trigger="manual", record_history=record_history)
            self._send_json(result)
            return

        if url.path == "/api/admin/playwright-check":
            token = self._extract_token()
            admin_user, err = self._require_admin(token)
            if err:
                self._send_json({"error": err}, status=HTTPStatus.FORBIDDEN)
                return

            with _playwright_check_lock:
                history = _load_playwright_history()
            self._send_json({
                "success": True,
                "playwrightAvailable": is_playwright_available(),
                "serverPort": _server_listen_port,
                "latest": history[0] if history else None,
                "history": history[:10],
            })
            return

        if url.path == "/api/admin/auto-heal":
            token = self._extract_token()
            admin_user, err = self._require_admin(token)
            if err:
                self._send_json({"error": err}, status=HTTPStatus.FORBIDDEN)
                return

            with _auto_heal_lock:
                heal_history = _load_auto_heal_history()
            self._send_json({
                "success": True,
                "latest": heal_history[0] if heal_history else None,
                "history": heal_history[:10],
            })
            return

        if url.path == "/api/admin/reports":
            token = self._extract_token()
            admin_user, err = self._require_admin(token)
            if err:
                self._send_json({"error": err}, status=HTTPStatus.FORBIDDEN)
                return

            query_params = dict(q.split("=", 1) for q in url.query.split("&") if "=" in q)
            target_date = query_params.get("date", "").strip() or today_kst_str()
            
            report = get_or_generate_report(target_date)
            available_dates = list_saved_reports()
            self._send_json({
                "success": True,
                "report": report,
                "availableDates": available_dates
            })
            return

        if url.path == "/api/admin/reports/export":
            token = self._extract_token()
            admin_user, err = self._require_admin(token)
            if err:
                self._send_json({"error": err}, status=HTTPStatus.FORBIDDEN)
                return

            query_params = dict(q.split("=", 1) for q in url.query.split("&") if "=" in q)
            target_date = query_params.get("date", "").strip() or today_kst_str()
            report = get_or_generate_report(target_date)

            xlsx_data = create_excel_report_bytes(report)
            filename = f"ITNews_Daily_Report_{target_date}.xlsx"
            
            self.send_response(HTTPStatus.OK)
            self.send_header("Content-Type", "application/vnd.openxmlformats-officedocument.spreadsheetml.sheet")
            self.send_header("Content-Disposition", f'attachment; filename="{filename}"')
            self.send_header("Content-Length", str(len(xlsx_data)))
            self.send_header("Cache-Control", "no-cache, no-store, must-revalidate")
            self.end_headers()
            self.wfile.write(xlsx_data)
            return

        if url.path in ["/presentation", "/presentation/", "/presentation.html"]:
            pres_file = BASE_DIR / "presentation.html"
            if pres_file.exists():
                with open(pres_file, "rb") as f:
                    content = f.read()
                self.send_response(HTTPStatus.OK)
                self.send_header("Content-Type", "text/html; charset=utf-8")
                self.send_header("Content-Length", str(len(content)))
                self.end_headers()
                self.wfile.write(content)
                return

        if url.path in ["/admin", "/admin/", "/admin.html"]:
            admin_file = BASE_DIR / "admin.html"
            if admin_file.exists():
                with open(admin_file, "rb") as f:
                    content = f.read()
                self.send_response(HTTPStatus.OK)
                self.send_header("Content-Type", "text/html; charset=utf-8")
                self.send_header("Content-Length", str(len(content)))
                self.end_headers()
                self.wfile.write(content)
                return

        if url.path in ["", "/", "/index.html"]:
            news_file = BASE_DIR / "news.html"
            if news_file.exists():
                with open(news_file, "rb") as f:
                    content = f.read()
                self.send_response(HTTPStatus.OK)
                self.send_header("Content-Type", "text/html; charset=utf-8")
                self.send_header("Content-Length", str(len(content)))
                self.send_header("Cache-Control", "no-cache, no-store, must-revalidate")
                self.send_header("Pragma", "no-cache")
                self.send_header("Expires", "0")
                self.end_headers()
                self.wfile.write(content)
                return

    def do_POST(self):
        url = urlparse(self.path)
        client_ip = self.client_address[0] if self.client_address else "127.0.0.1"

        # ----------------- 스크랩북(북마크) 추가/토글/삭제 API -----------------
        if url.path == "/api/scrapbook/batch-add":
            content_length = int(self.headers.get("Content-Length", 0))
            post_data = json.loads(self.rfile.read(content_length).decode("utf-8")) if content_length > 0 else {}
            token = self._extract_token(post_data)

            if not token:
                self._send_json({"error": "로그인이 필요한 기능입니다."}, status=HTTPStatus.UNAUTHORIZED)
                return

            user, err = verify_supabase_user(token)
            if err or not user:
                self._send_json({"error": err or "인증 실패"}, status=HTTPStatus.UNAUTHORIZED)
                return

            articles = post_data.get("articles", [])
            if not isinstance(articles, list) or len(articles) == 0:
                self._send_json({"error": "스크랩할 기사 목록이 비어 있습니다."}, status=HTTPStatus.BAD_REQUEST)
                return

            user_id = user["id"]
            user_email = user.get("email", "")
            scrapbook_db = _load_scrapbook_data()
            user_items = scrapbook_db.get(user_id, [])

            added_count = 0
            for article in articles:
                title = article.get("title", "").strip()
                link = article.get("link", "").strip()
                if not title and not link:
                    continue

                # 중복 검사 (제목과 링크가 모두 일치하거나, 링크가 존재하고 동일한 경우)
                exists = any(
                    (link and item.get("link") == link and title and item.get("title") == title) or
                    (link and item.get("link") == link and "google.com/search" not in link) or
                    (title and item.get("title") == title)
                    for item in user_items
                )
                if not exists:
                    cat_detected = article.get("category") or detect_article_category(title, article.get("description", ""))
                    new_item = {
                        "id": f"scrap_{int(time.time()*1000)}_{abs(hash(title or link)) % 10000}",
                        "title": title,
                        "source": article.get("source", "IT News"),
                        "link": link,
                        "pubDate": article.get("pubDate", ""),
                        "description": article.get("description", ""),
                        "category": cat_detected,
                        "savedAt": now_kst_str()
                    }
                    user_items.insert(0, new_item)
                    added_count += 1

            if added_count > 0:
                add_activity_log(
                    user_id=user_id,
                    email=user_email,
                    action="SCRAP_BATCH_ADD",
                    details=f"기사 {added_count}건 일괄 스크랩 추가",
                    category="general",
                    ip=client_ip
                )

            scrapbook_db[user_id] = user_items
            _save_scrapbook_data(scrapbook_db)

            # 동일 IT분야 3개 이상 스크랩 시 자동 메일 발송 의사 확인 트리거 계산
            subs_db = _load_mail_subscriptions()
            user_subs = subs_db.get(user_id, {})
            cat_counts = {}
            for it in user_items:
                c = it.get("category") or detect_article_category(it.get("title", ""), it.get("description", ""))
                if c and c != "기타 IT":
                    cat_counts[c] = cat_counts.get(c, 0) + 1

            prompt_category = None
            for cat_name, cnt in cat_counts.items():
                if cnt >= 3:
                    # 이미 구독 활성화 상태거나 거절한 적 없는 경우 확인 트리거 제공
                    sub_info = user_subs.get(cat_name, {})
                    if not sub_info.get("active") and not sub_info.get("dismissed"):
                        prompt_category = cat_name
                        break

            self._send_json({
                "success": True,
                "addedCount": added_count,
                "itemCount": len(user_items),
                "items": user_items,
                "subscriptions": user_subs,
                "promptCategory": prompt_category,
                "categoryCount": cat_counts.get(prompt_category, 0) if prompt_category else 0
            })
            return

        if url.path == "/api/scrapbook/toggle":
            content_length = int(self.headers.get("Content-Length", 0))
            post_data = json.loads(self.rfile.read(content_length).decode("utf-8")) if content_length > 0 else {}
            token = self._extract_token(post_data)

            if not token:
                self._send_json({"error": "로그인이 필요한 기능입니다."}, status=HTTPStatus.UNAUTHORIZED)
                return

            user, err = verify_supabase_user(token)
            if err or not user:
                self._send_json({"error": err or "인증 실패"}, status=HTTPStatus.UNAUTHORIZED)
                return

            article = post_data.get("article", {})
            title = article.get("title", "").strip()
            link = article.get("link", "").strip()
            if not title and not link:
                self._send_json({"error": "기사 정보가 올바르지 않습니다."}, status=HTTPStatus.BAD_REQUEST)
                return

            user_id = user["id"]
            user_email = user.get("email", "")
            scrapbook_db = _load_scrapbook_data()
            user_items = scrapbook_db.get(user_id, [])

            # 동일 기사 중복 여부 확인 (제목과 링크 복합 검증)
            existing_idx = None
            for idx, item in enumerate(user_items):
                item_title = item.get("title", "").strip()
                item_link = item.get("link", "").strip()
                if (title and item_title and title == item_title) or \
                   (link and item_link and link == item_link and "google.com/search" not in link):
                    existing_idx = idx
                    break

            is_scrapped = False
            if existing_idx is not None:
                # 스크랩 해제
                removed = user_items.pop(existing_idx)
                is_scrapped = False
                add_activity_log(
                    user_id=user_id,
                    email=user_email,
                    action="SCRAP_REMOVE",
                    details=f"기사 스크랩 해제: '{removed.get('title', '')[:30]}'",
                    category="general",
                    ip=client_ip
                )
            else:
                # 신규 스크랩 저장
                cat_detected = article.get("category") or detect_article_category(title, article.get("description", ""))
                new_item = {
                    "id": f"scrap_{int(time.time()*1000)}_{abs(hash(title or link)) % 10000}",
                    "title": title,
                    "source": article.get("source", "IT News"),
                    "link": link,
                    "pubDate": article.get("pubDate", ""),
                    "description": article.get("description", ""),
                    "category": cat_detected,
                    "savedAt": now_kst_str()
                }
                user_items.insert(0, new_item)
                is_scrapped = True
                add_activity_log(
                    user_id=user_id,
                    email=user_email,
                    action="SCRAP_ADD",
                    details=f"기사 스크랩 추가: '{title[:30]}'",
                    category="general",
                    ip=client_ip
                )

            scrapbook_db[user_id] = user_items
            _save_scrapbook_data(scrapbook_db)

            subs_db = _load_mail_subscriptions()
            user_subs = subs_db.get(user_id, {})
            prompt_category = None
            cat_count = 0
            if is_scrapped:
                cat_counts = {}
                for it in user_items:
                    c = it.get("category") or detect_article_category(it.get("title", ""), it.get("description", ""))
                    if c and c != "기타 IT":
                        cat_counts[c] = cat_counts.get(c, 0) + 1

                for cat_name, cnt in cat_counts.items():
                    if cnt >= 3:
                        sub_info = user_subs.get(cat_name, {})
                        if not sub_info.get("active") and not sub_info.get("dismissed"):
                            prompt_category = cat_name
                            cat_count = cnt
                            break

            self._send_json({
                "success": True,
                "isScrapped": is_scrapped,
                "itemCount": len(user_items),
                "items": user_items,
                "subscriptions": user_subs,
                "promptCategory": prompt_category,
                "categoryCount": cat_count
            })
            return


        # ----------------- 관심 IT 분야 매일 AI 요약본 자동 메일 구독 API -----------------
        if url.path == "/api/scrapbook/mail-subscription":
            content_length = int(self.headers.get("Content-Length", 0))
            post_data = json.loads(self.rfile.read(content_length).decode("utf-8")) if (content_length > 0 and self.command == "POST") else {}
            token = self._extract_token(post_data)
            if not token and "Authorization" in self.headers:
                auth_h = self.headers.get("Authorization", "")
                if auth_h.startswith("Bearer "):
                    token = auth_h[7:].strip()

            if not token:
                self._send_json({"error": "로그인이 필요한 기능입니다."}, status=HTTPStatus.UNAUTHORIZED)
                return

            user, err = verify_supabase_user(token)
            if err or not user:
                self._send_json({"error": err or "인증 실패"}, status=HTTPStatus.UNAUTHORIZED)
                return

            user_id = user["id"]
            user_email = user.get("email", "")

            if self.command == "GET":
                subs_db = _load_mail_subscriptions()
                user_subs = subs_db.get(user_id, {})
                self._send_json({
                    "success": True,
                    "subscriptions": user_subs,
                    "userEmail": user_email
                })
                return

            elif self.command == "POST":
                category = post_data.get("category", "").strip()
                email = post_data.get("email", "").strip() or user_email
                send_time = post_data.get("sendTime", "09:00").strip()
                active = bool(post_data.get("active", True))

                if not category:
                    self._send_json({"error": "구독할 IT 분야를 지정해 주세요."}, status=HTTPStatus.BAD_REQUEST)
                    return

                if active and (not email or "@" not in email or "." not in email):
                    self._send_json({"error": "올바른 이메일 주소를 입력해 주세요."}, status=HTTPStatus.BAD_REQUEST)
                    return

                subs_db = _load_mail_subscriptions()
                if user_id not in subs_db:
                    subs_db[user_id] = {}

                subs_db[user_id][category] = {
                    "category": category,
                    "email": email,
                    "sendTime": send_time,
                    "active": active,
                    "dismissed": not active,
                    "updatedAt": now_kst_str()
                }
                _save_mail_subscriptions(subs_db)

                action_type = "AUTO_MAIL_SUBSCRIBE" if active else "AUTO_MAIL_UNSUBSCRIBE"
                add_activity_log(
                    user_id=user_id,
                    email=email,
                    action=action_type,
                    details=f"[{category}] 매일 요약 메일 {send_time} {'활성화' if active else '취소(해제)'} (수신: {email})",
                    category="general",
                    ip=client_ip
                )

                self._send_json({
                    "success": True,
                    "message": f"[{category}] 매일 {send_time} 자동 메일 전송이 {'활성화' if active else '취소'}되었습니다.",
                    "subscription": subs_db[user_id][category],
                    "subscriptions": subs_db[user_id]
                })
                return

        if url.path == "/api/scrapbook/mail-subscription/send-now":
            content_length = int(self.headers.get("Content-Length", 0))
            post_data = json.loads(self.rfile.read(content_length).decode("utf-8")) if content_length > 0 else {}
            token = self._extract_token(post_data)

            if not token:
                self._send_json({"error": "로그인이 필요한 기능입니다."}, status=HTTPStatus.UNAUTHORIZED)
                return

            user, err = verify_supabase_user(token)
            if err or not user:
                self._send_json({"error": err or "인증 실패"}, status=HTTPStatus.UNAUTHORIZED)
                return

            user_id = user["id"]
            user_email = user.get("email", "")
            category = post_data.get("category", "").strip()
            subs_db = _load_mail_subscriptions()
            existing_sub = subs_db.get(user_id, {}).get(category, {})
            email = post_data.get("email", "").strip() or existing_sub.get("email", "").strip() or user_email

            if not category:
                self._send_json({"error": "요약 메일을 보낼 IT 분야를 지정해 주세요."}, status=HTTPStatus.BAD_REQUEST)
                return

            if not email or "@" not in email or "." not in email:
                self._send_json({"error": "올바른 이메일 주소를 입력해 주세요."}, status=HTTPStatus.BAD_REQUEST)
                return

            articles = fetch_news_articles(category, limit=5)
            summary = generate_gemini_summary(category, articles)
            ok, msg = send_news_email(email, category, summary, articles)

            if not ok:
                self._send_json({"error": msg}, status=HTTPStatus.BAD_REQUEST)
                return

            add_activity_log(
                user_id=user_id,
                email=email,
                action="AUTO_MAIL_SEND_NOW",
                details=f"[{category}] 지금 바로 요약 메일 발송 완료 (수신: {email})",
                category="ai",
                ip=client_ip
            )

            self._send_json({
                "success": True,
                "message": msg,
                "category": category,
                "email": email
            })
            return

        if url.path == "/api/scrapbook/mail-subscription/dismiss":
            content_length = int(self.headers.get("Content-Length", 0))
            post_data = json.loads(self.rfile.read(content_length).decode("utf-8")) if content_length > 0 else {}
            token = self._extract_token(post_data)

            if not token:
                self._send_json({"error": "로그인이 필요합니다."}, status=HTTPStatus.UNAUTHORIZED)
                return

            user, err = verify_supabase_user(token)
            if err or not user:
                self._send_json({"error": err or "인증 실패"}, status=HTTPStatus.UNAUTHORIZED)
                return

            user_id = user["id"]
            category = post_data.get("category", "").strip()

            subs_db = _load_mail_subscriptions()
            if user_id not in subs_db:
                subs_db[user_id] = {}

            # '아니요' 선택 시 자동전송 비활성화 및 제안 팝업 안 뜨도록 dismissed 저장
            subs_db[user_id][category] = {
                "category": category,
                "active": False,
                "dismissed": True,
                "updatedAt": now_kst_str()
            }
            _save_mail_subscriptions(subs_db)

            add_activity_log(
                user_id=user_id,
                email=user.get("email", ""),
                action="AUTO_MAIL_DISMISSED",
                details=f"[{category}] 매일 자동 요약 메일 제안 거절(아니요)",
                category="general",
                ip=client_ip
            )

            self._send_json({
                "success": True,
                "message": f"[{category}] 자동 전송 기능이 비활성화되었습니다.",
                "subscriptions": subs_db[user_id]
            })
            return

        # ----------------- 스크랩 목록 일괄 요약 리포트 생성 API -----------------
        if url.path == "/api/scrapbook/summarize":
            content_length = int(self.headers.get("Content-Length", 0))
            post_data = json.loads(self.rfile.read(content_length).decode("utf-8")) if content_length > 0 else {}
            token = self._extract_token(post_data)

            if not token:
                self._send_json({"error": "로그인이 필요합니다."}, status=HTTPStatus.UNAUTHORIZED)
                return

            user, err = verify_supabase_user(token)
            if err or not user:
                self._send_json({"error": err or "인증 실패"}, status=HTTPStatus.UNAUTHORIZED)
                return

            user_id = user["id"]
            user_email = user.get("email", "")
            scrapbook_db = _load_scrapbook_data()
            user_items = scrapbook_db.get(user_id, [])

            if not user_items:
                self._send_json({
                    "error": "스크랩한 기사가 없습니다. 먼저 기사를 스크랩북에 담아주세요!"
                }, status=HTTPStatus.BAD_REQUEST)
                return

            # AI 종합 요약 생성
            summary = generate_scrapbook_summary(user_items)

            add_activity_log(
                user_id=user_id,
                email=user_email,
                action="SCRAP_SUMMARIZE",
                details=f"스크랩북 기사 {len(user_items)}건 종합 AI 브리핑 요약 요청",
                category="ai",
                ip=client_ip
            )

            self._send_json({
                "success": True,
                "summary": summary,
                "itemCount": len(user_items)
            })
            return

        # ----------------- 로컬 서버 회원가입 및 로그인 API -----------------
        if url.path == "/api/auth/signup":
            content_length = int(self.headers.get("Content-Length", 0))
            try:
                post_data = json.loads(self.rfile.read(content_length).decode("utf-8")) if content_length > 0 else {}
            except Exception:
                self._send_json({"error": "잘못된 요청 형식입니다."}, status=HTTPStatus.BAD_REQUEST)
                return

            name = str(post_data.get("name", "")).strip()
            email = str(post_data.get("email", "")).strip().lower()
            password = str(post_data.get("password", ""))

            if not name or not email or not password:
                self._send_json({"error": "이름, 이메일, 비밀번호를 모두 입력해 주세요."}, status=HTTPStatus.BAD_REQUEST)
                return
            if "@" not in email or "." not in email.split("@", 1)[-1]:
                self._send_json({"error": "올바른 이메일 주소를 입력해 주세요."}, status=HTTPStatus.BAD_REQUEST)
                return
            if len(password) < 6:
                self._send_json({"error": "비밀번호는 최소 6자 이상이어야 합니다."}, status=HTTPStatus.BAD_REQUEST)
                return

            with _local_users_lock:
                users_db = _load_local_users()
                if email in users_db:
                    self._send_json({"error": "이미 가입된 이메일 주소입니다. 로그인해 주세요."}, status=HTTPStatus.CONFLICT)
                    return

                usage_db = _load_usage_data()
                existing_uid = None
                for uid_key, u_info in usage_db.items():
                    if str(u_info.get("email", "")).strip().lower() == email:
                        if _is_withdrawn_record(u_info):
                            self._send_json({"error": "탈퇴 처리된 계정입니다. 다른 이메일로 가입해 주세요."}, status=HTTPStatus.FORBIDDEN)
                            return
                        existing_uid = uid_key
                        break

                uid = existing_uid or f"usr_{int(time.time() * 1000)}_{secrets.token_hex(3)}"
                now_str = now_kst_str()
                users_db[email] = {
                    "id": uid,
                    "name": name,
                    "email": email,
                    "password_hash": _hash_password(password),
                    "created_at": now_str
                }
                _save_local_users(users_db)

                u_info = usage_db.get(uid, {})
                role = u_info.get("role") or ("admin" if is_admin_email(email) else "user")
                u_info.update({
                    "id": uid,
                    "email": email,
                    "role": role,
                    "last_seen": now_str,
                    "custom_limit": u_info.get("custom_limit", ROLE_DEFAULTS.get(role, DEFAULT_DAILY_LIMIT))
                })
                usage_db[uid] = u_info
                _save_usage_data(usage_db)

            token = _issue_local_token(uid)
            add_activity_log(
                user_id=uid,
                email=email,
                action="SIGNUP",
                details=f"로컬 계정 회원가입 성공 ({name})",
                category="auth",
                ip=client_ip
            )
            self._send_json({
                "success": True,
                "token": token,
                "user": {
                    "id": uid,
                    "name": name,
                    "email": email,
                    "type": "local",
                    "isAdmin": is_admin_email(email)
                }
            })
            return

        if url.path == "/api/auth/login":
            content_length = int(self.headers.get("Content-Length", 0))
            try:
                post_data = json.loads(self.rfile.read(content_length).decode("utf-8")) if content_length > 0 else {}
            except Exception:
                self._send_json({"error": "잘못된 요청 형식입니다."}, status=HTTPStatus.BAD_REQUEST)
                return

            email = str(post_data.get("email", "")).strip().lower()
            password = str(post_data.get("password", ""))

            if not email or not password:
                self._send_json({"error": "이메일과 비밀번호를 입력해 주세요."}, status=HTTPStatus.BAD_REQUEST)
                return
            if "@" not in email or "." not in email.split("@", 1)[-1]:
                self._send_json({"error": "올바른 이메일 주소를 입력해 주세요."}, status=HTTPStatus.BAD_REQUEST)
                return

            usage_db = _load_usage_data()
            matched_usage_uid, matched_usage_info = _find_registered_admin_user(usage_db, email=email)
            if matched_usage_info and _is_withdrawn_record(matched_usage_info):
                self._send_json({"error": "탈퇴 처리된 계정입니다. 다른 이메일로 로그인해 주세요."}, status=HTTPStatus.FORBIDDEN)
                return

            with _local_users_lock:
                users_db = _load_local_users()
                user_rec = users_db.get(email)

            if not user_rec:
                if matched_usage_info:
                    if matched_usage_info.get("is_blocked") or matched_usage_info.get("role") == "blocked":
                        self._send_json({"error": "관리자에 의해 이용이 정지된 계정입니다."}, status=HTTPStatus.FORBIDDEN)
                        return
                    if len(password) < 6:
                        self._send_json({"error": "비밀번호는 최소 6자 이상이어야 합니다."}, status=HTTPStatus.BAD_REQUEST)
                        return
                    # 기존 등록 계정(user_usage.json)이 로컬 인증 DB(local_users.json)에 없으면 입력한 비밀번호로 자동 동기화
                    now_str = now_kst_str()
                    uid = matched_usage_uid or f"usr_{int(time.time() * 1000)}_{secrets.token_hex(3)}"
                    user_rec = {
                        "id": uid,
                        "name": matched_usage_info.get("name") or email.split("@")[0],
                        "email": email,
                        "password_hash": _hash_password(password),
                        "created_at": now_str
                    }
                    with _local_users_lock:
                        users_db = _load_local_users()
                        users_db[email] = user_rec
                        _save_local_users(users_db)
                    add_activity_log(
                        user_id=uid,
                        email=email,
                        action="LOCAL_PASSWORD_SYNC",
                        details="기존 등록 계정 로컬 비밀번호 자동 등록",
                        category="auth",
                        ip=client_ip
                    )
                else:
                    add_activity_log(
                        user_id="-",
                        email=email,
                        action="LOGIN_FAIL",
                        details="로그인 차단 (회원가입 및 관리자 페이지 미등록 계정)",
                        category="auth",
                        ip=client_ip
                    )
                    self._send_json({
                        "error": "회원가입 후 관리자 페이지에 등록된 계정만 로그인할 수 있습니다. 먼저 '회원가입'을 진행해 주세요.",
                        "code": "SIGNUP_REQUIRED"
                    }, status=HTTPStatus.UNAUTHORIZED)
                    return

            if not _verify_password(password, user_rec.get("password_hash", "")):
                add_activity_log(
                    user_id=user_rec.get("id", "-"),
                    email=email,
                    action="LOGIN_FAIL",
                    details="로컬 로그인 비밀번호 불일치",
                    category="auth",
                    ip=client_ip
                )
                self._send_json({"error": "이메일 또는 비밀번호가 일치하지 않습니다."}, status=HTTPStatus.UNAUTHORIZED)
                return

            reg_uid, u_info = _find_registered_admin_user(
                usage_db, user_id=user_rec.get("id"), email=email
            )
            if not u_info:
                add_activity_log(
                    user_id=user_rec.get("id", "-"),
                    email=email,
                    action="LOGIN_FAIL",
                    details="로그인 차단 (관리자 페이지에 미등록된 계정)",
                    category="auth",
                    ip=client_ip
                )
                self._send_json({
                    "error": "관리자 페이지에 등록되어 있지 않은 계정입니다. 회원가입 후 다시 시도해 주세요.",
                    "code": "ADMIN_UNREGISTERED_USER"
                }, status=HTTPStatus.FORBIDDEN)
                return

            uid = reg_uid or user_rec["id"]
            if _is_withdrawn_record(u_info):
                self._send_json({"error": "탈퇴 처리된 계정입니다."}, status=HTTPStatus.FORBIDDEN)
                return
            if u_info.get("is_blocked") or u_info.get("role") == "blocked":
                self._send_json({"error": "관리자에 의해 이용이 정지된 계정입니다."}, status=HTTPStatus.FORBIDDEN)
                return

            now_str = now_kst_str()
            role = u_info.get("role") or ("admin" if is_admin_email(email) else "user")
            u_info.update({
                "id": uid,
                "email": email,
                "role": role,
                "last_seen": now_str,
                "custom_limit": u_info.get("custom_limit", ROLE_DEFAULTS.get(role, DEFAULT_DAILY_LIMIT))
            })
            usage_db[uid] = u_info
            _save_usage_data(usage_db)

            token = _issue_local_token(uid)
            add_activity_log(
                user_id=uid,
                email=email,
                action="LOGIN",
                details="로컬 계정 로그인 성공 (관리자 등록 확인됨)",
                category="auth",
                ip=client_ip
            )
            self._send_json({
                "success": True,
                "autoRegistered": False,
                "token": token,
                "user": {
                    "id": uid,
                    "name": user_rec.get("name") or email.split("@")[0],
                    "email": email,
                    "type": "local",
                    "isAdmin": is_admin_email(email)
                }
            })
            return

        # ----------------- 사용자 인증 활동 로그 기록 API -----------------
        if url.path == "/api/auth/log":
            content_length = int(self.headers.get("Content-Length", 0))
            post_data = json.loads(self.rfile.read(content_length).decode("utf-8")) if content_length > 0 else {}
            action = post_data.get("action", "LOGIN")
            user_id = post_data.get("userId", "-")
            email = post_data.get("email", "-")
            details = post_data.get("details", "")

            add_activity_log(
                user_id=user_id,
                email=email,
                action=action,
                details=details or f"사용자 {action} 처리됨",
                category="auth",
                ip=client_ip
            )

            # 사용자 DB에 접속 시간 및 기본 정보 동기화 (신규 등록은 회원가입 시에만 허용)
            if user_id and user_id != "-":
                usage_db = _load_usage_data()
                reg_uid, existing_info = _find_registered_admin_user(usage_db, user_id=user_id, email=email)
                if action in ("SIGNUP", "SIGNUP_PENDING") or existing_info is not None:
                    target_uid = reg_uid or user_id
                    u_info = existing_info or {}
                    now_str = now_kst_str()
                    role = u_info.get("role") or ("admin" if is_admin_email(email) else "user")
                    u_info.update({
                        "id": target_uid,
                        "email": (email if email and email != "-" else "") or u_info.get("email", ""),
                        "role": role,
                        "last_seen": now_str,
                        "custom_limit": u_info.get("custom_limit", ROLE_DEFAULTS.get(role, DEFAULT_DAILY_LIMIT))
                    })
                    usage_db[target_uid] = u_info
                    _save_usage_data(usage_db)

            self._send_json({"success": True})
            return

        # ----------------- 일반회원 회원탈퇴 및 영구삭제 API -----------------
        if url.path == "/api/auth/delete-account":
            content_length = int(self.headers.get("Content-Length", 0))
            post_data = json.loads(self.rfile.read(content_length).decode("utf-8")) if content_length > 0 else {}
            token = self._extract_token(post_data)

            if not token:
                self._send_json({"error": "로그인이 필요합니다."}, status=HTTPStatus.UNAUTHORIZED)
                return

            user, err = verify_supabase_user(token)
            if err or not user:
                self._send_json({"error": err or "유효하지 않은 세션입니다."}, status=HTTPStatus.UNAUTHORIZED)
                return

            user_id = user["id"]
            user_email = user.get("email", "")

            # 관리자 계정 탈퇴 방지
            if user_id == "admin_master" or user.get("username") == "admin":
                self._send_json({"error": "시스템 관리자 계정은 탈퇴할 수 없습니다."}, status=HTTPStatus.FORBIDDEN)
                return

            # 1. Supabase Auth 계정 영구 삭제 시도 (비밀번호 및 로그인 권한 무효화)
            deleted, msg = delete_supabase_user(user_id)

            # 1-1. 로컬 인증 DB에서도 계정 및 비밀번호 해시 영구 삭제
            with _local_users_lock:
                users_db = _load_local_users()
                keys_to_delete = [
                    k for k, v in users_db.items()
                    if v.get("id") == user_id or k.lower() == user_email.lower()
                ]
                for k in keys_to_delete:
                    del users_db[k]
                if keys_to_delete:
                    _save_local_users(users_db)

            # 2. 계정 상태를 'withdrawn'(탈퇴) 상태로 전환하여 로그인 차단 및 이전 이용 기록 보존
            usage_db = _load_usage_data()
            if user_id in usage_db:
                usage_db[user_id]["role"] = "withdrawn"
                usage_db[user_id]["is_blocked"] = True
                usage_db[user_id]["is_withdrawn"] = True
                usage_db[user_id]["withdrawn_at"] = now_kst_str()
                usage_db[user_id]["custom_limit"] = 0
                _save_usage_data(usage_db)

            # 3. 활동 로그에 탈퇴 로그를 명확히 보존 및 기록 (이전 로그 영구 보존)
            add_activity_log(
                user_id=user_id,
                email=user_email,
                action="USER_WITHDRAW",
                details=f"회원 탈퇴 완료: 이전 활동 기록 및 감사 로그는 영구 보존되며, 로그인 계정 정보는 파기됨 ({msg})",
                category="auth",
                ip=client_ip
            )

            self._send_json({
                "success": True,
                "message": "회원 탈퇴가 완료되었습니다. 이전 이용 기록과 탈퇴 로그는 안전하게 보존되며, 로그인 계정은 삭제되었습니다."
            })
            return

        # ----------------- 관리자 아이디/비밀번호 로그인 -----------------
        if url.path == "/api/admin/login":
            content_length = int(self.headers.get("Content-Length", 0))
            post_data = json.loads(self.rfile.read(content_length).decode("utf-8")) if content_length > 0 else {}
            username = post_data.get("username", "").strip()
            password = post_data.get("password", "").strip()
            admin_username, admin_password, admin_emails = get_admin_config()

            # 아이디(username 또는 관리자 email) 및 비밀번호 일치 확인
            is_valid_user = (username.lower() == admin_username.lower()) or (username.lower() in admin_emails)
            is_valid_pw = _verify_admin_password(password)

            if is_valid_user and is_valid_pw:
                token = _issue_admin_session_token(admin_username)
                add_activity_log(
                    user_id=f"admin_{admin_username}",
                    email=username,
                    action="ADMIN_LOGIN",
                    details=f"관리자 '{username}' 대시보드 로그인 성공",
                    category="admin",
                    ip=client_ip
                )
                self._send_json({
                    "success": True,
                    "token": token,
                    "user": {
                        "id": f"admin_{admin_username}",
                        "username": admin_username,
                        "email": username if "@" in username else f"{admin_username}@itnews.internal",
                        "isAdmin": True
                    }
                })
            else:
                add_activity_log(
                    user_id="-",
                    email=username or "알 수 없음",
                    action="ADMIN_LOGIN_FAIL",
                    details=f"관리자 로그인 실패 (입력 아이디: '{username}')",
                    category="admin",
                    ip=client_ip
                )
                self._send_json({"error": "아이디 또는 비밀번호가 일치하지 않습니다."}, status=HTTPStatus.UNAUTHORIZED)
            return

        # ----------------- 관리자 본인 비밀번호 변경 -----------------
        if url.path == "/api/admin/change-password":
            content_length = int(self.headers.get("Content-Length", 0))
            post_data = json.loads(self.rfile.read(content_length).decode("utf-8")) if content_length > 0 else {}

            token = self._extract_token(post_data)
            admin_user, err = self._require_admin(token)
            if err:
                self._send_json({"error": err}, status=HTTPStatus.FORBIDDEN)
                return

            current_pw = str(post_data.get("currentPassword", "")).strip()
            new_pw = str(post_data.get("newPassword", "")).strip()
            confirm_pw = str(post_data.get("confirmPassword", "")).strip()

            if not current_pw or not new_pw:
                self._send_json({"error": "현재 비밀번호와 새 비밀번호를 모두 입력해 주세요."}, status=HTTPStatus.BAD_REQUEST)
                return
            if not _verify_admin_password(current_pw):
                self._send_json({"error": "현재 관리자 비밀번호가 일치하지 않습니다."}, status=HTTPStatus.UNAUTHORIZED)
                return
            if len(new_pw) < 6:
                self._send_json({"error": "새 비밀번호는 최소 6자 이상이어야 합니다."}, status=HTTPStatus.BAD_REQUEST)
                return
            if confirm_pw and new_pw != confirm_pw:
                self._send_json({"error": "새 비밀번호와 확인 비밀번호가 일치하지 않습니다."}, status=HTTPStatus.BAD_REQUEST)
                return
            if new_pw == current_pw:
                self._send_json({"error": "새 비밀번호는 현재 비밀번호와 다르게 입력해 주세요."}, status=HTTPStatus.BAD_REQUEST)
                return

            admin_username, _, _ = get_admin_config()
            with _admin_credentials_lock:
                creds = _load_admin_credentials()
                new_epoch = int(creds.get("token_epoch", 0)) + 1
                creds.update({
                    "username": admin_username,
                    "password_hash": _hash_password(new_pw),
                    "token_epoch": new_epoch,
                    "updated_at": now_kst_str(),
                })
                _save_admin_credentials(creds)

            new_token = _issue_admin_session_token(admin_username, epoch=new_epoch)
            add_activity_log(
                user_id=admin_user.get("id", f"admin_{admin_username}"),
                email=admin_user.get("email", admin_username),
                action="ADMIN_PASSWORD_CHANGE",
                details=f"관리자({admin_username}) 비밀번호 변경 완료 (기존 세션 토큰 무효화)",
                category="admin",
                ip=client_ip,
            )
            self._send_json({
                "success": True,
                "token": new_token,
                "message": "관리자 비밀번호가 성공적으로 변경되었습니다.",
            })
            return

        # ----------------- 관리자 Playwright 자동 E2E 점검 실행/저장 -----------------
        if url.path == "/api/admin/playwright-check":
            content_length = int(self.headers.get("Content-Length", 0))
            post_data = json.loads(self.rfile.read(content_length).decode("utf-8")) if content_length > 0 else {}

            token = self._extract_token(post_data)
            admin_user, err = self._require_admin(token)
            if err:
                self._send_json({"error": err}, status=HTTPStatus.FORBIDDEN)
                return

            action = str(post_data.get("action", "run")).strip().lower()
            target = str(post_data.get("target", "local")).strip().lower()
            trigger = str(post_data.get("trigger", "manual")).strip()

            if action == "save_browser_report":
                raw_results = post_data.get("results") or []
                results = [
                    {
                        "name": str(r.get("name", ""))[:120],
                        "passed": bool(r.get("passed")),
                        "message": str(r.get("message", ""))[:300],
                    }
                    for r in raw_results if isinstance(r, dict)
                ]
                passed_count = sum(1 for r in results if r["passed"])
                total_count = len(results)
                console_errors = post_data.get("consoleErrors") or []
                entry = {
                    "checkedAt": now_kst_str(),
                    "trigger": trigger,
                    "mode": "browser_e2e",
                    "modeLabel": "브라우저 내장 E2E",
                    "target": target,
                    "targetUrl": str(post_data.get("targetUrl", "")),
                    "overallOk": (total_count > 0) and (passed_count == total_count) and (len(console_errors) == 0),
                    "passedCount": passed_count,
                    "totalCount": total_count,
                    "consoleErrorCount": len(console_errors),
                    "elapsedMs": int(post_data.get("elapsedMs", 0) or 0),
                    "results": results,
                    "consoleErrors": [str(e)[:250] for e in console_errors[:10]],
                }
                history = _record_playwright_entry(
                    entry,
                    log_user_id=admin_user.get("id", "admin"),
                    log_email=admin_user.get("email", "admin"),
                    ip=client_ip,
                )
                self._send_json({
                    "success": True,
                    "playwrightAvailable": is_playwright_available(),
                    "entry": entry,
                    "history": history[:10],
                })
                return

            res_data = run_playwright_e2e_check(
                target=target,
                trigger=trigger,
                log_user_id=admin_user.get("id", "admin"),
                log_email=admin_user.get("email", "admin"),
                ip=client_ip,
            )
            status_code = HTTPStatus.OK if res_data.get("success", True) else HTTPStatus.INTERNAL_SERVER_ERROR
            self._send_json(res_data, status=status_code)
            return

        # ----------------- 관리자 오류 감지 자동 복구(Self-Healing) 실행 -----------------
        if url.path == "/api/admin/auto-heal":
            content_length = int(self.headers.get("Content-Length", 0))
            post_data = json.loads(self.rfile.read(content_length).decode("utf-8")) if content_length > 0 else {}

            token = self._extract_token(post_data)
            admin_user, err = self._require_admin(token)
            if err:
                self._send_json({"error": err}, status=HTTPStatus.FORBIDDEN)
                return

            trigger = str(post_data.get("trigger", "manual")).strip()
            issues = post_data.get("issues") or []
            recheck_pw = bool(post_data.get("recheckPlaywright", True))

            heal_res = run_auto_heal(
                trigger=trigger,
                issues=issues,
                recheck_playwright=recheck_pw,
                log_user_id=admin_user.get("id", "admin"),
                log_email=admin_user.get("email", "admin"),
                ip=client_ip,
            )
            self._send_json(heal_res)
            return

        # ----------------- 관리자 사용자 권한 및 설정 변경 -----------------
        if url.path == "/api/admin/update-user":
            content_length = int(self.headers.get("Content-Length", 0))
            post_data = json.loads(self.rfile.read(content_length).decode("utf-8")) if content_length > 0 else {}
            
            token = self._extract_token(post_data)
            admin_user, err = self._require_admin(token)
            if err:
                self._send_json({"error": err}, status=HTTPStatus.FORBIDDEN)
                return

            target_user_id = post_data.get("userId", "").strip()
            action = post_data.get("action", "").strip()

            if not target_user_id:
                self._send_json({"error": "대상 사용자 ID가 필요합니다."}, status=HTTPStatus.BAD_REQUEST)
                return

            usage_db = _load_usage_data()
            user_info = usage_db.get(target_user_id, {
                "id": target_user_id,
                "email": post_data.get("email", ""),
                "role": "user",
                "custom_limit": DEFAULT_DAILY_LIMIT,
                "used": 0,
                "is_blocked": False
            })
            target_email = user_info.get("email") or target_user_id

            if action == "set_role":
                new_role = post_data.get("role", "user").strip().lower()
                if new_role not in ROLE_DEFAULTS:
                    self._send_json({"error": "유효하지 않은 권한입니다."}, status=HTTPStatus.BAD_REQUEST)
                    return
                user_info["role"] = new_role
                user_info["is_blocked"] = (new_role == "blocked")
                # 권한별 기본 한도 자동 세팅
                user_info["custom_limit"] = ROLE_DEFAULTS[new_role]
                add_activity_log(
                    user_id=target_user_id,
                    email=target_email,
                    action="ROLE_CHANGE",
                    details=f"관리자({admin_user.get('email')})가 권한을 [{new_role.upper()}]로 변경 (한도: {user_info['custom_limit']}회)",
                    category="admin",
                    ip=client_ip
                )

            elif action == "reset_usage":
                user_info["used"] = 0
                add_activity_log(
                    user_id=target_user_id,
                    email=target_email,
                    action="RESET_USAGE",
                    details=f"관리자({admin_user.get('email')})가 오늘 사용량을 0회로 초기화함",
                    category="admin",
                    ip=client_ip
                )

            elif action == "set_limit":
                new_limit = int(post_data.get("limit", DEFAULT_DAILY_LIMIT))
                user_info["custom_limit"] = max(1, new_limit)
                add_activity_log(
                    user_id=target_user_id,
                    email=target_email,
                    action="LIMIT_CHANGE",
                    details=f"관리자({admin_user.get('email')})가 일일 질문 한도를 {new_limit}회로 조정함",
                    category="admin",
                    ip=client_ip
                )

            elif action == "toggle_block":
                current_blocked = user_info.get("is_blocked", False) or (user_info.get("role") == "blocked")
                user_info["is_blocked"] = not current_blocked
                if user_info["is_blocked"]:
                    user_info["role"] = "blocked"
                else:
                    user_info["role"] = "user"
                    user_info["custom_limit"] = ROLE_DEFAULTS["user"]

                add_activity_log(
                    user_id=target_user_id,
                    email=target_email,
                    action="USER_BLOCK_TOGGLE",
                    details=f"관리자({admin_user.get('email')})가 계정 상태를 [{'차단' if user_info['is_blocked'] else '정상'}]으로 변경함",
                    category="admin",
                    ip=client_ip
                )

            elif action == "change_password":
                if _is_withdrawn_record(user_info):
                    self._send_json({"error": "탈퇴한 회원의 비밀번호는 변경할 수 없습니다."}, status=HTTPStatus.BAD_REQUEST)
                    return

                new_password = str(post_data.get("newPassword", "")).strip()
                confirm_password = str(post_data.get("confirmPassword", "")).strip()
                if len(new_password) < 6:
                    self._send_json({"error": "새 비밀번호는 최소 6자 이상이어야 합니다."}, status=HTTPStatus.BAD_REQUEST)
                    return
                if confirm_password and new_password != confirm_password:
                    self._send_json({"error": "새 비밀번호와 확인 비밀번호가 일치하지 않습니다."}, status=HTTPStatus.BAD_REQUEST)
                    return

                ok, detail_msg = admin_update_user_password(target_user_id, target_email, new_password)
                if not ok:
                    self._send_json({"error": detail_msg}, status=HTTPStatus.BAD_REQUEST)
                    return

                add_activity_log(
                    user_id=target_user_id,
                    email=target_email,
                    action="USER_PASSWORD_CHANGE",
                    details=f"관리자({admin_user.get('email')})가 사용자 비밀번호를 재설정함 ({detail_msg})",
                    category="admin",
                    ip=client_ip
                )
                self._send_json({
                    "success": True,
                    "message": f"'{target_email}' 계정의 비밀번호가 변경되었습니다. ({detail_msg})"
                })
                return
            else:
                self._send_json({"error": "알 수 없는 작업입니다."}, status=HTTPStatus.BAD_REQUEST)
                return

            usage_db[target_user_id] = user_info
            _save_usage_data(usage_db)
            self._send_json({"success": True, "user": user_info})
            return

        if url.path == "/api/chat":
            content_length = int(self.headers.get("Content-Length", 0))
            post_data = self.rfile.read(content_length)

            try:
                data = json.loads(post_data.decode("utf-8"))
                query = data.get("query", "").strip()
            except Exception:
                self._send_json({"error": "잘못된 요청 형식입니다."}, status=HTTPStatus.BAD_REQUEST)
                return

            if not query:
                self._send_json({"error": "검색어 또는 질문을 입력해 주세요."}, status=HTTPStatus.BAD_REQUEST)
                return

            # [인증 검증] 사용자 로그인 토큰 확인
            token = self._extract_token(data)

            if not token:
                self._send_json({
                    "error": "Gemini AI 기술 요약 및 뉴스 검색은 회원가입/로그인 후 이용할 수 있습니다.",
                    "code": "AUTH_REQUIRED"
                }, status=HTTPStatus.UNAUTHORIZED)
                return

            user, err = verify_supabase_user(token)
            if err or not user:
                self._send_json({
                    "error": f"인증 세션이 만료되었거나 올바르지 않습니다 ({err}). 다시 로그인해주세요.",
                    "code": "INVALID_TOKEN"
                }, status=HTTPStatus.UNAUTHORIZED)
                return

            user_id = user["id"]
            user_email = user.get("email", "")

            # [사용량(Quota) 및 차단 여부 검증]
            usage = get_user_usage(user_id, user_email)
            if usage.get("is_blocked"):
                add_activity_log(
                    user_id=user_id,
                    email=user_email,
                    action="BLOCKED_REQUEST",
                    details=f"정지된 계정의 AI 요청 차단 (검색어: '{query}')",
                    category="security",
                    ip=client_ip
                )
                self._send_json({
                    "error": "관리자에 의해 이용이 일시 정지된 계정입니다. 관리자에게 문의하세요.",
                    "code": "USER_BLOCKED"
                }, status=HTTPStatus.FORBIDDEN)
                return

            if usage["remaining"] <= 0:
                add_activity_log(
                    user_id=user_id,
                    email=user_email,
                    action="QUOTA_EXCEEDED",
                    details=f"일일 한도 초과로 AI 질문 거부 (한도: {usage['limit']}회)",
                    category="ai",
                    ip=client_ip
                )
                self._send_json({
                    "error": f"오늘 제공된 Gemini AI 브리핑 질문 횟수({usage['limit']}회)를 모두 소진하셨습니다. 내일 다시 이용해주세요!",
                    "code": "QUOTA_EXCEEDED",
                    "usage": usage
                }, status=HTTPStatus.TOO_MANY_REQUESTS)
                return

            # [동시 중복 실행 방지] 동일 사용자의 중복 요청 또는 연타 방지
            request_key = f"{user_id}:{query}"
            with _active_chat_lock:
                if request_key in _active_chat_requests:
                    self._send_json({
                        "error": "현재 동일한 요청을 분석 중입니다. 잠시만 기다려 주세요.",
                        "code": "REQUEST_IN_PROGRESS"
                    }, status=HTTPStatus.TOO_MANY_REQUESTS)
                    return
                _active_chat_requests.add(request_key)

            try:
                # 1. 뉴스 원문 기사 검색 (8건)
                articles = fetch_news_articles(query, limit=8)

                # 2. 뉴스 원문 및 질의 기반 Gemini AI 요약 생성
                answer_text = generate_gemini_summary(query, articles)

                # 3. 사용자 호출 횟수 1 차감 및 기록
                record_user_request(user_id, user_email, query, client_ip=client_ip)
                updated_usage = get_user_usage(user_id, user_email)

                self._send_json({
                    "answer": answer_text,
                    "articles": articles,
                    "usage": updated_usage
                })
                return
            finally:
                with _active_chat_lock:
                    _active_chat_requests.discard(request_key)

        self.send_error(HTTPStatus.NOT_FOUND, "Not Found")

    def _send_json(self, data, status=HTTPStatus.OK):
        body = json.dumps(data, ensure_ascii=False).encode("utf-8")
        self.send_response(status)
        self.send_header("Content-Type", "application/json; charset=utf-8")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

def run(port=8000):
    global _server_listen_port
    _server_listen_port = int(port)
    _start_daily_report_background_scheduler()
    _start_ops_check_background_scheduler()
    server_address = ("", port)
    httpd = ThreadingHTTPServer(server_address, NewsChatHandler)
    print(f"IT News & Gemini Chatbot 서버 시작: http://localhost:{port}")
    try:
        httpd.serve_forever()
    except KeyboardInterrupt:
        print("\n서버를 종료합니다.")
        httpd.server_close()

if __name__ == "__main__":
    env_port = os.environ.get("PORT")
    if env_port:
        port = int(env_port)
    elif len(sys.argv) > 1:
        port = int(sys.argv[1])
    else:
        port = 8000
    run(port)

