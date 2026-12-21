"""
Rebekko Webapps - FastAPI Server

Single backend entry point for the Rebekko webapps workspace.
At the moment it serves the Attendance module and its related APIs.
"""

from fastapi import Body, FastAPI, File, Form, HTTPException, Request, UploadFile
from fastapi.staticfiles import StaticFiles
from fastapi.responses import FileResponse, HTMLResponse, RedirectResponse, JSONResponse, Response
from fastapi.middleware.cors import CORSMiddleware
import base64
import csv
import hashlib
import hmac
import io
import json
import logging
import os
import re
import secrets
import tempfile
import time
import unicodedata
import zipfile
from decimal import Decimal, InvalidOperation
from html import escape
from pathlib import Path
from urllib.parse import urlencode

import httpx
from dotenv import load_dotenv
from backend import classroom_calendar, lessons

from backend.attendance_normalization.service import normalize_zoom_csv_file
from backend.accounting_app.services import AccountingPredictionService, parse_accounting_amount
from backend.attendance_app.models import ImportBatchCreate
from backend.attendance_app.course_catalog import (
    AttendanceCourseCatalogImportService,
    GoogleCourseCatalogReader,
)
from backend.attendance_app.lesson_enrichment import GoogleLessonSheetReader
from backend.attendance_app.legacy_lesson_topics import parse_legacy_lesson_topics_csv
from backend.attendance_app.services import (
    AttendanceCourseConfigService,
    AttendanceDraftRecalculationService,
    AttendanceLessonIdentityRebuildService,
    AttendanceIdentityAliasService,
    AttendanceImportService,
    AttendanceLessonSplitService,
    AttendanceLessonStateService,
    AttendanceManualPresenceService,
    AttendanceReviewActionService,
    _apply_identity_alias_maps,
    _load_identity_alias_maps,
    _normalize_identity_key,
)
from backend.db.attendance_draft_import_repository import PostgresAttendanceDraftImportRepository
from backend.db.attendance_identity_repository import PostgresAttendanceIdentityRepository
from backend.db.attendance_identity_alias_repository import PostgresAttendanceIdentityAliasRepository
from backend.db.attendance_instructor_repository import PostgresAttendanceInstructorRepository
from backend.db.attendance_draft_mutation_repository import PostgresAttendanceDraftMutationRepository
from backend.db.attendance_draft_query_repository import PostgresAttendanceDraftQueryRepository
from backend.db.attendance_review_action_repository import PostgresAttendanceReviewActionRepository
from backend.db.attendance_course_catalog_repository import PostgresAttendanceCourseCatalogRepository
from backend.db.attendance_lesson_enrichment_repository import PostgresAttendanceLessonEnrichmentRepository
from backend.db.attendance_legacy_topic_repository import PostgresAttendanceLegacyTopicRepository
from backend.db.accounting_repository import PostgresAccountingRepository

# Resolve workspace paths from the backend package location
BACKEND_DIR = os.path.dirname(os.path.abspath(__file__))
WORKSPACE_DIR = os.path.dirname(BACKEND_DIR)

# Load environment variables from the workspace .env file (for local development)
load_dotenv(os.path.join(WORKSPACE_DIR, ".env"))


def _env_bool(name: str, default: bool = False) -> bool:
    value = os.getenv(name)
    if value is None:
        return default
    return value.strip().lower() in {"1", "true", "yes", "on"}


AUTH_ENABLED = _env_bool("AUTH_ENABLED", False)
AUTH_GOOGLE_CLIENT_ID = os.getenv("AUTH_GOOGLE_CLIENT_ID", "").strip()
AUTH_ALLOWED_EMAILS = {
    email.strip().lower()
    for email in os.getenv("AUTH_ALLOWED_EMAILS", "").split(",")
    if email.strip()
}
AUTH_SESSION_SECRET = os.getenv("AUTH_SESSION_SECRET", "").strip()
AUTH_SESSION_COOKIE = os.getenv("AUTH_SESSION_COOKIE", "rebekko_session").strip() or "rebekko_session"
AUTH_SESSION_MAX_AGE_SECONDS = int(os.getenv("AUTH_SESSION_MAX_AGE_SECONDS", "28800"))
AUTH_COOKIE_SECURE = _env_bool("AUTH_COOKIE_SECURE", True)
ATTENDANCE_GOOGLE_SPREADSHEET_ID = os.getenv("ATTENDANCE_GOOGLE_SPREADSHEET_ID", "").strip()
ATTENDANCE_GOOGLE_COURSES_SHEET = os.getenv("ATTENDANCE_GOOGLE_COURSES_SHEET", "Corsi").strip() or "Corsi"
ATTENDANCE_GOOGLE_LESSONS_SHEET = os.getenv("ATTENDANCE_GOOGLE_LESSONS_SHEET", "Lezioni").strip() or "Lezioni"
GOOGLE_SERVICE_ACCOUNT_JSON = os.getenv("GOOGLE_SERVICE_ACCOUNT_JSON", "").strip()
GOOGLE_SERVICE_ACCOUNT_FILE = os.getenv("GOOGLE_SERVICE_ACCOUNT_FILE", "").strip()

PUBLIC_AUTH_PREFIXES = (
    "/login",
    "/logout",
    "/auth/",
    "/health",
    "/assets/",
    "/attendance/static/",
    "/utilities/static/",
    "/favicon.ico",
)

# Initialize FastAPI app
app = FastAPI(
    title="Rebekko Webapps",
    description="Workspace backend per le webapp del progetto Rebekko",
    version="1.0.0"
)

# CORS middleware
app.add_middleware(
    CORSMiddleware,
    allow_origins=["*"],
    allow_credentials=True,
    allow_methods=["*"],
    allow_headers=["*"],
)


def _auth_is_configured() -> bool:
    return bool(AUTH_GOOGLE_CLIENT_ID and AUTH_ALLOWED_EMAILS and AUTH_SESSION_SECRET)


def _auth_missing_config() -> list[str]:
    missing = []
    if not AUTH_GOOGLE_CLIENT_ID:
        missing.append("AUTH_GOOGLE_CLIENT_ID")
    if not AUTH_ALLOWED_EMAILS:
        missing.append("AUTH_ALLOWED_EMAILS")
    if not AUTH_SESSION_SECRET:
        missing.append("AUTH_SESSION_SECRET")
    return missing


def _base64url_encode(raw: bytes) -> str:
    return base64.urlsafe_b64encode(raw).decode("ascii").rstrip("=")


def _base64url_decode(value: str) -> bytes:
    padding = "=" * (-len(value) % 4)
    return base64.urlsafe_b64decode(value + padding)


def _sign_session_payload(payload: dict) -> str:
    body = _base64url_encode(json.dumps(payload, separators=(",", ":"), sort_keys=True).encode("utf-8"))
    signature = hmac.new(AUTH_SESSION_SECRET.encode("utf-8"), body.encode("ascii"), hashlib.sha256).digest()
    return f"{body}.{_base64url_encode(signature)}"


def _read_session_cookie(request: Request) -> dict | None:
    token = request.cookies.get(AUTH_SESSION_COOKIE)
    if not token or "." not in token or not AUTH_SESSION_SECRET:
        return None
    body, signature = token.rsplit(".", 1)
    expected_signature = _base64url_encode(
        hmac.new(AUTH_SESSION_SECRET.encode("utf-8"), body.encode("ascii"), hashlib.sha256).digest()
    )
    if not hmac.compare_digest(signature, expected_signature):
        return None
    try:
        payload = json.loads(_base64url_decode(body).decode("utf-8"))
    except (ValueError, json.JSONDecodeError):
        return None
    expires_at = int(payload.get("exp") or 0)
    email = str(payload.get("email") or "").strip().lower()
    if expires_at <= int(time.time()) or not email:
        return None
    if email not in AUTH_ALLOWED_EMAILS:
        return None
    return payload


def _request_wants_json(request: Request) -> bool:
    accept = request.headers.get("accept", "")
    return request.url.path.startswith("/api/") or "application/json" in accept


def _is_public_path(path: str) -> bool:
    return any(path == prefix.rstrip("/") or path.startswith(prefix) for prefix in PUBLIC_AUTH_PREFIXES)


@app.middleware("http")
async def require_authentication(request: Request, call_next):
    if not AUTH_ENABLED or _is_public_path(request.url.path):
        return await call_next(request)

    if not _auth_is_configured():
        return JSONResponse(
            {"detail": f"Auth enabled but missing config: {', '.join(_auth_missing_config())}"},
            status_code=503,
            headers={"Cache-Control": "no-store, no-cache, must-revalidate"},
        )

    session = _read_session_cookie(request)
    if session is None:
        if _request_wants_json(request):
            return JSONResponse(
                {"detail": "Authentication required."},
                status_code=401,
                headers={"Cache-Control": "no-store, no-cache, must-revalidate"},
            )
        return RedirectResponse(url=f"/login?next={request.url.path}", status_code=303)

    request.state.user = session
    return await call_next(request)

# Attendance module paths
ATTENDANCE_STATIC_DIR = os.path.join(WORKSPACE_DIR, "attendance", "static")
LESSONS_DIR = Path(WORKSPACE_DIR, "lessons")
ATTENDANCE_INDEX_FILE = os.path.join(ATTENDANCE_STATIC_DIR, "index.html")
ATTENDANCE_REVIEW_FILE = os.path.join(ATTENDANCE_STATIC_DIR, "review-normalized.html")
ATTENDANCE_IMPORT_FILE = os.path.join(ATTENDANCE_STATIC_DIR, "import-zoom.html")
ATTENDANCE_DRAFTS_FILE = os.path.join(ATTENDANCE_STATIC_DIR, "draft-imports.html")
ATTENDANCE_ALIASES_FILE = os.path.join(ATTENDANCE_STATIC_DIR, "attendance-aliases.html")
ATTENDANCE_IDENTITIES_FILE = os.path.join(ATTENDANCE_STATIC_DIR, "attendance-identities.html")
ATTENDANCE_SCHOOL_FILE = os.path.join(ATTENDANCE_STATIC_DIR, "attendance-school.html")
ATTENDANCE_COURSES_FILE = os.path.join(ATTENDANCE_STATIC_DIR, "attendance-course-catalog.html")
ATTENDANCE_LESSONS_FILE = os.path.join(ATTENDANCE_STATIC_DIR, "attendance-courses.html")
ATTENDANCE_FOLLOWUPS_FILE = os.path.join(ATTENDANCE_STATIC_DIR, "attendance-followups.html")
ATTENDANCE_MANUAL_PRESENCE_FILE = os.path.join(ATTENDANCE_STATIC_DIR, "manual-presence.html")
ATTENDANCE_INSTRUCTORS_FILE = os.path.join(ATTENDANCE_STATIC_DIR, "attendance-instructors.html")
ATTENDANCE_ADAPTER_DIR = os.path.join(WORKSPACE_DIR, "attendance", "adapter")
UTILITIES_STATIC_DIR = os.path.join(WORKSPACE_DIR, "utilities")
UTILITIES_CLASSROOM_MANAGER_FILE = os.path.join(UTILITIES_STATIC_DIR, "classroom-manager.html")
UTILITIES_SMALLINVOICE_FILE = os.path.join(UTILITIES_STATIC_DIR, "smallinvoice.html")
UTILITIES_PAYMENT_REMINDERS_FILE = os.path.join(UTILITIES_STATIC_DIR, "payment-reminders.html")
UTILITIES_ACCOUNTING_CONSULTANT_FILE = os.path.join(UTILITIES_STATIC_DIR, "accounting-consultant.html")
UTILITIES_LESSON_PLAN_FILE = os.path.join(UTILITIES_STATIC_DIR, "lesson-plan", "index.html")
GLOBAL_ASSETS_DIR = os.path.join(WORKSPACE_DIR, "assets")

SMALLINVOICE_API_BASE_URL = os.getenv("SMALLINVOICE_API_BASE_URL", "https://api.smallinvoice.com/v2").rstrip("/")
SMALLINVOICE_CLIENT_ID = os.getenv("SMALLINVOICE_CLIENT_ID", "").strip()
SMALLINVOICE_CLIENT_SECRET = os.getenv("SMALLINVOICE_CLIENT_SECRET", "").strip()

# Mount current module static files
app.mount("/attendance/static", StaticFiles(directory=ATTENDANCE_STATIC_DIR), name="attendance-static")
app.mount(classroom_calendar.LESSONS_URL + "/static", StaticFiles(directory=LESSONS_DIR / "static"), name="lessons-static")
app.mount("/attendance/manage", StaticFiles(directory=ATTENDANCE_ADAPTER_DIR, html=True), name="attendance-manage")
app.mount("/utilities/static", StaticFiles(directory=UTILITIES_STATIC_DIR), name="utilities-static")
app.mount("/assets", StaticFiles(directory=GLOBAL_ASSETS_DIR), name="global-assets")

_identity_alias_bootstrap_done = False


def _bootstrap_identity_aliases_if_needed() -> None:
    global _identity_alias_bootstrap_done
    if _identity_alias_bootstrap_done:
        return
    service = AttendanceIdentityAliasService(PostgresAttendanceIdentityAliasRepository())
    service.bootstrap_from_legacy_rules()
    _identity_alias_bootstrap_done = True


def render_module_shell(title: str, subtitle: str, body_html: str) -> str:
    return f"""
<!DOCTYPE html>
<html lang="it">
<head>
    <meta charset="UTF-8">
    <meta name="viewport" content="width=device-width, initial-scale=1.0">
    <title>{title}</title>
    <link rel="stylesheet" href="/assets/styles/brand.css">
    <style>
        * {{ box-sizing: border-box; }}
        body {{
            margin: 0;
            font-family: -apple-system, BlinkMacSystemFont, "Segoe UI", Arial, sans-serif;
            background: var(--brand-surface);
            color: #1f2933;
        }}
        .topbar {{
            position: sticky;
            top: 0;
            z-index: 10;
            background: rgba(255,255,255,0.92);
            backdrop-filter: blur(10px);
            border-bottom: 1px solid var(--brand-border);
        }}
        .topbar-inner {{
            max-width: 1120px;
            margin: 0 auto;
            padding: 14px 24px;
            display: flex;
            align-items: center;
            justify-content: space-between;
            gap: 20px;
            flex-wrap: wrap;
        }}
        .brand {{
            display: flex;
            align-items: center;
            gap: 14px;
            text-decoration: none;
            color: inherit;
        }}
        .brand img {{
            height: 42px;
            width: auto;
            display: block;
        }}
        .brand-text {{
            display: flex;
            flex-direction: column;
            gap: 2px;
        }}
        .brand-title {{
            font-size: 14px;
            font-weight: 700;
            letter-spacing: 0.04em;
            text-transform: uppercase;
            color: var(--brand-ink);
        }}
        .brand-subtitle {{
            font-size: 12px;
            color: var(--brand-muted);
        }}
        .nav {{
            display: flex;
            align-items: center;
            gap: 12px;
            flex-wrap: wrap;
        }}
        .nav a {{
            text-decoration: none;
            color: #155e75;
            font-weight: 600;
        }}
        .nav a:hover {{
            text-decoration: underline;
        }}
        .page {{
            max-width: 1120px;
            margin: 0 auto;
            padding: 40px 24px 72px;
        }}
        .hero {{
            background: linear-gradient(135deg, var(--brand-pnl-blue) 0%, var(--brand-pnl-green) 100%);
            color: white;
            border-radius: 18px;
            padding: 36px;
            margin-bottom: 26px;
            box-shadow: 0 14px 30px rgba(22, 50, 79, 0.18);
        }}
        .hero h1 {{
            margin: 0 0 10px;
            font-size: 36px;
        }}
        .hero p {{
            margin: 0;
            font-size: 17px;
            line-height: 1.55;
            max-width: 760px;
            opacity: 0.96;
        }}
        .cards {{
            display: grid;
            grid-template-columns: repeat(auto-fit, minmax(280px, 1fr));
            gap: 20px;
        }}
        .home-section + .home-section {{
            margin-top: 34px;
        }}
        .section-heading {{
            margin: 0 0 14px;
            color: var(--brand-ink);
            font-size: 15px;
            font-weight: 800;
            letter-spacing: 0.06em;
            text-transform: uppercase;
        }}
        .card {{
            background: white;
            border-radius: 16px;
            padding: 24px;
            border: 1px solid var(--brand-border);
            box-shadow: 0 10px 24px rgba(15, 23, 42, 0.06);
        }}
        a.card {{
            text-decoration: none;
            color: inherit;
            transition: transform 0.18s ease, box-shadow 0.18s ease, border-color 0.18s ease;
        }}
        a.card:hover {{
            transform: translateY(-3px);
            border-color: var(--brand-pnl-blue);
            box-shadow: 0 14px 28px rgba(0, 80, 144, 0.14);
        }}
        .card-label {{
            display: inline-block;
            margin-bottom: 10px;
            padding: 6px 10px;
            border-radius: 999px;
            background: var(--brand-pnl-blue-soft);
            color: var(--brand-pnl-blue);
            font-size: 12px;
            font-weight: 700;
            letter-spacing: 0.04em;
            text-transform: uppercase;
        }}
        .card h2 {{
            margin: 0 0 10px;
            font-size: 28px;
        }}
        .card p {{
            margin: 0;
            line-height: 1.6;
            color: var(--brand-muted);
        }}
        .entity-card {{
            position: relative;
            overflow: hidden;
            min-height: 220px;
            display: flex;
            flex-direction: column;
            justify-content: flex-end;
        }}
        .entity-card::after {{
            content: "";
            position: absolute;
            width: 150px;
            height: 150px;
            right: -52px;
            top: -58px;
            border-radius: 50%;
            background: var(--entity-soft, var(--brand-pnl-blue-soft));
            z-index: 0;
        }}
        .entity-card > * {{ position: relative; z-index: 1; }}
        .entity-icon {{
            width: 52px;
            height: 52px;
            margin-bottom: 22px;
            border-radius: 15px;
            display: grid;
            place-items: center;
            background: var(--entity-soft, var(--brand-pnl-blue-soft));
            color: var(--entity-color, var(--brand-pnl-blue));
        }}
        .entity-icon svg {{ width: 29px; height: 29px; stroke: currentColor; }}
        .entity-card.courses {{ --entity-color: #075985; --entity-soft: #e0f2fe; }}
        .entity-card.lessons {{ --entity-color: #166534; --entity-soft: #dcfce7; }}
        .entity-card.students {{ --entity-color: #7c3aed; --entity-soft: #ede9fe; }}
        .module-cards .card {{ padding: 20px 24px; }}
        .module-cards .card h2 {{ font-size: 24px; }}
        .placeholder-note {{
            margin-top: 14px;
            padding: 12px 14px;
            background: var(--brand-pnl-green-soft);
            color: var(--brand-green-dark, #0f5132);
            border-radius: 10px;
            font-size: 14px;
            font-weight: 600;
        }}
    </style>
</head>
<body>
    <header class="topbar">
        <div class="topbar-inner">
            <a class="brand" href="/">
                <img src="/assets/brand/logo_pnl_evolution.png" alt="PNL Evolution">
                <div class="brand-text">
                    <span class="brand-title">Rebekko Webapps</span>
                    <span class="brand-subtitle">PNL Evolution</span>
                </div>
            </a>
            <nav class="nav" aria-label="Workspace navigation">
                <a href="/">Home</a>
                <a href="/attendance">Attendance</a>
            </nav>
        </div>
    </header>
    <main class="page">
        <section class="hero">
            <h1>{title}</h1>
            <p>{subtitle}</p>
        </section>
        {body_html}
    </main>
</body>
</html>
    """


