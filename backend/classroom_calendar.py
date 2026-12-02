"""Google Calendar authorization and event creation for Internal Tools."""

import base64
from dataclasses import dataclass
from datetime import datetime
import hashlib
import hmac
import os
import re
import secrets
import time
from urllib.parse import parse_qs, quote, urlencode
from zoneinfo import ZoneInfo

import httpx
from fastapi import HTTPException, Request
from fastapi.responses import RedirectResponse


SHEET_URL = "/utilities/internal-tools/classroom-sheet"
EVENT_URL = SHEET_URL + "/calendar"
LESSONS_URL = "/utilities/internal-tools/lessons"
SCOPE = "https://www.googleapis.com/auth/calendar.events"
DRIVE_FILE_SCOPE = "https://www.googleapis.com/auth/drive.file"
CLASSROOM_SCOPES = frozenset({
    "https://www.googleapis.com/auth/classroom.topics",
    "https://www.googleapis.com/auth/classroom.courseworkmaterials",
})
STATE_COOKIE = "rebekko_calendar_oauth_state"
VERIFIER_COOKIE = "rebekko_calendar_oauth_verifier"
RETURN_COOKIE = "rebekko_calendar_oauth_return"
SESSION_COOKIE = "rebekko_calendar_session"
EVENT_ZONE = ZoneInfo("Europe/Zurich")


@dataclass
class CalendarSession:
    email: str
    access_token: str
    expires_at: float
    form_token: str
    scopes: frozenset[str] = frozenset()

    @property
    def can_publish(self) -> bool:
        return CLASSROOM_SCOPES <= self.scopes


_sessions: dict[str, CalendarSession] = {}


def require_user(request: Request) -> str:
    user = getattr(request.state, "user", None)
    if not user or not user.get("email"):
        raise HTTPException(403, "Accedi a Rebekko per usare Google Calendar.")
    return user["email"]


def oauth_settings() -> tuple[str, str, str]:
    values = tuple(os.getenv(key, "").strip() for key in (
        "REBEKKO_CLASSROOM_OAUTH_CLIENT_ID",
        "REBEKKO_CLASSROOM_OAUTH_CLIENT_SECRET",
        "REBEKKO_CLASSROOM_OAUTH_REDIRECT_URI",
    ))
    if not all(values):
        raise HTTPException(503, "Configurazione OAuth di Rebekko Classroom mancante.")
    return values


def calendar_session(request: Request) -> CalendarSession | None:
    email = require_user(request)
    key = request.cookies.get(SESSION_COOKIE, "")
    session = _sessions.get(key)
    if session and session.expires_at <= time.monotonic():
        _sessions.pop(key, None)
        return None
    return session if session and session.email == email else None


def start_oauth(
    request: Request, *, classroom: bool = False, lessons: bool = False, calendar_id: str = "", event_id: str = "",
) -> RedirectResponse:
    email = require_user(request)
    client_id, _, redirect_uri = oauth_settings()
    state = secrets.token_urlsafe(32)
    verifier = secrets.token_urlsafe(48)
    challenge = base64.urlsafe_b64encode(hashlib.sha256(verifier.encode()).digest()).rstrip(b"=").decode()
    scopes = {SCOPE}
    if classroom or lessons:
        scopes.update(CLASSROOM_SCOPES)
    if lessons:
        scopes.add(DRIVE_FILE_SCOPE)
    params = urlencode({
        "client_id": client_id,
        "redirect_uri": redirect_uri,
        "response_type": "code",
        "scope": " ".join(sorted(scopes)),
        "state": state,
        "code_challenge": challenge,
        "code_challenge_method": "S256",
        "prompt": "consent" if lessons else "select_account",
        "login_hint": email,
        **({"access_type": "offline"} if lessons else {}),
    })
    response = RedirectResponse("https://accounts.google.com/o/oauth2/v2/auth?" + params, 303)
    response.headers["Cache-Control"] = "no-store"
    return_query = "lessons=1" if lessons else (
        urlencode({"calendar_id": calendar_id, "event_id": event_id}) if calendar_id and event_id else ""
    )
    for name, value in ((STATE_COOKIE, state), (VERIFIER_COOKIE, verifier), (RETURN_COOKIE, return_query)):
        response.set_cookie(name, value, max_age=600, path=SHEET_URL, httponly=True,
                            samesite="lax", secure=redirect_uri.startswith("https://"))
    return response