def render_login_page(error: str = "", next_url: str = "/") -> str:
    config_missing = _auth_missing_config()
    config_note = ""
    google_button = ""
    if config_missing:
        config_note = f"""
            <div class="login-error">
                Configurazione auth incompleta: {", ".join(config_missing)}.
                Con AUTH_ENABLED=false questa pagina puo' esistere, ma il login non e' operativo.
            </div>
        """
    else:
        google_button = f"""
            <div id="g_id_onload"
                data-client_id="{AUTH_GOOGLE_CLIENT_ID}"
                data-callback="handleGoogleCredential"
                data-auto_prompt="false"></div>
            <div class="g_id_signin"
                data-type="standard"
                data-size="large"
                data-theme="outline"
                data-text="signin_with"
                data-shape="pill"
                data-logo_alignment="left"></div>
        """
    error_html = f'<div class="login-error">{error}</div>' if error else ""
    return f"""
<!DOCTYPE html>
<html lang="it">
<head>
    <meta charset="UTF-8">
    <meta name="viewport" content="width=device-width, initial-scale=1.0">
    <title>Login - Rebekko Webapps</title>
    <link rel="stylesheet" href="/assets/styles/brand.css">
    <script src="https://accounts.google.com/gsi/client" async defer></script>
    <style>
        * {{ box-sizing: border-box; }}
        body {{
            margin: 0;
            min-height: 100vh;
            display: grid;
            place-items: center;
            padding: 24px;
            font-family: -apple-system, BlinkMacSystemFont, "Segoe UI", Arial, sans-serif;
            background: var(--brand-surface);
            color: var(--brand-ink);
        }}
        .login-card {{
            width: min(520px, 100%);
            background: #fff;
            border: 1px solid var(--brand-border);
            border-radius: 22px;
            box-shadow: 0 18px 40px rgba(15, 23, 42, 0.12);
            overflow: hidden;
        }}
        .login-hero {{
            padding: 28px;
            background: linear-gradient(135deg, var(--brand-pnl-blue) 0%, var(--brand-pnl-green) 100%);
            color: #fff;
        }}
        .login-brand {{ display: flex; align-items: center; gap: 14px; margin-bottom: 22px; }}
        .login-brand img {{ height: 46px; width: auto; background: rgba(255,255,255,0.95); border-radius: 10px; padding: 4px; }}
        .login-brand-title {{ font-size: 14px; font-weight: 800; text-transform: uppercase; letter-spacing: 0.05em; }}
        h1 {{ margin: 0 0 8px; font-size: 34px; }}
        p {{ margin: 0; line-height: 1.55; opacity: 0.95; }}
        .login-body {{ padding: 26px 28px 30px; display: flex; flex-direction: column; gap: 18px; }}
        .login-error {{
            padding: 12px 14px;
            border-radius: 12px;
            background: #fde7ec;
            color: #b42318;
            font-weight: 700;
            font-size: 14px;
            line-height: 1.45;
        }}
        .login-note {{ color: var(--brand-muted); font-size: 14px; line-height: 1.5; }}
    </style>
</head>
<body>
    <main class="login-card">
        <section class="login-hero">
            <div class="login-brand">
                <img src="/assets/brand/logo_pnl_evolution.png" alt="PNL Evolution">
                <div class="login-brand-title">Rebekko Webapps</div>
            </div>
            <h1>Accesso</h1>
            <p>Accedi con Google usando un account autorizzato dalla scuola.</p>
        </section>
        <section class="login-body">
            {error_html}
            {config_note}
            {google_button}
            <div id="loginResult" class="login-note">L'accesso e' limitato agli account esplicitamente autorizzati.</div>
        </section>
    </main>
    <script>
        const NEXT_URL = {json.dumps(next_url if next_url.startswith("/") else "/")};
        async function handleGoogleCredential(response) {{
            const result = document.getElementById('loginResult');
            result.textContent = 'Verifica accesso in corso...';
            try {{
                const apiResponse = await fetch('/auth/google', {{
                    method: 'POST',
                    headers: {{ 'Content-Type': 'application/json' }},
                    body: JSON.stringify({{ credential: response.credential }})
                }});
                const payload = await apiResponse.json();
                if (!apiResponse.ok) {{
                    throw new Error(payload.detail || 'Accesso non riuscito.');
                }}
                const importFragment = NEXT_URL.split('?')[0] === '/utilities/esposizione'
                    && window.location.hash.startsWith('#esposizione=') ? window.location.hash : '';
                window.location.href = (NEXT_URL || '/') + importFragment;
            }} catch (error) {{
                result.innerHTML = '<span style="color:#b42318;font-weight:800;">' + error.message + '</span>';
            }}
        }}
    </script>
</body>
</html>
    """


@app.get("/login")
async def login_page(request: Request):
    session = _read_session_cookie(request) if _auth_is_configured() else None
    next_url = request.query_params.get("next") or "/"
    if session and AUTH_ENABLED:
        return RedirectResponse(url=next_url if next_url.startswith("/") else "/", status_code=303)
    return HTMLResponse(
        render_login_page(next_url=next_url),
        headers={"Cache-Control": "no-store, no-cache, must-revalidate"},
    )


@app.post("/auth/google")
async def auth_google(payload: dict):
    if not _auth_is_configured():
        raise HTTPException(status_code=503, detail=f"Auth non configurata: {', '.join(_auth_missing_config())}")
    credential = str(payload.get("credential") or "").strip()
    if not credential:
        raise HTTPException(status_code=400, detail="Credential Google mancante.")

    async with httpx.AsyncClient(timeout=10) as client:
        response = await client.get(
            "https://oauth2.googleapis.com/tokeninfo",
            params={"id_token": credential},
        )
    if response.status_code != 200:
        raise HTTPException(status_code=401, detail="Token Google non valido.")

    token_info = response.json()
    audience = str(token_info.get("aud") or "")
    email = str(token_info.get("email") or "").strip().lower()
    email_verified = str(token_info.get("email_verified") or "").lower() == "true"
    if audience != AUTH_GOOGLE_CLIENT_ID:
        raise HTTPException(status_code=401, detail="Token Google emesso per un client diverso.")
    if not email or not email_verified:
        raise HTTPException(status_code=401, detail="Email Google non verificata.")
    if email not in AUTH_ALLOWED_EMAILS:
        raise HTTPException(status_code=403, detail="Email non autorizzata per Rebekko.")

    now = int(time.time())
    session_payload = {
        "email": email,
        "name": token_info.get("name") or email,
        "iat": now,
        "exp": now + AUTH_SESSION_MAX_AGE_SECONDS,
        "nonce": secrets.token_urlsafe(12),
    }
    token = _sign_session_payload(session_payload)
    response_payload = JSONResponse(
        {"ok": True, "email": email, "name": session_payload["name"]},
        headers={"Cache-Control": "no-store, no-cache, must-revalidate"},
    )
    response_payload.set_cookie(
        AUTH_SESSION_COOKIE,
        token,
        max_age=AUTH_SESSION_MAX_AGE_SECONDS,
        httponly=True,
        secure=AUTH_COOKIE_SECURE,
        samesite="lax",
        path="/",
    )
    return response_payload


@app.get("/auth/whoami")
async def auth_whoami(request: Request):
    session = _read_session_cookie(request) if _auth_is_configured() else None
    return JSONResponse(
        {
            "auth_enabled": AUTH_ENABLED,
            "configured": _auth_is_configured(),
            "email": session.get("email") if session else None,
            "name": session.get("name") if session else None,
        },
        headers={"Cache-Control": "no-store, no-cache, must-revalidate"},
    )


@app.get("/logout")
async def logout():
    response = RedirectResponse(url="/login", status_code=303)
    response.delete_cookie(AUTH_SESSION_COOKIE, path="/")
    return response


@app.get("/")
async def workspace_home():
    body_html = """
        <section class="home-section" aria-labelledby="entities-heading">
            <h2 id="entities-heading" class="section-heading">Entità</h2>
            <div class="cards">
                <a class="card entity-card courses" href="/attendance/courses">
                    <span class="entity-icon" aria-hidden="true">
                        <svg viewBox="0 0 24 24" fill="none" stroke-width="1.8" stroke-linecap="round" stroke-linejoin="round">
                            <path d="M4 19.5A2.5 2.5 0 0 1 6.5 17H20"/><path d="M6.5 2H20v20H6.5A2.5 2.5 0 0 1 4 19.5v-15A2.5 2.5 0 0 1 6.5 2Z"/><path d="M8 7h8"/><path d="M8 11h6"/>
                        </svg>
                    </span>
                    <h2>Corsi</h2>
                    <p>Consulta corsi, edizioni e identificatori operativi; importa il catalogo da Google su richiesta.</p>
                </a>
                <a class="card entity-card lessons" href="/attendance/lessons">
                    <span class="entity-icon" aria-hidden="true">
                        <svg viewBox="0 0 24 24" fill="none" stroke-width="1.8" stroke-linecap="round" stroke-linejoin="round">
                            <rect x="3" y="5" width="18" height="16" rx="2"/><path d="M16 3v4M8 3v4M3 10h18"/><path d="m9.5 15 1.7 1.7 3.7-3.7"/>
                        </svg>
                    </span>
                    <h2>Lezioni</h2>
                    <p>Colpo d'occhio sulle lezioni official già ricevute e sul nome corso osservato nelle presenze.</p>
                </a>
                <a class="card entity-card students" href="/attendance/identities">
                    <span class="entity-icon" aria-hidden="true">
                        <svg viewBox="0 0 24 24" fill="none" stroke-width="1.8" stroke-linecap="round" stroke-linejoin="round">
                            <path d="M16 21v-2a4 4 0 0 0-4-4H6a4 4 0 0 0-4 4v2"/><circle cx="9" cy="7" r="4"/><path d="M22 21v-2a4 4 0 0 0-3-3.87M16 3.13a4 4 0 0 1 0 7.75"/>
                        </svg>
                    </span>
                    <h2>Studenti</h2>
                    <p>Registro tecnico degli studenti già incontrati nei dati attendance, utile per alias e futuri insiemi didattici.</p>
                </a>
            </div>
        </section>
        <section class="home-section" aria-labelledby="modules-heading">
            <h2 id="modules-heading" class="section-heading">Aree operative</h2>
            <div class="cards module-cards">
                <a class="card" href="/attendance">
                    <span class="card-label">Disponibile</span>
                    <h2>Attendance</h2>
                    <p>Caricamento e analisi presenze su dati trackcc-like, con filtri, statistiche ed export.</p>
                </a>
                <a class="card" href="/utilities">
                    <span class="card-label">Disponibile</span>
                    <h2>Utilities</h2>
                    <p>Strumenti operativi di supporto, a partire dalla gestione Google Classroom e calendari.</p>
                </a>
            </div>
        </section>
    """
    return HTMLResponse(
        render_module_shell(
            "Rebekko Webapps",
            "Workspace applicativo per i servizi interni Rebekko: entità centrali e aree operative in un unico punto.",
            body_html
        ),
        headers={"Cache-Control": "no-store, no-cache, must-revalidate"}
    )


@app.get("/utilities")
@app.get("/utilities/")
async def utilities_home():
    body_html = """
        <section>
            <div class="cards">
                <a class="card" href="/utilities/classroom-manager">
                    <span class="card-label">Google</span>
                    <h2>Classroom Manager</h2>
                    <p>Gestione corsi Google Classroom, calendari, eventi condivisi ed export operativi.</p>
                </a>
                <a class="card" href="/utilities/smallinvoice">
                    <span class="card-label">Finance</span>
                    <h2>Smallinvoice</h2>
                    <p>Ricerca rapida clienti Smallinvoice per nome, senza esporre credenziali API nel browser.</p>
                </a>
                <a class="card" href="/utilities/lesson-plan">
                    <span class="card-label">Didattica</span>
                    <h2>Lesson Plan</h2>
                    <p>Creazione, organizzazione, salvataggio e stampa dei piani di lezione.</p>
                </a>
            </div>
        </section>
    """
    return HTMLResponse(
        render_module_shell(
            "Utilities",
            "Strumenti operativi separati dai moduli principali, integrati nel workspace Rebekko.",
            body_html
        ),
        headers={"Cache-Control": "no-store, no-cache, must-revalidate"}
    )


@app.get("/utilities/internal-tools", include_in_schema=False)
@app.get("/utilities/internal-tools/", include_in_schema=False)
async def utilities_internal_tools():
    body_html = """
        <section>
            <div class="cards">
                <a class="card" href="/utilities/internal-tools/lessons">
                    <h2>Lessons</h2>
                    <p>Programmazione delle lezioni, calendari e materiali Classroom.</p>
                </a>
                <a class="card" href="/utilities/internal-tools/classroom-sheet">
                    <h2>Foglio lezioni Classroom</h2>
                    <p>Consulta lezioni, corsi e pubblicazioni registrate nel foglio Google.</p>
                </a>
                <a class="card" href="/utilities/accounting-consultant">
                    <span class="card-label">Contabilita'</span>
                    <h2>Consulente contabile</h2>
                    <p>Predizione dei conti, revisione dei movimenti bancari ed export per Banana.</p>
                </a>
                <a class="card" href="/utilities/payment-reminders">
                    <span class="card-label">Incassi</span>
                    <h2>Controllo richiami</h2>
                    <p>Verifica pagamenti e richiami incrociando i dati bancari con Smallinvoice.</p>
                </a>
                <a class="card" href="/utilities/esposizione">
                    <span class="card-label">Previsioni</span>
                    <h2>Esposizione</h2>
                    <p>Leggi le fatture ricorrenti dalla pagina Smallinvoice e controlla le prossime emissioni.</p>
                </a>
            </div>
        </section>
    """
    return HTMLResponse(
        render_module_shell(
            "Strumenti interni",
            "Accesso rapido agli strumenti amministrativi interni.",
            body_html,
        ),
        headers={"Cache-Control": "no-store, no-cache, must-revalidate"},
    )


app.include_router(lessons.router)


@app.get(classroom_calendar.LESSONS_URL, include_in_schema=False)
def utilities_lessons(request: Request, google_setup: str = ""):
    token = lessons.form_token(request)
    if not google_setup and lessons.connect_on_entry(request):
        return classroom_calendar.start_oauth(request, lessons=True)
    picker_key = os.getenv("REBEKKO_CLASSROOM_PICKER_API_KEY", "").strip()
    picker_client = os.getenv("REBEKKO_CLASSROOM_OAUTH_CLIENT_ID", "").strip()
    picker_project = os.getenv("REBEKKO_CLASSROOM_PICKER_PROJECT_NUMBER", "").strip() or picker_client.partition("-")[0]
    body = (LESSONS_DIR / "index.html").read_text(encoding="utf-8")
    for name, value in {
        "LESSONS_TOKEN": token, "PICKER_KEY": picker_key, "PICKER_CLIENT": picker_client, "PICKER_PROJECT": picker_project,
        "PICKER_LOGIN_HINT": classroom_calendar.require_user(request),
    }.items():
        body = body.replace("{{" + name + "}}", escape(value))
    return HTMLResponse(
        render_module_shell("Lessons", "Programmazione delle lezioni e pubblicazione su Google.", body),
        headers={"Cache-Control": "no-store", "X-Robots-Tag": "noindex",
                 "Referrer-Policy": "strict-origin-when-cross-origin"},
    )


@app.get("/utilities/internal-tools/classroom-sheet", include_in_schema=False)
def utilities_classroom_sheet(sheet: str = "lessons"):
    sheets = {
        "lessons": ATTENDANCE_GOOGLE_LESSONS_SHEET,
        "courses": ATTENDANCE_GOOGLE_COURSES_SHEET,
        "targets": "LessonTargets",
        "quiz": "Quiz",
    }
    if sheet not in sheets:
        raise HTTPException(status_code=404, detail="Foglio non disponibile.")

    reader = GoogleCourseCatalogReader(
        spreadsheet_id=ATTENDANCE_GOOGLE_SPREADSHEET_ID,
        sheet_name=sheets[sheet],
        service_account_json=GOOGLE_SERVICE_ACCOUNT_JSON,
        service_account_file=GOOGLE_SERVICE_ACCOUNT_FILE,
    )
    links = " ".join(
        f'<a href="?sheet={key}"' + (' aria-current="page"' if key == sheet else "")
        + f'>{escape(name)}</a>'
        for key, name in sheets.items()
    )
    status_code = 200
    try:
        rows = reader.read_values()
    except Exception as exc:
        logging.getLogger(__name__).warning("Classroom sheet %s read failed (%s)", sheet, type(exc).__name__)
        content = "<p role=\"alert\">Impossibile leggere il foglio Google. Verifica la configurazione e l’accesso al foglio.</p>"
        status_code = 502
    else:
        if not rows:
            content = "<p>Il foglio è vuoto.</p>"
        else:
            width = max(map(len, rows))
            headers = "".join(f'<th scope="col">{escape(str(value))}</th>' for value in rows[0])
            headers += '<th scope="col"></th>' * (width - len(rows[0]))
            body_rows = []
            for number, row in enumerate(rows[1:], start=2):
                cells = "".join(f"<td>{escape(str(value))}</td>" for value in row)
                cells += "<td></td>" * (width - len(row))
                body_rows.append(f'<tr><th scope="row">{number}</th>{cells}</tr>')
            content = (
                f"<p>{len(body_rows)} righe</p>"
                '<div class="sheet-table" tabindex="0" role="region" aria-label="Dati del foglio">'
                f'<table><thead><tr><th scope="col">Riga</th>{headers}</tr></thead>'
                f'<tbody>{"".join(body_rows)}</tbody></table></div>'
            )

    body_html = f"""
        <style>
            .sheet-nav {{ margin: 16px 0; }}
            .sheet-nav [aria-current] {{ text-decoration: underline; }}
            .sheet-table {{ overflow: auto; max-height: 65vh; border: 1px solid var(--brand-border); }}
            .sheet-table table {{ border-collapse: separate; border-spacing: 0; background: white; min-width: 100%; }}
            .sheet-table th, .sheet-table td {{
                padding: 8px 12px; border-bottom: 1px solid var(--brand-border); text-align: left;
            }}
            .sheet-table thead th {{ position: sticky; top: 0; background: var(--brand-surface); }}
            .sheet-table td {{ min-width: 85px; max-width: 360px; overflow-wrap: anywhere; white-space: pre-wrap; }}
        </style>
        <a href="/utilities/internal-tools">Torna agli strumenti interni</a>
        <nav class="nav sheet-nav" aria-label="Fogli Google">{links}</nav>
        <p><a href="{classroom_calendar.EVENT_URL}">Crea evento Google Calendar</a></p>
        <section aria-label="{escape(sheets[sheet])}">{content}</section>
    """
    return HTMLResponse(
        render_module_shell("Foglio lezioni Classroom", "Consultazione in sola lettura.", body_html),
        status_code=status_code,
        headers={"Cache-Control": "no-store", "X-Robots-Tag": "noindex"},
    )


@app.get(classroom_calendar.EVENT_URL, include_in_schema=False)
def utilities_classroom_calendar(request: Request, calendar_id: str = "", event_id: str = ""):
    classroom_calendar.require_user(request)
    if event_id:
        values = {"calendar_id": calendar_id, "lookup_id": event_id}
        try:
            event = classroom_calendar.load_event(request, calendar_id, event_id.strip())
            values.update(classroom_calendar.event_fields(event))
        except HTTPException as exc:
            return _render_classroom_calendar(
                request, values, f'<p role="alert">{escape(str(exc.detail))}</p>', exc.status_code,
            )
        return _render_classroom_calendar(request, values)
    return _render_classroom_calendar(request)


@app.get(classroom_calendar.SHEET_URL + "/oauth/start", include_in_schema=False)
def utilities_classroom_calendar_oauth_start(
    request: Request, classroom: bool = False, calendar_id: str = "", event_id: str = "",
):
    return classroom_calendar.start_oauth(
        request, classroom=classroom, calendar_id=calendar_id, event_id=event_id,
    )


@app.get(classroom_calendar.SHEET_URL + "/oauth/callback", include_in_schema=False)
def utilities_classroom_calendar_oauth_callback(request: Request, code: str = "", state: str = ""):
    return classroom_calendar.finish_oauth(request, code, state)


@app.post(classroom_calendar.EVENT_URL, include_in_schema=False)
def utilities_classroom_calendar_create(
    request: Request,
    calendar_id: str = Form(""),
    title: str = Form(""),
    description: str = Form(""),
    date: str = Form(""),
    start_time: str = Form(""),
    end_time: str = Form(""),
    form_token: str = Form(""),
    event_id: str = Form(""),
    etag: str = Form(""),
):
    classroom_calendar.require_user(request)
    values = dict(calendar_id=calendar_id, title=title, description=description,
                  date=date, start_time=start_time, end_time=end_time, event_id=event_id, etag=etag)
    try:
        event = classroom_calendar.save_event(request, **values, form_token=form_token)
    except HTTPException as exc:
        return _render_classroom_calendar(
            request, values, f'<p role="alert">{escape(str(exc.detail))}</p>', exc.status_code,
        )
    link = event.get("htmlLink", "")
    action = "aggiornato" if event_id else "creato"
    result = f'<p role="status">Evento {action} · ID <code>{escape(event["id"])}</code></p>'
    if link.startswith("https://www.google.com/calendar/event?"):
        result += f'<p><a href="{escape(link)}">Apri in Google Calendar</a></p>'
    edit_url = classroom_calendar.EVENT_URL + "?" + urlencode(
        {"calendar_id": calendar_id, "event_id": event["id"]}
    )
    result += f'<p><a href="{escape(edit_url)}">Modifica questo evento</a></p>'
    return _render_classroom_calendar(request, {"calendar_id": calendar_id}, notice=result)


@app.post(classroom_calendar.EVENT_URL + "/publish", include_in_schema=False)
def utilities_classroom_calendar_publish(
    request: Request,
    calendar_id: str = Form(...),
    event_id: str = Form(...),
    course_id: str = Form(""),
    manual_course_id: str = Form(""),
    drive_file_id: str = Form(""),
    drive_file_name: str = Form(""),
    form_token: str = Form(""),
):
    classroom_calendar.require_user(request)
    course_id = manual_course_id.strip() or course_id.strip()
    values = {
        "calendar_id": calendar_id, "lookup_id": event_id, "course_id": course_id,
        "drive_file_id": drive_file_id, "drive_file_name": drive_file_name,
    }
    try:
        event = classroom_calendar.load_event(request, calendar_id, event_id)
        values.update(classroom_calendar.event_fields(event))
        material, created = classroom_calendar.publish_material(request, event, course_id, form_token, drive_file_id)
    except HTTPException as exc:
        error = f'<p role="alert">{escape(str(exc.detail))}</p>'
        if "event_id" in values:
            return _render_classroom_calendar(request, values, status=exc.status_code, publish_notice=error)
        return _render_classroom_calendar(request, values, notice=error, status=exc.status_code)
    status = "Materiale pubblicato" if created else "Materiale già presente nell’argomento"
    result = (
        f'<p role="status">{status} nel corso <code>{escape(course_id)}</code>'
        f' · ID materiale <code>{escape(material["id"])}</code></p>'
    )
    link = material.get("alternateLink", "")
    if link.startswith("https://classroom.google.com/"):
        result += f'<p><a href="{escape(link)}">Apri il materiale in Google Classroom</a></p>'
    return _render_classroom_calendar(request, values, publish_notice=result)


def _render_classroom_calendar(
    request: Request, values: dict[str, str] | None = None, notice: str = "", status: int = 200,
    *, publish_notice: str = "",
) -> HTMLResponse:
    session = classroom_calendar.calendar_session(request)
    connected = session is not None
    reader = GoogleCourseCatalogReader(
        spreadsheet_id=ATTENDANCE_GOOGLE_SPREADSHEET_ID,
        sheet_name=ATTENDANCE_GOOGLE_COURSES_SHEET,
        service_account_json=GOOGLE_SERVICE_ACCOUNT_JSON,
        service_account_file=GOOGLE_SERVICE_ACCOUNT_FILE,
    )
    fields = values or {}
    calendar_options = {}
    course_options = {}
    matching_courses = set()
    try:
        header, *courses = reader.read_values()
        headers = [str(value).strip().lower() for value in header]
        key_index, calendar_index = headers.index("target_key"), headers.index("calendar_id")
        course_index = headers.index("classroom_course_id") if "classroom_course_id" in headers else None
        name_index = headers.index("folder") if "folder" in headers else None
        for course in courses:
            if key_index >= len(course):
                continue
            key = str(course[key_index]).strip()
            if not key:
                continue
            calendar = str(course[calendar_index]).strip() if calendar_index < len(course) else ""
            if calendar:
                if values is None and key.casefold() == "rosso":
                    fields["calendar_id"] = calendar
                name = str(course[name_index]).strip() if name_index is not None and name_index < len(course) else ""
                label = f"{name} ({key})" if name and name.casefold() != key.casefold() else key
                calendar_options.setdefault(calendar, label)
            if course_index is not None and course_index < len(course):
                course_id = str(course[course_index]).strip()
                if course_id:
                    course_options[course_id] = key
                    if calendar and calendar == fields.get("calendar_id", "").strip():
                        matching_courses.add(course_id)
    except Exception as exc:
        logging.getLogger(__name__).warning("Calendar course list unavailable (%s)", type(exc).__name__)
    oauth_url = classroom_calendar.SHEET_URL + "/oauth/start"
    editing = bool(fields.get("event_id"))
    event_label = "Salva modifiche" if editing else "Crea evento"
    calendar_id = fields.get("calendar_id", "").strip()
    calendar_value = escape(calendar_id)
    if calendar_options:
        if calendar_id and calendar_id not in calendar_options:
            calendar_options[calendar_id] = "Calendario dell’evento"
        choices = "".join(
            f'<option value="{escape(identifier)}" {"selected" if identifier == calendar_id else ""}>'
            f'{escape(label)}</option>'
            for identifier, label in sorted(calendar_options.items(), key=lambda option: option[1].casefold())
        )
        calendar_picker = f"""
            <select name="calendar_id" required>
                <option value="">Scegli il corso</option>
                {choices}
            </select>
        """
    else:
        calendar_picker = f"""
            <input name="calendar_id" required value="{calendar_value}">
            <small>Elenco corsi non disponibile. Puoi inserire l’ID del calendario.</small>
        """
    event_calendar_field = calendar_picker
    if editing:
        label = escape(calendar_options.get(calendar_id, "Calendario dell’evento"))
        event_calendar_field = f'<input type="hidden" name="calendar_id" value="{calendar_value}"><span>{label}</span>'
    publish_form = ""
    if editing and session:
        if session.can_publish:
            default_course = next(iter(matching_courses)) if len(matching_courses) == 1 else ""
            course_id = fields.get("course_id", default_course)
            choices = "".join(
                f'<option value="{escape(identifier)}" {"selected" if identifier == course_id else ""}>'
                f'{escape(label)} · {escape(identifier)}</option>'
                for identifier, label in course_options.items()
            )
            picker_key = os.getenv("REBEKKO_CLASSROOM_PICKER_API_KEY", "").strip()
            picker_client = os.getenv("REBEKKO_CLASSROOM_OAUTH_CLIENT_ID", "").strip()
            # Google-issued web client IDs start with the Cloud project number.
            picker_project = os.getenv("REBEKKO_CLASSROOM_PICKER_PROJECT_NUMBER", "").strip()
            if not picker_project:
                picker_project = picker_client.partition("-")[0]
            if picker_key and picker_client and picker_project.isdigit():
                drive_picker = f"""
                    <div id="classroom-drive-picker" data-api-key="{escape(picker_key)}"
                         data-client-id="{escape(picker_client)}" data-project-number="{escape(picker_project)}">
                        <input type="hidden" name="drive_file_id" value="{escape(fields.get('drive_file_id', ''))}">
                        <input type="hidden" name="drive_file_name" value="{escape(fields.get('drive_file_name', ''))}">
                        <button type="button" data-open disabled>Scegli da Google Drive</button>
                        <button type="button" data-remove hidden>Rimuovi allegato</button>
                        <p data-selected aria-live="polite"></p>
                        <p data-status role="status"></p>
                        <small>Il file viene incluso in una nuova pubblicazione se quella esistente ha allegati diversi.</small>
                    </div>
                    <script src="https://apis.google.com/js/api.js" defer></script>
                    <script src="https://accounts.google.com/gsi/client" defer></script>
                    <script src="/utilities/static/classroom-drive-picker.js?v=2" defer></script>
                """
            else:
                drive_picker = "<p>Google Picker richiede la configurazione della chiave API sul server.</p>"
            publish_form = f"""
                <form class="calendar-form" method="post" action="{classroom_calendar.EVENT_URL}/publish#classroom-publication">
                    <input type="hidden" name="form_token" value="{escape(session.form_token)}">
                    <input type="hidden" name="calendar_id" value="{calendar_value}">
                    <input type="hidden" name="event_id" value="{escape(fields['event_id'])}">
                    <label>Corso Classroom
                        <select name="course_id">
                            <option value="">Scegli il corso</option>
                            {choices}
                        </select>
                    </label>
                    <label>ID corso manuale
                        <input name="manual_course_id" inputmode="numeric" pattern="[0-9]+"
                               value="{escape(course_id if course_id not in course_options else '')}">
                        <small>Se compilato, viene usato questo ID.</small>
                    </label>
                    {drive_picker}
                    <button type="submit">Pubblica materiale</button>
                </form>
            """
        else:
            classroom_oauth_url = oauth_url + "?" + urlencode({
                "classroom": "true", "calendar_id": fields["calendar_id"], "event_id": fields["event_id"],
            })
            publish_form = f'<p><a href="{escape(classroom_oauth_url)}">Autorizza Google Classroom</a></p>'
        publish_form = f"""
            <section id="classroom-publication">
                <h2>Pubblica materiale</h2>
                <p>Usa titolo e descrizione salvati in Calendar. Il titolo diventa anche il nome dell’argomento.</p>
                {publish_notice}
                {publish_form}
            </section>
        """
    form = f"""
        <style>
            .calendar-form {{ display: grid; gap: 12px; max-width: 660px; }}
            .calendar-form label {{ display: grid; gap: 4px; }}
            .calendar-form input, .calendar-form textarea, .calendar-form select {{ font: inherit; padding: 8px; }}
            .calendar-form button {{ justify-self: start; padding: 8px 16px; font: inherit; }}
            .calendar-hours {{ display: flex; gap: 12px; flex-wrap: wrap; }}
        </style>
        <p><a href="{classroom_calendar.SHEET_URL}">Torna al foglio lezioni Classroom</a></p>
        {notice}
        <p><a href="{oauth_url}">{"Cambia account Google" if connected else "Collega Google Calendar"}</a></p>
        <details {"open" if fields.get("lookup_id") and not editing else ""}>
            <summary>Carica un evento esistente</summary>
            <form class="calendar-form" method="get" action="{classroom_calendar.EVENT_URL}">
                <label>Calendario {calendar_picker}</label>
                <label>ID evento <input name="event_id" required
                                        value="{escape(fields.get('lookup_id', fields.get('event_id', '')))}"></label>
                <button type="submit" {"" if connected else "disabled"}>Carica evento</button>
            </form>
        </details>
        <h2>{"Modifica evento" if editing else "Nuovo evento"}</h2>
        <form class="calendar-form" method="post" action="{classroom_calendar.EVENT_URL}">
            <input type="hidden" name="form_token" value="{escape(session.form_token) if session else ''}">
            <input type="hidden" name="event_id" value="{escape(fields.get('event_id', ''))}">
            <input type="hidden" name="etag" value="{escape(fields.get('etag', ''))}">
            <label>Calendario {event_calendar_field}</label>
            <label>Titolo <input name="title" required value="{escape(fields.get('title', ''))}"></label>
            <label>Descrizione <textarea name="description" rows="3">{escape(fields.get('description', ''))}</textarea></label>
            <div class="calendar-hours">
                <label>Data <input name="date" type="date" required value="{escape(fields.get('date', ''))}"></label>
                <label>Inizio <input name="start_time" type="time" required value="{escape(fields.get('start_time', ''))}"></label>
                <label>Fine <input name="end_time" type="time" required value="{escape(fields.get('end_time', ''))}"></label>
            </div>
            <button type="submit" {"" if connected else "disabled"}>{event_label}</button>
            {f'<a href="{classroom_calendar.EVENT_URL}">Nuovo evento</a>' if editing else ''}
        </form>
        {publish_form}
    """
    return HTMLResponse(
        render_module_shell("Crea evento Google Calendar", "Orari in Europe/Zurich.", form),
        status_code=status,
        headers={
            "Cache-Control": "no-store", "X-Robots-Tag": "noindex",
            "Referrer-Policy": "strict-origin-when-cross-origin",
        },
    )


@app.get("/utilities/esposizione", include_in_schema=False)
@app.get("/utilities/esposizione/", include_in_schema=False)
async def utilities_esposizione():
    return FileResponse(
        os.path.join(UTILITIES_STATIC_DIR, "esposizione.html"),
        headers={"Cache-Control": "no-store, no-cache, must-revalidate"},
    )


@app.get("/utilities/classroom-manager")
@app.get("/utilities/classroom-manager/")
async def utilities_classroom_manager():
    return FileResponse(
        UTILITIES_CLASSROOM_MANAGER_FILE,
        headers={"Cache-Control": "no-store, no-cache, must-revalidate"}
    )