def finish_oauth(request: Request, code: str, state: str) -> RedirectResponse:
    email = require_user(request)
    client_id, client_secret, redirect_uri = oauth_settings()
    expected = request.cookies.get(STATE_COOKIE, "")
    verifier = request.cookies.get(VERIFIER_COOKIE, "")
    if not expected or not verifier or not hmac.compare_digest(expected.encode(), state.encode()):
        raise HTTPException(400, "Sessione OAuth scaduta. Riapri il collegamento a Google Calendar.")
    return_fields = parse_qs(request.cookies.get(RETURN_COOKIE, ""))
    is_lessons = return_fields.get("lessons") == ["1"]
    if not code:
        if is_lessons:
            return _lessons_oauth_return(connected=False)
        raise HTTPException(400, "Google Calendar non è stato autorizzato.")
    try:
        token_response = httpx.post(
            "https://oauth2.googleapis.com/token",
            data={
                "client_id": client_id, "client_secret": client_secret, "code": code,
                "grant_type": "authorization_code", "redirect_uri": redirect_uri,
                "code_verifier": verifier,
            },
            timeout=15,
        )
        token_response.raise_for_status()
        token = token_response.json()
    except (httpx.HTTPError, ValueError):
        raise HTTPException(502, "Impossibile completare il collegamento a Google Calendar.") from None
    scopes = frozenset(token.get("scope", "").split())
    if is_lessons:
        from .lessons_google import SCOPES, save_grant

        if not token.get("access_token") or not token.get("refresh_token") or not SCOPES <= scopes:
            return _lessons_oauth_return(connected=False)
        save_grant(email, token, scopes)
        return _lessons_oauth_return()
    if not token.get("access_token") or SCOPE not in scopes:
        raise HTTPException(403, "Consenti a Rebekko di gestire gli eventi Calendar.")
    now = time.monotonic()
    for key, session in list(_sessions.items()):
        if session.expires_at <= now:
            _sessions.pop(key, None)
    _sessions.pop(request.cookies.get(SESSION_COOKIE, ""), None)
    key = secrets.token_urlsafe(32)
    lifetime = min(int(token["expires_in"]), 3600)
    _sessions[key] = CalendarSession(email, token["access_token"], now + lifetime, secrets.token_urlsafe(32), scopes)
    return_query = urlencode({
        field: return_fields[field][0] for field in ("calendar_id", "event_id") if field in return_fields
    })
    response = RedirectResponse(EVENT_URL + ("?" + return_query if return_query else ""), 303)
    response.headers["Cache-Control"] = "no-store"
    response.delete_cookie(STATE_COOKIE, path=SHEET_URL)
    response.delete_cookie(VERIFIER_COOKIE, path=SHEET_URL)
    response.delete_cookie(RETURN_COOKIE, path=SHEET_URL)
    response.set_cookie(SESSION_COOKIE, key, max_age=lifetime, path=SHEET_URL, httponly=True,
                        samesite="lax", secure=redirect_uri.startswith("https://"))
    return response


def _lessons_oauth_return(*, connected: bool = True) -> RedirectResponse:
    location = LESSONS_URL if connected else LESSONS_URL + "?google_setup=skipped"
    response = RedirectResponse(location, 303, headers={"Cache-Control": "no-store"})
    for cookie in (STATE_COOKIE, VERIFIER_COOKIE, RETURN_COOKIE):
        response.delete_cookie(cookie, path=SHEET_URL)
    return response


def _events_url(calendar_id: str) -> str:
    calendar_id = calendar_id.strip()
    if not calendar_id or calendar_id in {".", ".."}:
        raise HTTPException(422, "Inserisci l’ID del calendario.")
    return "https://www.googleapis.com/calendar/v3/calendars/" + quote(calendar_id, safe="") + "/events"


def _event_url(calendar_id: str, event_id: str) -> str:
    if not re.fullmatch(r"[A-Za-z0-9_-]+", event_id):
        raise HTTPException(422, "ID evento Google Calendar non valido.")
    return _events_url(calendar_id) + "/" + event_id


def _google_request(
    session: CalendarSession, method: str, url: str, *, etag: str = "", service: str = "Calendar", **kwargs,
) -> dict:
    headers = {"Authorization": f"Bearer {session.access_token}"}
    if etag:
        headers["If-Match"] = etag
    try:
        response = httpx.request(method, url, headers=headers, timeout=15, **kwargs)
    except httpx.RequestError:
        raise HTTPException(502, f"Google {service} non ha risposto.") from None
    if response.status_code == 412:
        raise HTTPException(412, "L’evento è cambiato. Ricaricalo prima di salvare.")
    if response.is_error:
        try:
            message = response.json().get("error", {}).get("message")
        except ValueError:
            message = None
        raise HTTPException(response.status_code, message or f"Google {service} ha rifiutato la richiesta.")
    return response.json() if response.content else {}


def load_event(request: Request, calendar_id: str, event_id: str) -> dict:
    session = calendar_session(request)
    if not session:
        raise HTTPException(401, "Collega Google Calendar prima di caricare un evento.")
    if "@" in event_id:
        result = _google_request(session, "GET", _events_url(calendar_id), params={"iCalUID": event_id})
        matches = result.get("items", [])
        if len(matches) != 1 or result.get("nextPageToken"):
            raise HTTPException(404, "Il riferimento iCalendar non identifica un singolo evento.")
        return matches[0]
    return _google_request(session, "GET", _event_url(calendar_id, event_id))