@app.get("/utilities/smallinvoice")
@app.get("/utilities/smallinvoice/")
async def utilities_smallinvoice():
    return FileResponse(
        UTILITIES_SMALLINVOICE_FILE,
        headers={"Cache-Control": "no-store, no-cache, must-revalidate"}
    )


@app.get("/utilities/lesson-plan")
@app.get("/utilities/lesson-plan/")
async def utilities_lesson_plan():
    return FileResponse(
        UTILITIES_LESSON_PLAN_FILE,
        headers={"Cache-Control": "no-store, no-cache, must-revalidate"}
    )


@app.get("/utilities/payment-reminders")
@app.get("/utilities/payment-reminders/")
async def utilities_payment_reminders():
    return FileResponse(
        UTILITIES_PAYMENT_REMINDERS_FILE,
        headers={"Cache-Control": "no-store, no-cache, must-revalidate"}
    )


@app.get("/utilities/accounting-consultant")
@app.get("/utilities/accounting-consultant/")
async def utilities_accounting_consultant():
    return FileResponse(
        UTILITIES_ACCOUNTING_CONSULTANT_FILE,
        headers={"Cache-Control": "no-store, no-cache, must-revalidate"}
    )


def _accounting_service() -> AccountingPredictionService:
    return AccountingPredictionService(PostgresAccountingRepository())


def _accounting_prediction_to_json(transaction) -> dict:
    prediction = transaction.prediction
    return {
        "row_index": transaction.row_index,
        "date": transaction.date,
        "description": transaction.description,
        "amount": format(transaction.amount, "f"),
        "ledger_id": transaction.ledger_id,
        "source_key": transaction.source_key,
        "balance": format(transaction.balance, "f") if transaction.balance is not None else None,
        "counter_account_code": transaction.counter_account_code,
        "entry_side": transaction.entry_side,
        "prediction": {
            "account_code": prediction.account_code,
            "account_description": prediction.account_description,
            "source": prediction.source,
            "confidence": prediction.confidence,
            "needs_review": prediction.needs_review,
            "message": prediction.message,
            "score": prediction.score,
            "evidence": prediction.evidence or [],
        },
    }


def _accounting_feedback_to_json(rule) -> dict:
    return {
        "id": rule.id,
        "raw_text": rule.raw_text,
        "amount": format(rule.amount, "f") if rule.amount is not None else None,
        "account_code": rule.account_code,
        "account_description": rule.account_description,
        "prediction_source": rule.prediction_source,
        "created_at": rule.created_at,
    }


def _accounting_prediction_rule_to_json(rule) -> dict:
    return {
        "id": rule.id,
        "name": rule.name,
        "account_code": rule.account_code,
        "account_description": rule.account_description,
        "priority": rule.priority,
        "active": rule.active,
        "amount_sign": rule.amount_sign,
        "min_abs_amount": format(rule.min_abs_amount, "f") if rule.min_abs_amount is not None else None,
        "max_abs_amount": format(rule.max_abs_amount, "f") if rule.max_abs_amount is not None else None,
        "required_tokens": rule.required_tokens,
        "any_tokens": rule.any_tokens,
        "message": rule.message,
    }


@app.get("/api/utilities/accounting/accounts")
async def accounting_accounts():
    accounts = _accounting_service().list_accounts()
    return {
        "count": len(accounts),
        "accounts": [
            {"code": account.code, "description": account.description, "active": account.active}
            for account in accounts
        ],
    }


@app.get("/api/utilities/accounting/accounts/all")
async def accounting_all_accounts():
    accounts = _accounting_service().list_all_accounts()
    return {
        "count": len(accounts),
        "accounts": [
            {"code": account.code, "description": account.description, "active": account.active}
            for account in accounts
        ],
    }


@app.post("/api/utilities/accounting/accounts")
async def accounting_save_account(payload: dict = Body(...)):
    try:
        account = _accounting_service().save_account(
            code=str(payload.get("code") or ""),
            description=str(payload.get("description") or ""),
            active=bool(payload.get("active", True)),
        )
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc
    return {
        "status": "ok",
        "account": {
            "code": account.code,
            "description": account.description,
            "active": account.active,
        },
    }


@app.delete("/api/utilities/accounting/accounts/{code}")
async def accounting_deactivate_account(code: str):
    try:
        _accounting_service().deactivate_account(code)
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc
    return {"status": "ok"}


@app.get("/api/utilities/accounting/code-hints")
async def accounting_code_hints():
    hints = _accounting_service().list_code_hint_records()
    return {
        "count": len(hints),
        "code_hints": [
            {
                "code": hint.code,
                "account_code": hint.account_code,
                "account_description": hint.account_description,
                "active": hint.active,
            }
            for hint in hints
        ],
    }


@app.post("/api/utilities/accounting/code-hints")
async def accounting_save_code_hint(payload: dict = Body(...)):
    try:
        hint = _accounting_service().save_code_hint(
            code=str(payload.get("code") or ""),
            account_code=str(payload.get("account_code") or ""),
            active=bool(payload.get("active", True)),
        )
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc
    return {
        "status": "ok",
        "code_hint": {
            "code": hint.code,
            "account_code": hint.account_code,
            "account_description": hint.account_description,
            "active": hint.active,
        },
    }


@app.delete("/api/utilities/accounting/code-hints/{code}")
async def accounting_delete_code_hint(code: str):
    try:
        _accounting_service().delete_code_hint(code)
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc
    return {"status": "ok"}


@app.get("/api/utilities/accounting/prediction-rules")
async def accounting_prediction_rules():
    rules = _accounting_service().list_prediction_rules()
    return {
        "count": len(rules),
        "rules": [_accounting_prediction_rule_to_json(rule) for rule in rules],
    }


@app.post("/api/utilities/accounting/prediction-rules")
async def accounting_save_prediction_rule(payload: dict = Body(...)):
    try:
        rule_id_value = payload.get("id")
        rule_id = int(rule_id_value) if rule_id_value not in (None, "") else None
        min_abs_value = payload.get("min_abs_amount")
        max_abs_value = payload.get("max_abs_amount")
        rule = _accounting_service().save_prediction_rule(
            rule_id=rule_id,
            name=str(payload.get("name") or ""),
            account_code=str(payload.get("account_code") or ""),
            priority=int(payload.get("priority") or 100),
            active=bool(payload.get("active", True)),
            amount_sign=str(payload.get("amount_sign") or "any"),
            min_abs_amount=parse_accounting_amount(min_abs_value) if min_abs_value not in (None, "") else None,
            max_abs_amount=parse_accounting_amount(max_abs_value) if max_abs_value not in (None, "") else None,
            required_tokens=payload.get("required_tokens") or [],
            any_tokens=payload.get("any_tokens") or [],
            message=str(payload.get("message") or ""),
        )
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc
    except RuntimeError as exc:
        raise HTTPException(status_code=404, detail=str(exc)) from exc
    return {"status": "ok", "rule": _accounting_prediction_rule_to_json(rule)}


@app.delete("/api/utilities/accounting/prediction-rules/{rule_id}")
async def accounting_delete_prediction_rule(rule_id: int):
    try:
        _accounting_service().delete_prediction_rule(rule_id)
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc
    return {"status": "ok"}


@app.get("/api/utilities/accounting/feedback")
async def accounting_feedback_rules(limit: int = 200):
    rules = _accounting_service().list_feedback_rules(limit)
    return {
        "count": len(rules),
        "feedback": [_accounting_feedback_to_json(rule) for rule in rules],
    }


@app.put("/api/utilities/accounting/feedback/{feedback_id}")
async def accounting_update_feedback(feedback_id: int, payload: dict = Body(...)):
    try:
        rule = _accounting_service().update_feedback_account(
            feedback_id,
            str(payload.get("account_code") or ""),
        )
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc
    except RuntimeError as exc:
        raise HTTPException(status_code=404, detail=str(exc)) from exc
    return {"status": "ok", "feedback": _accounting_feedback_to_json(rule)}


@app.delete("/api/utilities/accounting/feedback/{feedback_id}")
async def accounting_delete_feedback(feedback_id: int):
    try:
        _accounting_service().delete_feedback_rule(feedback_id)
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc
    return {"status": "ok"}


@app.post("/api/utilities/accounting/bank/parse-predict")
async def accounting_bank_parse_predict(
    file: UploadFile = File(...),
    bank: str = Form("postfinance"),
):
    try:
        result = _accounting_service().import_and_predict_bank_csv(
            await file.read(), bank, file.filename or "postfinance.csv"
        )
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc
    except RuntimeError as exc:
        raise HTTPException(status_code=503, detail=str(exc)) from exc
    predictions = result.pop("transactions")
    review_count = sum(1 for item in predictions if item.prediction.needs_review)
    return {
        **result,
        "filename": file.filename,
        "bank": bank,
        "count": len(predictions),
        "review_count": review_count,
        "transactions": [_accounting_prediction_to_json(item) for item in predictions],
    }


@app.post("/api/utilities/accounting/credit-card/parse-predict")
async def accounting_credit_card_parse_predict(file: UploadFile = File(...)):
    try:
        result = _accounting_service().import_and_predict_credit_card_pdf(
            await file.read(), file.filename or "carte-postfinance.pdf"
        )
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc
    except RuntimeError as exc:
        raise HTTPException(status_code=503, detail=str(exc)) from exc
    predictions = result.pop("transactions")
    review_count = sum(1 for item in predictions if item.prediction.needs_review)
    return {
        **result,
        "filename": file.filename,
        "bank": "postfinance_credit_card",
        "count": len(predictions),
        "review_count": review_count,
        "transactions": [_accounting_prediction_to_json(item) for item in predictions],
    }


@app.post("/api/utilities/accounting/payroll/import")
async def accounting_payroll_import(file: UploadFile = File(...)):
    try:
        result = _accounting_service().import_payroll_csv(
            await file.read(), file.filename or "stipendi-fibu.csv"
        )
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc
    predictions = result.pop("transactions")
    return {
        **result,
        "filename": file.filename,
        "bank": "payroll",
        "count": len(predictions),
        "review_count": 0,
        "transactions": [_accounting_prediction_to_json(item) for item in predictions],
    }


@app.get("/api/utilities/accounting/import-batches")
async def accounting_import_batches():
    return {"batches": _accounting_service().list_import_batches()}


@app.get("/api/utilities/accounting/import-batches/{batch_id}")
async def accounting_import_batch(batch_id: int):
    transactions = _accounting_service().load_import_batch(batch_id)
    return {
        "batch_id": batch_id,
        "count": len(transactions),
        "review_count": sum(1 for item in transactions if item.prediction.needs_review),
        "transactions": [_accounting_prediction_to_json(item) for item in transactions],
    }


@app.delete("/api/utilities/accounting/import-batches/{batch_id}")
async def accounting_delete_import_batch(batch_id: int):
    try:
        _accounting_service().delete_import_batch(batch_id)
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc
    return {"status": "ok", "batch_id": batch_id}


@app.post("/api/utilities/accounting/import-batches/{batch_id}/confirm")
async def accounting_confirm_import_batch(batch_id: int, payload: dict = Body(...)):
    raw_assignments = payload.get("assignments") or {}
    try:
        assignments = {int(key): str(value).strip() for key, value in raw_assignments.items()}
        _accounting_service().confirm_import_batch(batch_id, assignments)
    except (TypeError, ValueError) as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc
    return {"status": "ok", "batch_id": batch_id}


@app.get("/api/utilities/accounting/ledger")
async def accounting_ledger(date_from: str, date_to: str):
    try:
        rows = _accounting_service().list_confirmed_transactions(date_from, date_to)
    except Exception as exc:
        raise HTTPException(status_code=400, detail="Intervallo date non valido.") from exc
    return {
        "count": len(rows),
        "transactions": [
            {**row, "amount": format(row["amount"], "f")}
            for row in rows
        ],
    }


@app.get("/api/utilities/accounting/ledger/banana.zip")
async def accounting_ledger_banana_zip(date_from: str, date_to: str):
    rows = _accounting_service().list_confirmed_transactions(date_from, date_to)
    grouped: dict[tuple[str, str], list[dict]] = {}
    for row in rows:
        grouped.setdefault((row["group_name"], row["display_name"]), []).append(row)
    archive_buffer = io.BytesIO()
    with zipfile.ZipFile(archive_buffer, "w", compression=zipfile.ZIP_DEFLATED) as archive:
        for (_, display_name), source_rows in grouped.items():
            lines = []
            for row in source_rows:
                description = str(row["description"]).replace('"', '""')
                amount = row["amount"]
                banana_amount = abs(amount)
                transaction_account = row["account_code"]
                counter_account = row["counter_account_code"]
                if row.get("entry_side"):
                    debit_account = transaction_account if row["entry_side"] == "debit" else ""
                    credit_account = transaction_account if row["entry_side"] == "credit" else ""
                else:
                    debit_account = counter_account if amount > 0 else transaction_account
                    credit_account = transaction_account if amount > 0 else counter_account
                lines.append(
                    f'{row["date"]}; ;"{description}";{debit_account};{credit_account};{banana_amount:.2f}'
                )
            safe_name = re.sub(r"[^a-zA-Z0-9_-]+", "-", display_name).strip("-").casefold()
            archive.writestr(f"{safe_name or 'sorgente'}.csv", "\ufeff" + "\r\n".join(lines))
    return Response(
        content=archive_buffer.getvalue(),
        media_type="application/zip",
        headers={"Content-Disposition": f'attachment; filename="banana-{date_from}-{date_to}.zip"'},
    )


@app.post("/api/utilities/accounting/feedback")
async def accounting_feedback(payload: dict = Body(...)):
    raw_text = str(payload.get("raw_text") or "").strip()
    account_code = str(payload.get("account_code") or "").strip()
    if not raw_text:
        raise HTTPException(status_code=400, detail="raw_text mancante.")
    if not account_code:
        raise HTTPException(status_code=400, detail="account_code mancante.")
    amount_value = payload.get("amount")
    amount = parse_accounting_amount(amount_value) if amount_value not in (None, "") else None
    feedback_id = _accounting_service().register_feedback(
        raw_text=raw_text,
        amount=amount,
        account_code=account_code,
        predicted_account_code=payload.get("predicted_account_code"),
        prediction_source=payload.get("prediction_source"),
        created_by="accounting-ui",
    )
    return {"status": "ok", "id": feedback_id}


def _smallinvoice_is_configured() -> bool:
    return bool(SMALLINVOICE_CLIENT_ID and SMALLINVOICE_CLIENT_SECRET)


def _smallinvoice_extract_items(payload) -> list[dict]:
    if isinstance(payload, list):
        return [item for item in payload if isinstance(item, dict)]
    if not isinstance(payload, dict):
        return []
    for key in ("items", "data", "contacts", "results"):
        value = payload.get(key)
        if isinstance(value, list):
            return [item for item in value if isinstance(item, dict)]
    data = payload.get("data")
    if isinstance(data, dict):
        for key in ("items", "contacts", "results"):
            value = data.get(key)
            if isinstance(value, list):
                return [item for item in value if isinstance(item, dict)]
    return []


def _smallinvoice_contact_text(contact: dict) -> str:
    values = []
    for key in (
        "id",
        "name",
        "display_name",
        "company",
        "company_name",
        "first_name",
        "last_name",
        "email",
        "email_address",
        "city",
        "zip",
    ):
        value = contact.get(key)
        if value:
            values.append(str(value))
    return " ".join(values).casefold()


def _smallinvoice_invoice_sort_key(invoice: dict) -> str:
    for key in ("date", "paid_date", "due", "created_at", "updated_at"):
        value = invoice.get(key)
        if value:
            return str(value)
    return ""


def _smallinvoice_normalize_reference(value: object) -> str:
    digits = _extract_digits(value)
    return digits.lstrip("0") or digits


def _smallinvoice_invoice_references(invoice: dict) -> set[str]:
    references = set()
    for key in ("isr_reference_number", "esr_number", "reference_number", "reference"):
        value = invoice.get(key)
        if value:
            references.add(_smallinvoice_normalize_reference(value))
    return {reference for reference in references if reference}


async def _smallinvoice_access_token(client: httpx.AsyncClient) -> str:
    if not _smallinvoice_is_configured():
        raise HTTPException(
            status_code=503,
            detail="Smallinvoice non configurato: imposta SMALLINVOICE_CLIENT_ID e SMALLINVOICE_CLIENT_SECRET.",
        )
    response = await client.post(
        f"{SMALLINVOICE_API_BASE_URL}/auth/access-tokens",
        json={
            "grant_type": "client_credentials",
            "client_id": SMALLINVOICE_CLIENT_ID,
            "client_secret": SMALLINVOICE_CLIENT_SECRET,
            "scope": "invoice contact",
        },
    )
    if response.status_code >= 400:
        raise HTTPException(status_code=502, detail="Autenticazione Smallinvoice fallita.")
    try:
        payload = response.json()
    except ValueError as exc:
        raise HTTPException(status_code=502, detail="Risposta auth Smallinvoice non valida.") from exc
    token = payload.get("access_token")
    if not token:
        raise HTTPException(status_code=502, detail="Token Smallinvoice mancante nella risposta auth.")
    return token


@app.get("/api/utilities/smallinvoice/contacts")
async def smallinvoice_search_contacts(request: Request):
    query = (request.query_params.get("query") or "").strip()
    if len(query) < 2:
        raise HTTPException(status_code=400, detail="Inserisci almeno 2 caratteri.")

    query_key = query.casefold()
    matched_contacts: list[dict] = []
    limit = 200
    max_pages = 20

    async with httpx.AsyncClient(timeout=20.0) as client:
        token = await _smallinvoice_access_token(client)
        headers = {"Authorization": f"Bearer {token}"}
        for page in range(max_pages):
            response = await client.get(
                f"{SMALLINVOICE_API_BASE_URL}/contacts",
                headers=headers,
                params={"limit": limit, "offset": page * limit},
            )
            if response.status_code >= 400:
                raise HTTPException(status_code=502, detail="Ricerca contatti Smallinvoice fallita.")
            try:
                payload = response.json()
            except ValueError as exc:
                raise HTTPException(status_code=502, detail="Risposta contatti Smallinvoice non valida.") from exc
            contacts = _smallinvoice_extract_items(payload)
            for contact in contacts:
                if query_key in _smallinvoice_contact_text(contact):
                    matched_contacts.append(contact)
            if len(contacts) < limit:
                break

    return {"query": query, "count": len(matched_contacts), "contacts": matched_contacts[:200]}


@app.get("/api/utilities/smallinvoice/contacts/{contact_id}/invoices")
async def smallinvoice_contact_invoices(contact_id: str):
    contact_id = contact_id.strip()
    if not contact_id:
        raise HTTPException(status_code=400, detail="Contact ID mancante.")

    contact_filter_id: int | str
    contact_filter_id = int(contact_id) if contact_id.isdigit() else contact_id
    invoices: list[dict] = []
    limit = 200
    max_pages = 50

    async with httpx.AsyncClient(timeout=30.0) as client:
        token = await _smallinvoice_access_token(client)
        headers = {"Authorization": f"Bearer {token}"}
        for page in range(max_pages):
            response = await client.get(
                f"{SMALLINVOICE_API_BASE_URL}/receivables/invoices",
                headers=headers,
                params={
                    "filter": json.dumps({"contact_id": contact_filter_id}, separators=(",", ":")),
                    "with": "positions",
                    "sort": "-date",
                    "limit": limit,
                    "offset": page * limit,
                },
            )
            if response.status_code >= 400:
                raise HTTPException(status_code=502, detail="Recupero fatture Smallinvoice fallito.")
            try:
                payload = response.json()
            except ValueError as exc:
                raise HTTPException(status_code=502, detail="Risposta fatture Smallinvoice non valida.") from exc
            page_invoices = _smallinvoice_extract_items(payload)
            invoices.extend(page_invoices)
            pagination = payload.get("pagination") if isinstance(payload, dict) else None
            has_next = bool(pagination and pagination.get("next"))
            if len(page_invoices) < limit or not has_next:
                break

    invoices.sort(key=_smallinvoice_invoice_sort_key, reverse=True)
    return {"contact_id": contact_id, "count": len(invoices), "invoices": invoices}


@app.get("/api/utilities/smallinvoice/invoices/by-reference")
async def smallinvoice_invoices_by_reference(request: Request):
    reference = (request.query_params.get("reference") or "").strip()
    normalized_reference = _smallinvoice_normalize_reference(reference)
    if len(normalized_reference) < 3:
        raise HTTPException(status_code=400, detail="Inserisci almeno 3 cifre del riferimento.")

    invoices: list[dict] = []
    limit = 200
    max_pages = 5
    search_values = list(dict.fromkeys([normalized_reference, normalized_reference.zfill(27)]))

    async with httpx.AsyncClient(timeout=30.0) as client:
        token = await _smallinvoice_access_token(client)
        headers = {"Authorization": f"Bearer {token}"}
        for search_value in search_values:
            for page in range(max_pages):
                response = await client.get(
                    f"{SMALLINVOICE_API_BASE_URL}/receivables/invoices",
                    headers=headers,
                    params={
                        "q": search_value,
                        "with": "positions,contact",
                        "sort": "-date",
                        "limit": limit,
                        "offset": page * limit,
                    },
                )
                if response.status_code >= 400:
                    raise HTTPException(status_code=502, detail="Ricerca fatture Smallinvoice fallita.")
                try:
                    payload = response.json()
                except ValueError as exc:
                    raise HTTPException(status_code=502, detail="Risposta fatture Smallinvoice non valida.") from exc
                page_invoices = _smallinvoice_extract_items(payload)
                for invoice in page_invoices:
                    if normalized_reference in _smallinvoice_invoice_references(invoice):
                        invoices.append(invoice)
                pagination = payload.get("pagination") if isinstance(payload, dict) else None
                has_next = bool(pagination and pagination.get("next"))
                if len(page_invoices) < limit or not has_next:
                    break

    unique_invoices: dict[str, dict] = {}
    for invoice in invoices:
        key = str(invoice.get("id") or invoice.get("number") or json.dumps(invoice, sort_keys=True))
        unique_invoices[key] = invoice
    results = list(unique_invoices.values())
    results.sort(key=_smallinvoice_invoice_sort_key, reverse=True)
    return {
        "reference": reference,
        "normalized_reference": normalized_reference,
        "count": len(results),
        "invoices": results,
    }


def _smallinvoice_api_invoice_to_reminder(invoice: dict) -> dict:
    contact = invoice.get("contact") if isinstance(invoice.get("contact"), dict) else {}
    status = str(invoice.get("status") or "").strip()
    status_label_map = {
        "R": "Payment rem.",
        "R1": "1st reminder",
        "R2": "2nd reminder",
        "R3": "3rd reminder",
    }
    total = _parse_money(invoice.get("total"))
    esr_number = _extract_digits(
        invoice.get("isr_reference_number")
        or invoice.get("esr_number")
        or invoice.get("reference_number")
    )
    client_name = str(invoice.get("contact_name") or contact.get("name") or "").strip()
    return {
        "row": None,
        "number": str(invoice.get("number") or "").strip(),
        "client_name": client_name,
        "client_number": str(contact.get("number") or "").strip(),
        "contact_id": invoice.get("contact_id"),
        "date": str(invoice.get("date") or "").strip(),
        "due": str(invoice.get("due") or "").strip(),
        "total": _money_to_json(total),
        "total_decimal": total,
        "currency": str(invoice.get("currency") or "").strip(),
        "status": status_label_map.get(status, status),
        "status_code": status,
        "paid_date": str(invoice.get("paid_date") or "").strip(),
        "paid_amount": str(invoice.get("total_paid") or "").strip(),
        "esr_number": esr_number,
        "tokens": _name_tokens(client_name),
        "source_id": invoice.get("id"),
    }


async def _fetch_smallinvoice_payment_reminders() -> tuple[list[dict], list[dict]]:
    reminder_statuses = ("R", "R1", "R2", "R3")
    reminders: list[dict] = []
    status_errors: list[dict] = []
    limit = 200
    max_pages = 20

    async with httpx.AsyncClient(timeout=30.0) as client:
        token = await _smallinvoice_access_token(client)
        headers = {"Authorization": f"Bearer {token}"}
        for status in reminder_statuses:
            for page in range(max_pages):
                response = await client.get(
                    f"{SMALLINVOICE_API_BASE_URL}/receivables/invoices",
                    headers=headers,
                    params={
                        "filter": json.dumps({"status": status}, separators=(",", ":")),
                        "with": "contact",
                        "sort": "contact_id",
                        "limit": limit,
                        "offset": page * limit,
                    },
                )
                if response.status_code >= 400:
                    status_errors.append(
                        {
                            "status": status,
                            "http_status": response.status_code,
                            "body": response.text[:500],
                        }
                    )
                    break
                try:
                    payload = response.json()
                except ValueError as exc:
                    status_errors.append(
                        {
                            "status": status,
                            "http_status": response.status_code,
                            "body": response.text[:500],
                        }
                    )
                    break
                page_invoices = _smallinvoice_extract_items(payload)
                reminders.extend(_smallinvoice_api_invoice_to_reminder(invoice) for invoice in page_invoices)
                pagination = payload.get("pagination") if isinstance(payload, dict) else None
                has_next = bool(pagination and pagination.get("next"))
                if len(page_invoices) < limit or not has_next:
                    break

    if not reminders and status_errors:
        raise HTTPException(
            status_code=502,
            detail={
                "message": "Recupero richiami Smallinvoice fallito per tutti gli stati richiesti.",
                "status_errors": status_errors,
            },
        )
    reminders.sort(key=_smallinvoice_client_sort_key)
    return reminders, status_errors


@app.get("/api/utilities/payment-reminders/smallinvoice-reminders")
async def payment_reminders_smallinvoice_reminders():
    reminders, status_errors = await _fetch_smallinvoice_payment_reminders()
    reminders.sort(key=_smallinvoice_client_sort_key)
    response_reminders = [
        {key: value for key, value in reminder.items() if key not in {"total_decimal", "tokens"}}
        | {"tokens": reminder["tokens"]}
        for reminder in reminders
    ]
    status_counts: dict[str, int] = {}
    for reminder in response_reminders:
        status = reminder.get("status") or ""
        status_counts[status] = status_counts.get(status, 0) + 1
    return {
        "count": len(response_reminders),
        "status_counts": status_counts,
        "status_errors": status_errors,
        "reminders": response_reminders[:200],
    }


PAYMENT_REMINDER_STATUSES = {
    "payment rem.",
    "1st reminder",
    "2nd reminder",
    "3rd reminder",
}


def _decode_csv_upload(content: bytes) -> str:
    for encoding in ("utf-8-sig", "cp1252", "latin-1"):
        try:
            return content.decode(encoding)
        except UnicodeDecodeError:
            continue
    return content.decode("utf-8", errors="replace")


def _parse_money(value: object) -> Decimal | None:
    if value is None:
        return None
    text = str(value).strip().strip('"').strip("=")
    if not text:
        return None
    text = text.replace("'", "").replace(" ", "").replace(",", ".")
    try:
        return Decimal(text)
    except InvalidOperation:
        return None


def _money_to_json(value: Decimal | None) -> str | None:
    if value is None:
        return None
    return format(value.quantize(Decimal("0.01")), "f")


def _money_equals(left: Decimal | None, right: Decimal | None) -> bool:
    if left is None or right is None:
        return False
    return abs(left - right) <= Decimal("0.01")


def _fold_for_match(value: object) -> str:
    text = unicodedata.normalize("NFKD", str(value or ""))
    text = "".join(char for char in text if not unicodedata.combining(char))
    return re.sub(r"[^a-z0-9]+", " ", text.casefold()).strip()


def _name_tokens(value: str) -> list[str]:
    ignored = {"del", "della", "dello", "dei", "di", "da", "de", "la", "il", "lo", "via"}
    tokens = []
    for token in _fold_for_match(value).split():
        if len(token) >= 3 and token not in ignored:
            tokens.append(token)
    return list(dict.fromkeys(tokens))


def _extract_digits(value: object) -> str:
    return re.sub(r"\D+", "", str(value or ""))


def _parse_smallinvoice_reminders(text: str) -> list[dict]:
    reader = csv.DictReader(io.StringIO(text), delimiter=";", quotechar='"')
    reminders: list[dict] = []
    for index, row in enumerate(reader, start=2):
        status = (row.get("status") or "").strip()
        if status.casefold() not in PAYMENT_REMINDER_STATUSES:
            continue
        total = _parse_money(row.get("total"))
        esr_number = _extract_digits(row.get("esr_number"))
        reminders.append(
            {
                "row": index,
                "number": (row.get("number") or "").strip(),
                "client_name": (row.get("client_name") or "").strip(),
                "client_number": (row.get("client_number") or "").strip(),
                "date": (row.get("date") or "").strip(),
                "due": (row.get("due") or "").strip(),
                "total": _money_to_json(total),
                "total_decimal": total,
                "currency": (row.get("currency") or "").strip(),
                "status": status,
                "paid_date": (row.get("paid_date") or "").strip(),
                "paid_amount": (row.get("paid_amount") or "").strip(),
                "esr_number": esr_number,
                "tokens": _name_tokens(row.get("client_name") or ""),
            }
        )
    return reminders


def _smallinvoice_client_sort_key(invoice: dict) -> tuple[int, object, str]:
    client_number = invoice.get("client_number") or ""
    if client_number.isdigit():
        return (0, int(client_number), invoice.get("number") or "")
    return (1, client_number, invoice.get("number") or "")


def _parse_postfinance_transactions(text: str) -> list[dict]:
    transactions: list[dict] = []
    date_pattern = re.compile(r"^\d{2}\.\d{2}\.\d{4}$")
    reference_pattern = re.compile(r"\b0{8,}\d{4,}\b")
    for index, row in enumerate(csv.reader(io.StringIO(text), delimiter=";", quotechar='"')):
        if len(row) < 5:
            continue
        date = row[0].strip().strip('"').strip("=")
        if not date_pattern.match(date):
            continue
        text_value = (row[1] or "").strip()
        credit = _parse_money(row[2] if len(row) > 2 else "")
        debit = _parse_money(row[3] if len(row) > 3 else "")
        amount = credit if credit is not None else (-debit if debit is not None else None)
        if amount is None or amount <= 0:
            continue
        transactions.append(
            {
                "date": date,
                "text": text_value,
                "text_key": _fold_for_match(text_value),
                "text_digits": _extract_digits(text_value),
                "long_references": reference_pattern.findall(text_value),
                "index": index,
                "amount": amount,
                "amount_json": _money_to_json(amount),
                "value_date": row[4].strip() if len(row) > 4 else "",
                "balance": row[5].strip() if len(row) > 5 else "",
            }
        )
    return transactions


def _transaction_summary(transaction: dict, matched_tokens: list[str] | None = None) -> dict:
    return {
        "date": transaction["date"],
        "value_date": transaction.get("value_date", ""),
        "amount": transaction["amount_json"],
        "matched_tokens": matched_tokens or [],
        "text": transaction["text"],
    }


def _transaction_has_other_reference(invoice: dict, transaction: dict) -> bool:
    esr_number = invoice["esr_number"]
    if not esr_number:
        return False
    references = transaction.get("long_references") or []
    return bool(references and esr_number not in references)


def _transaction_has_invoice_number(invoice_number: str, transaction: dict) -> bool:
    if not invoice_number:
        return False
    text_key = transaction.get("text_key") or ""
    # Match explicit invoice mentions only. Searching in all concatenated digits
    # creates false positives such as P4692824X370XXXX -> 4692824370.
    return bool(re.search(rf"\bfattura\s+{re.escape(invoice_number)}\b", text_key))


def _best_name_matches(
    invoice: dict,
    transactions: list[dict],
    *,
    amount_must_match: bool,
    used_transaction_indexes: set[int],
) -> list[dict]:
    tokens = invoice["tokens"]
    if not tokens:
        return []
    matches = []
    for transaction in transactions:
        if transaction["index"] in used_transaction_indexes:
            continue
        if _transaction_has_other_reference(invoice, transaction):
            continue
        if amount_must_match and not _money_equals(invoice["total_decimal"], transaction["amount"]):
            continue
        matched_tokens = [token for token in tokens if token in transaction["text_key"]]
        if len(matched_tokens) >= 2 or (len(tokens) == 1 and matched_tokens):
            matches.append({"transaction": transaction, "tokens": matched_tokens})
    return matches


def _match_payment_reminder(invoice: dict, transactions: list[dict], used_transaction_indexes: set[int]) -> dict:
    invoice_number = _extract_digits(invoice["number"])
    esr_number = invoice["esr_number"]
    reference_candidates = []
    if esr_number:
        reference_candidates = [
            transaction
            for transaction in transactions
            if esr_number in (transaction.get("long_references") or [])
        ]
    if not reference_candidates and invoice_number:
        reference_candidates = [
            transaction
            for transaction in transactions
            if _transaction_has_invoice_number(invoice_number, transaction)
        ]

    for transaction in reference_candidates:
        if _money_equals(invoice["total_decimal"], transaction["amount"]):
            used_transaction_indexes.add(transaction["index"])
            return {
                "status": "paid",
                "label": "Pagamento trovato",
                "confidence": "alta",
                "method": "riferimento + importo",
                "transaction": _transaction_summary(transaction),
                "candidates": [],
            }

    if reference_candidates:
        return {
            "status": "amount_mismatch",
            "label": "Riferimento trovato, importo diverso",
            "confidence": "media",
            "method": "riferimento",
            "transaction": _transaction_summary(reference_candidates[0]),
            "candidates": [_transaction_summary(item) for item in reference_candidates[:5]],
        }

    name_amount_matches = _best_name_matches(
        invoice,
        transactions,
        amount_must_match=True,
        used_transaction_indexes=used_transaction_indexes,
    )
    if len(name_amount_matches) == 1:
        match = name_amount_matches[0]
        used_transaction_indexes.add(match["transaction"]["index"])
        return {
            "status": "paid",
            "label": "Pagamento probabile",
            "confidence": "media",
            "method": "nome + importo",
            "transaction": _transaction_summary(match["transaction"], match["tokens"]),
            "candidates": [],
        }
    if len(name_amount_matches) > 1:
        return {
            "status": "ambiguous",
            "label": "Più pagamenti compatibili",
            "confidence": "bassa",
            "method": "nome + importo",
            "transaction": None,
            "candidates": [
                _transaction_summary(match["transaction"], match["tokens"])
                for match in name_amount_matches[:5]
            ],
        }

    name_matches = _best_name_matches(
        invoice,
        transactions,
        amount_must_match=False,
        used_transaction_indexes=used_transaction_indexes,
    )
    if name_matches:
        latest = name_matches[0]
        return {
            "status": "name_found_amount_different",
            "label": "Nome trovato, importo diverso",
            "confidence": "bassa",
            "method": "nome",
            "transaction": _transaction_summary(latest["transaction"], latest["tokens"]),
            "candidates": [
                _transaction_summary(match["transaction"], match["tokens"])
                for match in name_matches[:5]
            ],
        }

    return {
        "status": "not_found",
        "label": "Nessun pagamento trovato",
        "confidence": "nessuna",
        "method": "nessun match",
        "transaction": None,
        "candidates": [],
    }