def event_fields(event: dict) -> dict[str, str]:
    if event.get("status") == "cancelled" or event.get("recurrence") or event.get("recurringEventId"):
        raise HTTPException(422, "Il modulo modifica solo eventi singoli attivi.")
    try:
        start = datetime.fromisoformat(event["start"]["dateTime"]).astimezone(EVENT_ZONE)
        end = datetime.fromisoformat(event["end"]["dateTime"]).astimezone(EVENT_ZONE)
    except (KeyError, ValueError):
        raise HTTPException(422, "Il modulo richiede un evento con orario di inizio e fine.") from None
    if start.date() != end.date():
        raise HTTPException(422, "Il modulo modifica solo eventi che iniziano e finiscono nello stesso giorno.")
    return {
        "event_id": event["id"],
        "etag": event.get("etag", ""),
        "title": event.get("summary", ""),
        "description": event.get("description", ""),
        "date": start.date().isoformat(),
        "start_time": start.time().isoformat(timespec="minutes"),
        "end_time": end.time().isoformat(timespec="minutes"),
    }


def save_event(
    request: Request, calendar_id: str, title: str, description: str,
    date: str, start_time: str, end_time: str, form_token: str, event_id: str = "", etag: str = "",
) -> dict:
    session = calendar_session(request)
    if not session:
        raise HTTPException(401, "Collega Google Calendar prima di salvare un evento.")
    if not hmac.compare_digest(session.form_token.encode(), form_token.encode()):
        raise HTTPException(403, "Ricarica il modulo prima di salvare l’evento.")
    try:
        start = datetime.fromisoformat(f"{date}T{start_time}")
        end = datetime.fromisoformat(f"{date}T{end_time}")
        if start.tzinfo or end.tzinfo or end <= start:
            raise ValueError
    except ValueError:
        raise HTTPException(422, "Controlla data e orari. La fine deve essere successiva all’inizio.") from None
    if not calendar_id.strip() or not title.strip():
        raise HTTPException(422, "Inserisci calendario e titolo.")
    payload = {"summary": title.strip(), "description": description}
    current = None
    if event_id:
        current = load_event(request, calendar_id, event_id)
        fields = event_fields(current)
        if not etag or etag != fields["etag"]:
            raise HTTPException(412, "L’evento è cambiato. Ricaricalo prima di salvare.")
    params = {"sendUpdates": "none"}
    for field, value, original in (("start", start, "start_time"), ("end", end, "end_time")):
        if current is None or (date, value.strftime("%H:%M")) != (fields["date"], fields[original]):
            payload[field] = {
                "dateTime": value.replace(tzinfo=EVENT_ZONE).isoformat(),
                "timeZone": EVENT_ZONE.key,
            }
    if event_id:
        return _google_request(session, "PATCH", _event_url(calendar_id, event_id), etag=etag,
                               params=params, json=payload)
    return _google_request(session, "POST", _events_url(calendar_id), params=params, json=payload)


def _classroom_items(session: CalendarSession, url: str, key: str):
    params = {}
    while True:
        page = _google_request(session, "GET", url, service="Classroom", params=params)
        yield from page.get(key, [])
        if not page.get("nextPageToken"):
            break
        params = {"pageToken": page["nextPageToken"]}


def publish_material(
    request: Request, event: dict, course_id: str, form_token: str, drive_file_id: str = "",
) -> tuple[dict, bool]:
    session = calendar_session(request)
    if not session or not session.can_publish:
        raise HTTPException(403, "Autorizza Google Classroom prima di pubblicare.")
    if not hmac.compare_digest(session.form_token.encode(), form_token.encode()):
        raise HTTPException(403, "Ricarica il modulo prima di pubblicare.")
    course_id = course_id.strip()
    if not re.fullmatch(r"[0-9]+", course_id):
        raise HTTPException(422, "Inserisci l’ID numerico del corso Classroom.")
    if drive_file_id and not re.fullmatch(r"[A-Za-z0-9_-]+", drive_file_id):
        raise HTTPException(422, "File Drive non valido.")
    title = event.get("summary", "").strip()
    topic_name = " ".join(title.split())
    if event.get("status") == "cancelled" or not topic_name or len(topic_name) > 100:
        raise HTTPException(422, "Serve un evento attivo con un titolo da 1 a 100 caratteri.")
    course_url = "https://classroom.googleapis.com/v1/courses/" + course_id
    topics_url = course_url + "/topics"
    topic = next((item for item in _classroom_items(session, topics_url, "topic") if item["name"] == topic_name), None)
    if topic is None:
        topic = _google_request(session, "POST", topics_url, service="Classroom", json={"name": topic_name})
    materials_url = course_url + "/courseWorkMaterials"
    for material in _classroom_items(session, materials_url, "courseWorkMaterial"):
        if material.get("topicId") == topic["topicId"] and material.get("title") == title and material.get("state") == "PUBLISHED":
            attachments = material.get("materials", [])
            if not drive_file_id or (
                len(attachments) == 1
                and attachments[0].get("driveFile", {}).get("driveFile", {}).get("id") == drive_file_id
            ):
                return material, False
    payload = {"title": title, "description": event.get("description", ""),
               "topicId": topic["topicId"], "state": "PUBLISHED"}
    if drive_file_id:
        payload["materials"] = [{"driveFile": {"driveFile": {"id": drive_file_id}, "shareMode": "VIEW"}}]
    material = _google_request(
        session, "POST", materials_url, service="Classroom", json=payload,
    )
    return material, True