@app.post("/api/utilities/payment-reminders/match")
async def payment_reminders_match(
    postfinance: UploadFile = File(...),
    smallinvoice: UploadFile | None = File(None),
    use_online_smallinvoice: str = Form("false"),
):
    postfinance_text = _decode_csv_upload(await postfinance.read())
    should_use_online = use_online_smallinvoice.casefold() in {"1", "true", "yes", "on"}
    source_errors: list[dict] = []
    if should_use_online:
        reminders, source_errors = await _fetch_smallinvoice_payment_reminders()
        smallinvoice_source = "smallinvoice_online"
        smallinvoice_filename = None
    else:
        if smallinvoice is None:
            raise HTTPException(status_code=400, detail="Carica Smallinvoice CSV oppure usa i richiami online.")
        smallinvoice_text = _decode_csv_upload(await smallinvoice.read())
        reminders = _parse_smallinvoice_reminders(smallinvoice_text)
        reminders.sort(key=_smallinvoice_client_sort_key)
        smallinvoice_source = "smallinvoice_csv"
        smallinvoice_filename = smallinvoice.filename
    transactions = _parse_postfinance_transactions(postfinance_text)

    results = []
    used_transaction_indexes: set[int] = set()
    for invoice in reminders:
        match = _match_payment_reminder(invoice, transactions, used_transaction_indexes)
        invoice_payload = {
            key: value
            for key, value in invoice.items()
            if key not in {"total_decimal", "tokens"}
        }
        invoice_payload["tokens"] = invoice["tokens"]
        results.append({"invoice": invoice_payload, "match": match})

    status_counts: dict[str, int] = {}
    for result in results:
        status = result["match"]["status"]
        status_counts[status] = status_counts.get(status, 0) + 1

    return {
        "smallinvoice_source": smallinvoice_source,
        "smallinvoice_file": smallinvoice_filename,
        "smallinvoice_status_errors": source_errors,
        "postfinance_file": postfinance.filename,
        "reminder_count": len(reminders),
        "transaction_count": len(transactions),
        "status_counts": status_counts,
        "results": results,
    }


@app.get("/attendance")
@app.get("/attendance/")
async def attendance_home():
    body_html = """
        <section>
            <div class="cards">
                <a class="card" href="/attendance/import">
                    <span class="card-label">Nuovo</span>
                    <h2>Importa Zoom</h2>
                    <p>Carica il CSV Zoom grezzo, lascia che il backend lo normalizzi e passa subito alla revisione del risultato.</p>
                </a>
                <a class="card" href="/attendance/drafts">
                    <span class="card-label">Nuovo</span>
                    <h2>Draft importati</h2>
                    <p>Apri i batch già salvati nel database e scorri lezioni e partecipanti direttamente dal modello dati persistito.</p>
                </a>
                <a class="card" href="/attendance/manual">
                    <span class="card-label">Nuovo</span>
                    <h2>Presenze manuali</h2>
                    <p>Inserisci presenze gia' aggregate per lezioni in presenza, QR form o import manuali.</p>
                </a>
                <a class="card" href="/attendance/school">
                    <span class="card-label">MVP</span>
                    <h2>Analisi scuola</h2>
                    <p>Consulta i dati ufficiali già consolidati: tabella presenze, filtri per corso e studente, riepilogo dei totali.</p>
                </a>
                <a class="card" href="/attendance/absences">
                    <h2>Assenze</h2>
                    <p>Scorri le presenze per studente e individua chi manca da almeno tre lezioni consecutive.</p>
                </a>
                <a class="card" href="/attendance/aliases">
                    <span class="card-label">Supporto</span>
                    <h2>Alias identità</h2>
                    <p>Controlla gli alias nome registrati nel database e verifica rapidamente se un'unione è stata salvata.</p>
                </a>
                <a class="card" href="/attendance/instructors">
                    <span class="card-label">Supporto</span>
                    <h2>Docenti</h2>
                    <p>Gestisci nomi e alias dei docenti usati dalle prossime funzionalità scuola.</p>
                </a>
            </div>
        </section>
    """
    return HTMLResponse(
        render_module_shell(
            "Attendance",
            "Scegli l'area di lavoro del modulo attendance.",
            body_html
        ),
        headers={"Cache-Control": "no-store, no-cache, must-revalidate"}
    )


@app.get("/attendance/view")
@app.get("/attendance/view/")
async def attendance_view():
    return FileResponse(
        ATTENDANCE_INDEX_FILE,
        headers={"Cache-Control": "no-store, no-cache, must-revalidate"}
    )


@app.get("/attendance/review")
@app.get("/attendance/review/")
async def attendance_review():
    return FileResponse(
        ATTENDANCE_REVIEW_FILE,
        headers={"Cache-Control": "no-store, no-cache, must-revalidate"}
    )


@app.get("/attendance/import")
@app.get("/attendance/import/")
async def attendance_import():
    return FileResponse(
        ATTENDANCE_IMPORT_FILE,
        headers={"Cache-Control": "no-store, no-cache, must-revalidate"}
    )


@app.get("/attendance/drafts")
@app.get("/attendance/drafts/")
async def attendance_drafts():
    return FileResponse(
        ATTENDANCE_DRAFTS_FILE,
        headers={"Cache-Control": "no-store, no-cache, must-revalidate"}
    )


@app.get("/attendance/aliases")
@app.get("/attendance/aliases/")
async def attendance_aliases():
    return FileResponse(
        ATTENDANCE_ALIASES_FILE,
        headers={"Cache-Control": "no-store, no-cache, must-revalidate"}
    )


@app.get("/attendance/identities")
@app.get("/attendance/identities/")
async def attendance_identities():
    return FileResponse(
        ATTENDANCE_IDENTITIES_FILE,
        headers={"Cache-Control": "no-store, no-cache, must-revalidate"}
    )


@app.get("/attendance/school")
@app.get("/attendance/school/")
async def attendance_school():
    return FileResponse(
        ATTENDANCE_SCHOOL_FILE,
        headers={"Cache-Control": "no-store, no-cache, must-revalidate"}
    )


@app.get("/attendance/courses")
@app.get("/attendance/courses/")
async def attendance_courses():
    return FileResponse(
        ATTENDANCE_COURSES_FILE,
        headers={"Cache-Control": "no-store, no-cache, must-revalidate"}
    )


@app.get("/attendance/lessons")
@app.get("/attendance/lessons/")
async def attendance_lessons():
    return FileResponse(
        ATTENDANCE_LESSONS_FILE,
        headers={"Cache-Control": "no-store, no-cache, must-revalidate"}
    )


@app.get("/attendance/absences")
@app.get("/attendance/absences/")
async def attendance_absences():
    return FileResponse(
        os.path.join(ATTENDANCE_STATIC_DIR, "attendance-absences.html"),
        headers={"Cache-Control": "no-store, no-cache, must-revalidate"},
    )


@app.get("/attendance/followups")
@app.get("/attendance/followups/")
async def attendance_followups():
    return FileResponse(
        ATTENDANCE_FOLLOWUPS_FILE,
        headers={"Cache-Control": "no-store, no-cache, must-revalidate"}
    )


@app.get("/attendance/manual")
@app.get("/attendance/manual/")
async def attendance_manual_presence():
    return FileResponse(
        ATTENDANCE_MANUAL_PRESENCE_FILE,
        headers={"Cache-Control": "no-store, no-cache, must-revalidate"}
    )


@app.get("/attendance/instructors")
@app.get("/attendance/instructors/")
async def attendance_instructors():
    return FileResponse(
        ATTENDANCE_INSTRUCTORS_FILE,
        headers={"Cache-Control": "no-store, no-cache, must-revalidate"}
    )


@app.get("/attendance/manage")
async def attendance_manage():
    return RedirectResponse(url="/attendance/manage/", status_code=307)


@app.on_event("startup")
async def bootstrap_attendance_identity_aliases() -> None:
    try:
        _bootstrap_identity_aliases_if_needed()
    except Exception as exc:
        print(f"[startup] identity alias bootstrap skipped: {exc}")


@app.post("/api/attendance/import-draft")
async def attendance_import_draft(file: UploadFile = File(...)):
    filename = file.filename or ""
    if not filename.lower().endswith(".csv"):
        raise HTTPException(status_code=400, detail="Serve un file CSV Zoom.")

    content = await file.read()
    if not content:
        raise HTTPException(status_code=400, detail="Il file caricato è vuoto.")

    temp_path: str | None = None
    try:
        _bootstrap_identity_aliases_if_needed()
        suffix = Path(filename).suffix or ".csv"
        with tempfile.NamedTemporaryFile(delete=False, suffix=suffix) as temp_file:
            temp_file.write(content)
            temp_path = temp_file.name

        result = normalize_zoom_csv_file(temp_path)
        service = AttendanceImportService(
            PostgresAttendanceDraftImportRepository(),
            PostgresAttendanceIdentityAliasRepository(),
        )
        persisted = service.persist_normalization_result(
            ImportBatchCreate(
                source_system="zoom",
                source_file_name=filename,
                source_file_path=filename,
                imported_by="manual-upload",
            ),
            result,
        )
        return {
            "batch_created": persisted.batch is not None,
            "batch_id": persisted.batch.id if persisted.batch is not None else None,
            "status": persisted.batch.status if persisted.batch is not None else "skipped",
            "source_file_name": persisted.batch.source_file_name if persisted.batch is not None else filename,
            "lessons_created": persisted.lessons_created,
            "participants_created": persisted.participants_created,
            "imported_lessons": [
                {
                    "course_name": item.course_name,
                    "source_meeting_id": item.source_meeting_id,
                    "lesson_date": item.lesson_date,
                }
                for item in (persisted.imported_lessons or [])
            ],
            "duplicate_lessons_skipped": persisted.duplicate_lessons_skipped,
            "skipped_duplicates": [
                {
                    "course_name": item.course_name,
                    "source_meeting_id": item.source_meeting_id,
                    "lesson_date": item.lesson_date,
                    "existing_lesson_id": item.existing_lesson_id,
                    "existing_batch_id": item.existing_batch_id,
                }
                for item in (persisted.skipped_duplicates or [])
            ],
        }
    except HTTPException:
        raise
    except Exception as exc:
        raise HTTPException(status_code=400, detail=f"Import draft fallito: {exc}") from exc
    finally:
        if temp_path:
            try:
                os.unlink(temp_path)
            except OSError:
                pass


@app.get("/api/attendance/import-batches")
async def attendance_import_batches(scope: str = "open"):
    repository = PostgresAttendanceDraftQueryRepository()
    try:
        batches = repository.list_batches(limit=60, scope=scope)
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc
    return JSONResponse({
        "batches": [
            {
                "id": batch.id,
                "source_system": batch.source_system,
                "source_file_name": batch.source_file_name,
                "status": batch.status,
                "created_at": batch.created_at.isoformat(),
                "lessons_count": batch.lessons_count,
                "participants_count": batch.participants_count,
            }
            for batch in batches
        ]
    }, headers={"Cache-Control": "no-store, no-cache, must-revalidate"})


@app.get("/api/attendance/import-batches/{batch_id}")
async def attendance_import_batch_detail(batch_id: int):
    repository = PostgresAttendanceDraftQueryRepository()
    try:
        detail = repository.get_batch_detail(batch_id)
    except LookupError as exc:
        raise HTTPException(status_code=404, detail=str(exc)) from exc

    return JSONResponse({
        "batch": {
            "id": detail.batch.id,
            "source_system": detail.batch.source_system,
            "source_file_name": detail.batch.source_file_name,
            "status": detail.batch.status,
            "created_at": detail.batch.created_at.isoformat(),
            "lessons_count": detail.batch.lessons_count,
            "participants_count": detail.batch.participants_count,
        },
        "lessons": [
            {
                "id": lesson.id,
                "course_name": lesson.course_name,
                "lesson_date": lesson.lesson_date,
                "source_meeting_id": lesson.source_meeting_id,
                "status": lesson.status,
                "is_ignored": lesson.is_ignored,
                "threshold_ratio": lesson.threshold_ratio,
                "summary": lesson.summary,
            }
            for lesson in detail.lessons
        ],
    }, headers={"Cache-Control": "no-store, no-cache, must-revalidate"})


@app.get("/api/attendance/lessons/{lesson_id}")
async def attendance_lesson_detail(lesson_id: int):
    repository = PostgresAttendanceDraftQueryRepository()
    try:
        lesson = repository.get_lesson_detail(lesson_id)
    except LookupError as exc:
        raise HTTPException(status_code=404, detail=str(exc)) from exc

    source_segment_groups = _build_lesson_source_groups(repository, lesson_id)
    return JSONResponse({
        "lesson": {
            "id": lesson.id,
            "import_batch_id": lesson.import_batch_id,
            "course_name": lesson.course_name,
            "lesson_date": lesson.lesson_date,
            "source_meeting_id": lesson.source_meeting_id,
            "status": lesson.status,
            "is_ignored": lesson.is_ignored,
            "threshold_ratio": lesson.threshold_ratio,
            "meeting_start_at": lesson.meeting_start_at,
            "meeting_end_at": lesson.meeting_end_at,
            "effective_start_at": lesson.effective_start_at,
            "break_point_at": lesson.break_point_at,
            "effective_end_at": lesson.effective_end_at,
            "break_source": lesson.break_source,
            "effective_start_source": lesson.effective_start_source,
            "effective_end_source": lesson.effective_end_source,
            "warnings": lesson.warnings,
            "diagnostics": lesson.diagnostics,
            "summary": lesson.summary,
            "participants": [
                {
                    "id": participant.id,
                    "participant_key": participant.participant_key,
                    "canonical_full_name": participant.canonical_full_name,
                    "raw_full_name": participant.raw_full_name,
                    "email": participant.email,
                    "segment_count": participant.segment_count,
                    "minutes_first_half": participant.minutes_first_half,
                    "minutes_second_half": participant.minutes_second_half,
                    "duration_first_half": participant.duration_first_half,
                    "duration_second_half": participant.duration_second_half,
                    "total_minutes": participant.total_minutes,
                    "calculated_presence_status": participant.calculated_presence_status,
                    "manual_override_presence_status": participant.manual_override_presence_status,
                    "final_presence_status": participant.final_presence_status,
                    "presence_source": participant.presence_source,
                    "flags": participant.flags,
                    "metadata": participant.metadata,
                    "source_details": source_segment_groups.get(participant.participant_key, []),
                }
                for participant in lesson.participants
            ],
            "review_actions": [
                {
                    "id": action.id,
                    "lesson_id": action.lesson_id,
                    "participant_id": action.participant_id,
                    "action_type": action.action_type,
                    "payload": action.payload,
                    "created_by": action.created_by,
                    "created_at": action.created_at,
                    "applied_at": action.applied_at,
                    "is_applied": action.is_applied,
                    "notes": action.notes,
                }
                for action in lesson.review_actions
            ],
        }
    }, headers={"Cache-Control": "no-store, no-cache, must-revalidate"})


def _build_lesson_source_groups(repository: PostgresAttendanceDraftQueryRepository, lesson_id: int) -> dict[str, list[dict]]:
    source_segments = repository.get_lesson_source_segments(lesson_id)
    if not source_segments:
        return {}

    name_alias_map, email_alias_map = _load_identity_alias_maps(PostgresAttendanceIdentityAliasRepository())
    by_participant_key: dict[str, dict[tuple[str, str], dict]] = {}

    for segment in source_segments:
        canonical_full_name, canonical_email = _apply_identity_alias_maps(
            segment.observed_full_name,
            segment.observed_email,
            name_alias_map,
            email_alias_map,
        )
        participant_key = (canonical_email or "").strip().lower() or canonical_full_name.lower()
        raw_name = (segment.observed_full_name or canonical_full_name).strip()
        raw_email = (segment.observed_email or "").strip()
        source_key = (raw_name.casefold(), raw_email.casefold())
        grouped_sources = by_participant_key.setdefault(participant_key, {})
        source_entry = grouped_sources.setdefault(
            source_key,
            {
                "raw_full_name": raw_name,
                "email": raw_email or None,
                "segments": [],
            },
        )
        source_entry["segments"].append((segment.join_time, segment.leave_time))

    return {
        participant_key: list(grouped_sources.values())
        for participant_key, grouped_sources in by_participant_key.items()
    }


@app.post("/api/attendance/lessons/{lesson_id}/review-actions")
async def attendance_create_review_action(lesson_id: int, payload: dict):
    action_type = str(payload.get("action_type") or "").strip()
    action_payload = payload.get("payload") or {}
    created_by = str(payload.get("created_by") or "drafts-ui").strip() or "drafts-ui"
    notes = payload.get("notes")
    participant_id = payload.get("participant_id")
    query_repository = PostgresAttendanceDraftQueryRepository()

    if action_type in {"set_effective_start", "set_break_point", "set_effective_end"}:
        lesson = query_repository.get_lesson_detail(lesson_id)
        has_segments = all(
            isinstance(participant.metadata.get("segments"), list) and participant.metadata.get("segments")
            for participant in lesson.participants
        )
        if not has_segments:
            raise HTTPException(
                status_code=400,
                detail="Questa lezione arriva da un import vecchio senza segmenti grezzi: reimporta il batch per correggere inizio, pausa o fine.",
            )

    service = AttendanceReviewActionService(PostgresAttendanceReviewActionRepository())
    try:
        action = service.create_lesson_review_action(
            lesson_id,
            action_type,
            action_payload,
            created_by=created_by,
            notes=notes,
            participant_id=int(participant_id) if participant_id is not None else None,
        )
        recalculated_lesson = AttendanceDraftRecalculationService(
            query_repository,
            PostgresAttendanceDraftMutationRepository(),
            PostgresAttendanceIdentityAliasRepository(),
        ).recalculate_lesson(
            lesson_id,
            prefer_original_baseline=True,
        )
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc
    except Exception as exc:
        raise HTTPException(status_code=400, detail=f"Creazione correzione fallita: {exc}") from exc

    return {
        "action": {
            "id": action.id,
            "lesson_id": action.lesson_id,
            "participant_id": action.participant_id,
            "action_type": action.action_type,
            "payload": action.payload,
            "created_by": action.created_by,
            "created_at": action.created_at,
            "applied_at": action.applied_at,
            "is_applied": action.is_applied,
            "notes": action.notes,
        },
        "lesson_id": recalculated_lesson.id,
    }


@app.post("/api/attendance/lessons/{lesson_id}/recalculate")
async def attendance_recalculate_lesson(lesson_id: int):
    try:
        lesson = AttendanceDraftRecalculationService(
            PostgresAttendanceDraftQueryRepository(),
            PostgresAttendanceDraftMutationRepository(),
            PostgresAttendanceIdentityAliasRepository(),
        ).recalculate_lesson(lesson_id, prefer_original_baseline=True)
    except LookupError as exc:
        raise HTTPException(status_code=404, detail=str(exc)) from exc
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc
    except Exception as exc:
        raise HTTPException(status_code=400, detail=f"Ricalcolo lezione fallito: {exc}") from exc
    return {
        "lesson_id": lesson.id,
        "recalculated": True,
        "summary": lesson.summary,
    }


@app.post("/api/attendance/review-actions/{action_id}/delete")
async def attendance_delete_review_action(action_id: int):
    service = AttendanceReviewActionService(PostgresAttendanceReviewActionRepository())
    try:
        lesson_id = service.delete_lesson_review_action(action_id)
        recalculated_lesson = AttendanceDraftRecalculationService(
            PostgresAttendanceDraftQueryRepository(),
            PostgresAttendanceDraftMutationRepository(),
            PostgresAttendanceIdentityAliasRepository(),
        ).recalculate_lesson(lesson_id, prefer_original_baseline=True)
    except LookupError as exc:
        raise HTTPException(status_code=404, detail=str(exc)) from exc
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc
    except Exception as exc:
        raise HTTPException(status_code=400, detail=f"Cancellazione correzione fallita: {exc}") from exc
    return {
        "action_id": action_id,
        "lesson_id": recalculated_lesson.id,
        "deleted": True,
    }


@app.post("/api/attendance/lessons/{lesson_id}/ignore")
async def attendance_set_lesson_ignored(lesson_id: int, payload: dict):
    is_ignored = bool(payload.get("is_ignored"))
    service = AttendanceLessonStateService(PostgresAttendanceDraftMutationRepository())
    try:
        service.set_lesson_ignored(lesson_id, is_ignored=is_ignored)
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc
    return {"lesson_id": lesson_id, "is_ignored": is_ignored}


@app.post("/api/attendance/lessons/{lesson_id}/status")
async def attendance_set_lesson_status(lesson_id: int, payload: dict):
    status = str(payload.get("status") or "").strip()
    service = AttendanceLessonStateService(PostgresAttendanceDraftMutationRepository())
    try:
        service.set_lesson_status(lesson_id, status=status)
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc
    return {"lesson_id": lesson_id, "status": status}


@app.post("/api/attendance/lessons/{lesson_id}/delete")
async def attendance_delete_lesson(lesson_id: int):
    service = AttendanceLessonStateService(PostgresAttendanceDraftMutationRepository())
    try:
        service.delete_lesson(lesson_id)
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc
    except LookupError as exc:
        raise HTTPException(status_code=404, detail=str(exc)) from exc
    return {"lesson_id": lesson_id, "deleted": True}


@app.post("/api/attendance/lessons/{lesson_id}/split")
async def attendance_split_lesson(lesson_id: int, payload: dict):
    first_end_at = str(payload.get("first_end_at") or "").strip()
    second_start_at = str(payload.get("second_start_at") or "").strip()
    service = AttendanceLessonSplitService(
        PostgresAttendanceDraftQueryRepository(),
        PostgresAttendanceDraftMutationRepository(),
        PostgresAttendanceIdentityAliasRepository(),
    )
    try:
        result = service.split_lesson(
            lesson_id,
            first_end_at=first_end_at,
            second_start_at=second_start_at,
        )
    except LookupError as exc:
        raise HTTPException(status_code=404, detail=str(exc)) from exc
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc
    except Exception as exc:
        raise HTTPException(status_code=400, detail=f"Split lezione fallito: {exc}") from exc
    return {
        "original_lesson_id": result.original_lesson_id,
        "first_lesson_id": result.first_lesson_id,
        "second_lesson_id": result.second_lesson_id,
        "first_participants_count": result.first_participants_count,
        "second_participants_count": result.second_participants_count,
    }


@app.post("/api/attendance/import-batches/{batch_id}/delete")
async def attendance_delete_import_batch(batch_id: int):
    service = AttendanceLessonStateService(PostgresAttendanceDraftMutationRepository())
    try:
        service.delete_batch(batch_id)
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc
    except LookupError as exc:
        raise HTTPException(status_code=404, detail=str(exc)) from exc
    return {"batch_id": batch_id, "deleted": True}


@app.post("/api/attendance/identity-aliases")
async def attendance_create_identity_alias(payload: dict):
    _bootstrap_identity_aliases_if_needed()
    lesson_id = payload.get("lesson_id")
    canonical_participant_id = payload.get("canonical_participant_id")
    alias_participant_id = payload.get("alias_participant_id")
    canonical_full_name = str(payload.get("canonical_full_name") or "").strip()
    canonical_email = str(payload.get("canonical_email") or "").strip() or None
    alias_full_name = str(payload.get("alias_full_name") or "").strip()
    alias_email = str(payload.get("alias_email") or "").strip() or None
    created_by = str(payload.get("created_by") or "drafts-ui").strip() or "drafts-ui"
    notes = payload.get("notes")
    service = AttendanceIdentityAliasService(PostgresAttendanceIdentityAliasRepository())
    rebuilt_lesson = None
    identity_sync = None
    identity_sync_error = None
    try:
        alias = service.merge_participants(
            canonical_full_name=canonical_full_name,
            canonical_email=canonical_email,
            alias_full_name=alias_full_name,
            alias_email=alias_email,
            created_by=created_by,
            notes=notes,
        )
        if lesson_id is not None:
            rebuilt_lesson = AttendanceLessonIdentityRebuildService(
                PostgresAttendanceDraftQueryRepository(),
                PostgresAttendanceDraftMutationRepository(),
                PostgresAttendanceIdentityAliasRepository(),
            ).rebuild_lesson_with_current_aliases_and_hint(
                int(lesson_id),
                canonical_participant_id=int(canonical_participant_id) if canonical_participant_id is not None else None,
                alias_participant_id=int(alias_participant_id) if alias_participant_id is not None else None,
                forced_canonical_full_name=canonical_full_name,
                forced_canonical_email=canonical_email,
            )
        try:
            sync_result = PostgresAttendanceIdentityRepository().sync_alias_identity(alias.id)
            identity_sync = {
                "alias_id": sync_result.alias_id,
                "identity_id": sync_result.identity_id,
                "identity_key": sync_result.identity_key,
                "identity_created": sync_result.identity_created,
                "alias_identity_id": sync_result.alias_identity_id,
                "alias_identity_deactivated": sync_result.alias_identity_deactivated,
            }
        except Exception as exc:
            identity_sync_error = str(exc)
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc
    except Exception as exc:
        raise HTTPException(status_code=400, detail=f"Creazione alias fallita: {exc}") from exc

    return JSONResponse({
        "alias": {
            "id": alias.id,
            "canonical_full_name": alias.canonical_full_name,
            "canonical_email": alias.canonical_email,
            "alias_value": alias.alias_value,
            "alias_type": alias.alias_type,
            "identity_id": identity_sync["identity_id"] if identity_sync else alias.identity_id,
            "created_by": alias.created_by,
            "created_at": alias.created_at.isoformat(),
            "is_active": alias.is_active,
            "notes": alias.notes,
        }
        ,
        "lesson_id": int(lesson_id) if lesson_id is not None else None,
        "lesson_summary": rebuilt_lesson.summary if rebuilt_lesson is not None else None,
        "participants_count": len(rebuilt_lesson.participants) if rebuilt_lesson is not None else None,
        "identity_sync": identity_sync,
        "identity_sync_error": identity_sync_error,
    }, headers={"Cache-Control": "no-store, no-cache, must-revalidate"})


@app.get("/api/attendance/identity-aliases")
async def attendance_list_identity_aliases():
    _bootstrap_identity_aliases_if_needed()
    repository = PostgresAttendanceIdentityAliasRepository()
    aliases = repository.list_active_aliases()
    return JSONResponse({
        "aliases": [
            {
                "id": alias.id,
                "canonical_full_name": alias.canonical_full_name,
                "canonical_email": alias.canonical_email,
                "alias_value": alias.alias_value,
                "alias_type": alias.alias_type,
                "identity_id": alias.identity_id,
                "created_by": alias.created_by,
                "created_at": alias.created_at.isoformat(),
                "is_active": alias.is_active,
                "notes": alias.notes,
            }
            for alias in aliases
        ]
    }, headers={"Cache-Control": "no-store, no-cache, must-revalidate"})


@app.get("/api/attendance/identity-candidates")
async def attendance_search_identity_candidates(q: str = "", limit: int = 30):
    repository = PostgresAttendanceDraftQueryRepository()
    candidates = repository.search_identity_candidates(q, limit=limit)
    return JSONResponse({
        "candidates": [
            {
                "canonical_full_name": candidate.canonical_full_name,
                "email": candidate.email,
                "appearances_count": candidate.appearances_count,
                "lessons_count": candidate.lessons_count,
                "last_seen_at": candidate.last_seen_at,
            }
            for candidate in candidates
        ]
    }, headers={"Cache-Control": "no-store, no-cache, must-revalidate"})


@app.get("/api/attendance/identities")
async def attendance_list_identities(limit: int = 500):
    repository = PostgresAttendanceIdentityRepository()
    identities = repository.list_identities(limit=limit)
    return JSONResponse({
        "total_visible": len(identities),
        "identities": [
            {
                "id": identity.id,
                "identity_key": identity.identity_key,
                "display_name": identity.display_name,
                "email": identity.email,
                "is_active": identity.is_active,
            }
            for identity in identities
        ],
    }, headers={"Cache-Control": "no-store, no-cache, must-revalidate"})


@app.post("/api/attendance/identities/rebuild")
async def attendance_rebuild_identities():
    repository = PostgresAttendanceIdentityRepository()
    try:
        result = repository.rebuild_from_participants()
    except Exception as exc:
        raise HTTPException(status_code=400, detail=f"Ricostruzione identità fallita: {exc}") from exc
    return JSONResponse({
        "source_identities": result.source_identities,
        "rows_upserted": result.rows_upserted,
        "identities_count": result.identities_count,
    }, headers={"Cache-Control": "no-store, no-cache, must-revalidate"})


@app.post("/api/attendance/identities/{identity_id}/deactivate")
async def attendance_deactivate_identity(identity_id: int):
    repository = PostgresAttendanceIdentityRepository()
    try:
        repository.deactivate_identity(identity_id)
    except LookupError as exc:
        raise HTTPException(status_code=404, detail=str(exc)) from exc
    except Exception as exc:
        raise HTTPException(status_code=400, detail=f"Disattivazione identità fallita: {exc}") from exc
    return JSONResponse(
        {"identity_id": identity_id, "is_active": False},
        headers={"Cache-Control": "no-store, no-cache, must-revalidate"},
    )


@app.post("/api/attendance/identities/{identity_id}/display-name")
async def attendance_update_identity_display_name(identity_id: int, payload: dict):
    display_name = str(payload.get("display_name") or "").strip()
    repository = PostgresAttendanceIdentityRepository()
    try:
        identity = repository.update_display_name(identity_id, display_name)
    except LookupError as exc:
        raise HTTPException(status_code=404, detail=str(exc)) from exc
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc
    except Exception as exc:
        raise HTTPException(status_code=400, detail=f"Aggiornamento nome identità fallito: {exc}") from exc
    return JSONResponse(
        {
            "id": identity.id,
            "identity_key": identity.identity_key,
            "display_name": identity.display_name,
            "email": identity.email,
            "is_active": identity.is_active,
        },
        headers={"Cache-Control": "no-store, no-cache, must-revalidate"},
    )


@app.post("/api/attendance/identity-aliases/{alias_id}/sync-identity")
async def attendance_sync_identity_alias(alias_id: int):
    repository = PostgresAttendanceIdentityRepository()
    try:
        result = repository.sync_alias_identity(alias_id)
    except LookupError as exc:
        raise HTTPException(status_code=404, detail=str(exc)) from exc
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc
    except Exception as exc:
        raise HTTPException(status_code=400, detail=f"Sync alias-identità fallito: {exc}") from exc
    return JSONResponse(
        {
            "alias_id": result.alias_id,
            "identity_id": result.identity_id,
            "identity_key": result.identity_key,
            "identity_created": result.identity_created,
            "alias_identity_id": result.alias_identity_id,
            "alias_identity_deactivated": result.alias_identity_deactivated,
        },
        headers={"Cache-Control": "no-store, no-cache, must-revalidate"},
    )


@app.post("/api/attendance/identity-aliases/rebuild-all")
async def attendance_rebuild_all_identity_aliases():
    _bootstrap_identity_aliases_if_needed()
    try:
        result = AttendanceLessonIdentityRebuildService(
            PostgresAttendanceDraftQueryRepository(),
            PostgresAttendanceDraftMutationRepository(),
            PostgresAttendanceIdentityAliasRepository(),
        ).rebuild_all_lessons_with_current_aliases()
    except Exception as exc:
        raise HTTPException(status_code=400, detail=f"Rebuild identità fallito: {exc}") from exc
    return JSONResponse(result, headers={"Cache-Control": "no-store, no-cache, must-revalidate"})


@app.get("/api/attendance/instructors")
async def attendance_list_instructors():
    repository = PostgresAttendanceInstructorRepository()
    instructors = repository.list_instructors()
    return JSONResponse(
        {
            "instructors": [
                {
                    "id": instructor.id,
                    "instructor_name": instructor.instructor_name,
                    "alias_of_id": instructor.alias_of_id,
                    "canonical_name": instructor.canonical_name,
                    "notes": instructor.notes,
                    "created_at": instructor.created_at.isoformat(),
                    "updated_at": instructor.updated_at.isoformat(),
                }
                for instructor in instructors
            ],
        },
        headers={"Cache-Control": "no-store, no-cache, must-revalidate"},
    )


@app.post("/api/attendance/instructors")
async def attendance_create_instructor(payload: dict):
    instructor_name = " ".join(str(payload.get("instructor_name") or "").strip().split())
    raw_alias_of_id = payload.get("alias_of_id")
    alias_of_id = None
    if raw_alias_of_id not in (None, ""):
        try:
            alias_of_id = int(raw_alias_of_id)
        except (TypeError, ValueError) as exc:
            raise HTTPException(status_code=400, detail="alias_of_id must be empty or an integer.") from exc
    notes = str(payload.get("notes") or "").strip() or None
    if not instructor_name:
        raise HTTPException(status_code=400, detail="instructor_name is required.")

    repository = PostgresAttendanceInstructorRepository()
    try:
        instructor = repository.create_instructor(
            instructor_name=instructor_name,
            alias_of_id=alias_of_id,
            notes=notes,
        )
    except LookupError as exc:
        raise HTTPException(status_code=404, detail=str(exc)) from exc
    except Exception as exc:
        raise HTTPException(status_code=400, detail=f"Salvataggio docente fallito: {exc}") from exc

    return JSONResponse(
        {
            "instructor": {
                "id": instructor.id,
                "instructor_name": instructor.instructor_name,
                "alias_of_id": instructor.alias_of_id,
                "canonical_name": instructor.canonical_name,
                "notes": instructor.notes,
                "created_at": instructor.created_at.isoformat(),
                "updated_at": instructor.updated_at.isoformat(),
            },
        },
        headers={"Cache-Control": "no-store, no-cache, must-revalidate"},
    )


@app.get("/api/attendance/school-records")
async def attendance_school_records():
    repository = PostgresAttendanceDraftQueryRepository()
    records = repository.list_school_attendance_records()
    return JSONResponse(
        {
            "records": [
                {
                    "lesson_id": record.lesson_id,
                    "course_name": record.course_name,
                    "lesson_date": record.lesson_date,
                    "topic": record.topic,
                    "canonical_full_name": record.canonical_full_name,
                    "email": record.email,
                    "final_presence_status": record.final_presence_status,
                    "total_minutes": record.total_minutes,
                    "expected_lessons_count": record.expected_lessons_count,
                    "expected_lessons_source": record.expected_lessons_source,
                }
                for record in records
            ]
        },
        headers={"Cache-Control": "no-store, no-cache, must-revalidate"},
    )


@app.get("/api/attendance/school-record-source")
async def attendance_school_record_source(lesson_id: int, canonical_full_name: str, email: str = ""):
    repository = PostgresAttendanceDraftQueryRepository()
    lesson = repository.get_lesson_detail(lesson_id)
    if lesson.status != "official" or lesson.is_ignored:
        raise HTTPException(status_code=404, detail="Lesson official non trovata.")

    name_alias_map, email_alias_map = _load_identity_alias_maps(PostgresAttendanceIdentityAliasRepository())
    resolved_name, resolved_email = _apply_identity_alias_maps(canonical_full_name, email, name_alias_map, email_alias_map)
    participant_key = (resolved_email or "").strip().lower() or resolved_name.lower()

    groups = _build_lesson_source_groups(repository, lesson_id)
    sources = groups.get(participant_key, [])
    if not sources:
        # Fallback conservativo per dati storici: se l'email non basta, prova col nome canonico.
        requested_name_key = resolved_name.strip().casefold()
        sources = [
            source
            for grouped_sources in groups.values()
            for source in grouped_sources
            if str(source.get("raw_full_name") or "").strip().casefold() == requested_name_key
        ]

    return JSONResponse(
        {
            "lesson": {
                "id": lesson.id,
                "import_batch_id": lesson.import_batch_id,
                "course_name": lesson.course_name,
                "lesson_date": lesson.lesson_date,
                "meeting_start_at": lesson.meeting_start_at,
            },
            "participant": {
                "canonical_full_name": resolved_name,
                "email": resolved_email or None,
            },
            "sources": [
                {
                    "raw_full_name": source["raw_full_name"],
                    "email": source["email"],
                    "segments": source["segments"],
                }
                for source in sources
            ],
        },
        headers={"Cache-Control": "no-store, no-cache, must-revalidate"},
    )


@app.get("/api/attendance/course-catalog")
async def attendance_course_catalog():
    repository = PostgresAttendanceCourseCatalogRepository()
    editions = repository.list_catalog()
    logical_courses = repository.list_logical_courses()
    return JSONResponse(
        {
            "summary": {
                "logical_courses": len(logical_courses),
                "editions": len(editions),
                "unassigned_editions": sum(edition["logical_course"] is None for edition in editions),
                "identifiers": sum(
                    len(values)
                    for edition in editions
                    for values in edition["identifiers"].values()
                ) + sum(len(course["identifiers"]) for course in logical_courses),
            },
            "logical_courses": logical_courses,
            "editions": editions,
        },
        headers={"Cache-Control": "no-store, no-cache, must-revalidate"},
    )


@app.put("/api/attendance/course-catalog/editions/{edition_id}/logical-course")
async def attendance_assign_catalog_logical_course(edition_id: int, payload: dict):
    course_code = " ".join(str(payload.get("course_code") or "").strip().split())
    if len(course_code) > 120:
        raise HTTPException(status_code=400, detail="course_code must be at most 120 characters.")

    repository = PostgresAttendanceCourseCatalogRepository()
    logical_course = repository.assign_logical_course(edition_id, course_code or None)
    if course_code and logical_course is None:
        raise HTTPException(status_code=404, detail="Catalog edition not found.")
    if not course_code and logical_course is None:
        editions = repository.list_catalog()
        if not any(edition["id"] == edition_id for edition in editions):
            raise HTTPException(status_code=404, detail="Catalog edition not found.")
    return JSONResponse(
        {"edition_id": edition_id, "logical_course": logical_course},
        headers={"Cache-Control": "no-store, no-cache, must-revalidate"},
    )


@app.delete("/api/attendance/course-catalog/editions/{edition_id}")
async def attendance_delete_catalog_edition(edition_id: int):
    repository = PostgresAttendanceCourseCatalogRepository()
    if not repository.delete_edition(edition_id):
        raise HTTPException(status_code=404, detail="Catalog edition not found.")
    return Response(status_code=204)


@app.post("/api/attendance/course-catalog/logical-courses/{course_id}/identifiers")
async def attendance_add_logical_course_identifier(course_id: int, payload: dict):
    identifier_type = str(payload.get("identifier_type") or "").strip()
    identifier_value = " ".join(str(payload.get("identifier_value") or "").strip().split())
    allowed_types = {"attendance_course_name", "zoom_meeting_id"}
    if identifier_type not in allowed_types:
        raise HTTPException(status_code=400, detail="Unsupported logical course identifier type.")
    if not identifier_value:
        raise HTTPException(status_code=400, detail="identifier_value is required.")
    if len(identifier_value) > 500:
        raise HTTPException(status_code=400, detail="identifier_value must be at most 500 characters.")

    repository = PostgresAttendanceCourseCatalogRepository()
    identifier = repository.add_logical_course_identifier(course_id, identifier_type, identifier_value)
    if identifier is None:
        raise HTTPException(status_code=404, detail="Logical course not found.")
    return JSONResponse(
        {"course_id": course_id, "identifier": identifier},
        headers={"Cache-Control": "no-store, no-cache, must-revalidate"},
    )


@app.delete("/api/attendance/course-catalog/logical-courses/{course_id}/identifiers/{identifier_id}")
async def attendance_delete_logical_course_identifier(course_id: int, identifier_id: int):
    repository = PostgresAttendanceCourseCatalogRepository()
    if not repository.delete_logical_course_identifier(course_id, identifier_id):
        raise HTTPException(status_code=404, detail="Manual logical course identifier not found.")
    return Response(status_code=204)


@app.post("/api/attendance/course-catalog/import-google")
async def attendance_import_course_catalog_from_google():
    reader = GoogleCourseCatalogReader(
        spreadsheet_id=ATTENDANCE_GOOGLE_SPREADSHEET_ID,
        sheet_name=ATTENDANCE_GOOGLE_COURSES_SHEET,
        service_account_json=GOOGLE_SERVICE_ACCOUNT_JSON,
        service_account_file=GOOGLE_SERVICE_ACCOUNT_FILE,
    )
    service = AttendanceCourseCatalogImportService(
        PostgresAttendanceCourseCatalogRepository(),
        reader,
    )
    try:
        result = service.import_from_google()
    except ValueError as exc:
        raise HTTPException(status_code=503, detail=str(exc)) from exc
    except RuntimeError as exc:
        raise HTTPException(status_code=503, detail=str(exc)) from exc
    except httpx.HTTPStatusError as exc:
        status_code = exc.response.status_code
        if status_code in {401, 403, 404}:
            detail = "Google non consente di leggere lo spreadsheet configurato. Verificare ID e condivisione."
        else:
            detail = f"Google Sheets ha risposto con errore HTTP {status_code}."
        raise HTTPException(status_code=502, detail=detail) from exc
    except httpx.HTTPError as exc:
        raise HTTPException(status_code=502, detail="Google Sheets non e' raggiungibile.") from exc

    return JSONResponse(
        {
            "rows_read": result.rows_read,
            "created": result.created,
            "updated": result.updated,
            "unchanged": result.unchanged,
            "skipped": result.skipped,
            "warnings": result.warnings,
        },
        headers={"Cache-Control": "no-store, no-cache, must-revalidate"},
    )


@app.post("/api/attendance/lessons/import-legacy-topics")
async def attendance_import_legacy_lesson_topics(file: UploadFile = File(...), apply: bool = Form(False)):
    content = await file.read()
    if len(content) > 1_000_000:
        raise HTTPException(status_code=413, detail="Il CSV supera il limite di 1 MB.")
    try:
        rows, parse_issues = parse_legacy_lesson_topics_csv(content)
        result = PostgresAttendanceLegacyTopicRepository().import_rows(rows, apply=apply)
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc
    for issue in parse_issues:
        reason = issue["reason"]
        result["counts"][reason] = result["counts"].get(reason, 0) + 1
    result["rows_read"] += len(parse_issues)
    result["details"] = sorted(result["details"] + parse_issues, key=lambda item: item["row"])
    return JSONResponse(result, headers={"Cache-Control": "no-store, no-cache, must-revalidate"})


@app.post("/api/attendance/lessons/import-google-enrichment")
async def attendance_import_lesson_enrichment_from_google():
    reader = GoogleLessonSheetReader(
        spreadsheet_id=ATTENDANCE_GOOGLE_SPREADSHEET_ID,
        sheet_name=ATTENDANCE_GOOGLE_LESSONS_SHEET,
        service_account_json=GOOGLE_SERVICE_ACCOUNT_JSON,
        service_account_file=GOOGLE_SERVICE_ACCOUNT_FILE,
    )
    try:
        rows, parse_warnings = reader.read_rows()
        result = PostgresAttendanceLessonEnrichmentRepository().import_google_rows(rows, parse_warnings)
    except ValueError as exc:
        raise HTTPException(status_code=503, detail=str(exc)) from exc
    except RuntimeError as exc:
        raise HTTPException(status_code=503, detail=str(exc)) from exc
    except httpx.HTTPStatusError as exc:
        status_code = exc.response.status_code
        if status_code in {401, 403, 404}:
            detail = "Google non consente di leggere il foglio Lezioni configurato."
        else:
            detail = f"Google Sheets ha risposto con errore HTTP {status_code}."
        raise HTTPException(status_code=502, detail=detail) from exc
    except httpx.HTTPError as exc:
        raise HTTPException(status_code=502, detail="Google Sheets non e' raggiungibile.") from exc

    return JSONResponse(
        {
            "rows_read": result.rows_read,
            "matched": result.matched,
            "updated": result.updated,
            "unchanged": result.unchanged,
            "missing_catalog_mapping": result.missing_catalog_mapping,
            "missing_attendance_lesson": result.missing_attendance_lesson,
            "ambiguous": result.ambiguous,
            "skipped": result.skipped,
            "warnings": result.warnings,
        },
        headers={"Cache-Control": "no-store, no-cache, must-revalidate"},
    )


@app.get("/api/attendance/school-courses")
async def attendance_school_courses():
    repository = PostgresAttendanceDraftQueryRepository()
    courses = repository.list_school_course_overview()
    total_lessons = sum(len(course.lessons) for course in courses)
    total_records = sum(lesson.total_records for course in courses for lesson in course.lessons)
    total_expected_lessons = sum(course.expected_lessons_count for course in courses)
    return JSONResponse(
        {
            "summary": {
                "courses": len(courses),
                "lessons": total_lessons,
                "expected_lessons": total_expected_lessons,
                "records": total_records,
            },
            "courses": [
                {
                    "course_name": course.course_name,
                    "expected_lessons_count": course.expected_lessons_count,
                    "expected_lessons_source": course.expected_lessons_source,
                    "lessons": [
                        {
                            "lesson_id": lesson.lesson_id,
                            "course_name": lesson.course_name,
                            "lesson_date": lesson.lesson_date,
                            "source_meeting_id": lesson.source_meeting_id,
                            "total_records": lesson.total_records,
                            "presente_count": lesson.presente_count,
                            "prima_meta_count": lesson.prima_meta_count,
                            "seconda_meta_count": lesson.seconda_meta_count,
                            "assente_count": lesson.assente_count,
                            "external_lesson_id": lesson.external_lesson_id,
                            "topic": lesson.topic,
                            "planned_event_title": lesson.planned_event_title,
                            "planned_home_recipient_key": lesson.planned_home_recipient_key,
                            "planned_match_method": lesson.planned_match_method,
                        }
                        for lesson in course.lessons
                    ],
                }
                for course in courses
            ],
        },
        headers={"Cache-Control": "no-store, no-cache, must-revalidate"},
    )


@app.get("/api/attendance/absences")
def attendance_absence_overview():
    repository = PostgresAttendanceDraftQueryRepository()
    def is_optional(label: str | None) -> bool:
        name = " ".join(re.findall(r"\w+", (label or "").casefold().replace("_", " ")))
        return bool(re.match(r"^(?:sabato in pratica|riunione assistenti)\b", name)) or bool(
            re.fullmatch(r"sabato(?: \d+)*", name)
        )

    recent_lessons = {}
    for course in repository.list_school_course_overview():
        if is_optional(course.course_name):
            continue
        lessons = [
            lesson for lesson in course.lessons
            if not is_optional(lesson.topic) and not is_optional(lesson.planned_event_title)
        ]
        if lessons:
            recent_lessons[course.course_name] = lessons[-20:]
    course_names = sorted(
        recent_lessons,
        key=lambda name: recent_lessons[name][-1].lesson_date,
        reverse=True,
    )
    recent_ids = {lesson.lesson_id for lessons in recent_lessons.values() for lesson in lessons}
    name_aliases, email_aliases = _load_identity_alias_maps(PostgresAttendanceIdentityAliasRepository())
    status_rank = {"assente": 0, "prima_meta": 1, "seconda_meta": 2, "presente": 3}
    students_by_course = {}
    for record in repository.list_school_attendance_records():
        if record.lesson_id not in recent_ids:
            continue
        name, _ = _apply_identity_alias_maps(
            record.canonical_full_name, record.email, name_aliases, email_aliases,
        )
        students = students_by_course.setdefault(record.course_name, {})
        student = students.setdefault(_normalize_identity_key(name), {"name": name, "statuses": {}})
        statuses = student["statuses"]
        status = record.final_presence_status
        if status_rank[status] >= status_rank[statuses.get(record.lesson_id, "assente")]:
            statuses[record.lesson_id] = status

    return JSONResponse(
        {"courses": [
            {
                "name": course_name,
                "lessons": [
                    {"id": lesson.lesson_id, "date": lesson.lesson_date, "topic": lesson.topic}
                    for lesson in recent_lessons[course_name]
                ],
                "students": [
                    student for student in students_by_course.get(course_name, {}).values()
                    if any(status != "assente" for status in student["statuses"].values())
                ],
            }
            for course_name in course_names
        ]},
        headers={"Cache-Control": "no-store, no-cache, must-revalidate"},
    )


@app.get("/api/attendance/manual-presence-targets")
async def attendance_manual_presence_targets():
    repository = PostgresAttendanceDraftQueryRepository()
    courses = repository.list_school_course_overview()
    return JSONResponse(
        {
            "courses": [
                {
                    "course_name": course.course_name,
                    "lessons": [
                        {
                            "lesson_id": lesson.lesson_id,
                            "lesson_date": lesson.lesson_date,
                            "source_meeting_id": lesson.source_meeting_id,
                            "total_records": lesson.total_records,
                        }
                        for lesson in course.lessons
                    ],
                }
                for course in courses
            ],
        },
        headers={"Cache-Control": "no-store, no-cache, must-revalidate"},
    )


@app.post("/api/attendance/courses/expected-lessons")
async def attendance_set_course_expected_lessons(payload: dict):
    course_name = str(payload.get("course_name") or "")
    raw_value = payload.get("expected_lessons_count")
    expected_lessons_count = None
    if raw_value is not None and raw_value != "":
        try:
            expected_lessons_count = int(raw_value)
        except (TypeError, ValueError) as exc:
            raise HTTPException(status_code=400, detail="expected_lessons_count must be a positive integer or empty.") from exc

    service = AttendanceCourseConfigService(PostgresAttendanceDraftMutationRepository())
    try:
        service.set_expected_lessons_count(course_name, expected_lessons_count)
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc
    except Exception as exc:
        raise HTTPException(status_code=400, detail=f"Aggiornamento corso fallito: {exc}") from exc

    return JSONResponse(
        {
            "course_name": course_name,
            "expected_lessons_count": expected_lessons_count,
        },
        headers={"Cache-Control": "no-store, no-cache, must-revalidate"},
    )


@app.get("/api/attendance/school-followups")
async def attendance_school_followups():
    repository = PostgresAttendanceDraftQueryRepository()
    recent_lessons_limit = 4
    missed_lessons_threshold = 3
    followups = repository.list_school_student_followups(
        recent_lessons_limit=recent_lessons_limit,
        missed_lessons_threshold=missed_lessons_threshold,
    )
    return JSONResponse(
        {
            "criteria": {
                "recent_lessons_limit": recent_lessons_limit,
                "missed_lessons_threshold": missed_lessons_threshold,
            },
            "followups": [
                {
                    "course_name": item.course_name,
                    "canonical_full_name": item.canonical_full_name,
                    "email": item.email,
                    "checked_lessons_count": item.checked_lessons_count,
                    "missed_lessons_count": item.missed_lessons_count,
                    "attended_lessons_count": item.attended_lessons_count,
                    "recent_lessons": item.recent_lessons,
                }
                for item in followups
            ],
        },
        headers={"Cache-Control": "no-store, no-cache, must-revalidate"},
    )


@app.post("/api/attendance/manual-presence")
async def attendance_manual_presence_import(payload: dict):
    service = AttendanceManualPresenceService(
        PostgresAttendanceDraftMutationRepository(),
        PostgresAttendanceIdentityAliasRepository(),
    )
    try:
        result = service.import_manual_presence(
            lesson_id=int(payload["lesson_id"]) if payload.get("lesson_id") else None,
            course_name=str(payload.get("course_name") or ""),
            lesson_date=str(payload.get("lesson_date") or ""),
            presence_source=str(payload.get("presence_source") or "manual"),
            created_by=str(payload.get("created_by") or "manual-ui"),
            records=list(payload.get("records") or []),
        )
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc
    except Exception as exc:
        raise HTTPException(status_code=400, detail=f"Import manuale fallito: {exc}") from exc

    return JSONResponse(
        {
            "lesson_id": result.lesson_id,
            "course_name": result.course_name,
            "lesson_date": result.lesson_date,
            "records_processed": result.records_processed,
            "participants_upserted": result.participants_upserted,
        },
        headers={"Cache-Control": "no-store, no-cache, must-revalidate"},
    )


@app.post("/api/attendance/identity-aliases/{alias_id}/deactivate")
async def attendance_deactivate_identity_alias(alias_id: int):
    service = AttendanceIdentityAliasService(PostgresAttendanceIdentityAliasRepository())
    try:
        service.deactivate_alias(alias_id)
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc
    except LookupError as exc:
        raise HTTPException(status_code=404, detail=str(exc)) from exc
    except Exception as exc:
        raise HTTPException(status_code=400, detail=f"Disattivazione alias fallita: {exc}") from exc
    return JSONResponse(
        {"alias_id": alias_id, "is_active": False},
        headers={"Cache-Control": "no-store, no-cache, must-revalidate"},
    )


@app.get("/health")
async def health_check():
    return {"status": "healthy", "service": "rebekko-webapps"}


if __name__ == "__main__":
    import uvicorn

    # Get port from environment variable (Render sets this)
    port = int(os.environ.get("PORT", 8080))

    uvicorn.run(
        "backend.main:app",
        host="0.0.0.0",
        port=port,
        reload=True  # Auto-reload on code changes (development only)
    )
