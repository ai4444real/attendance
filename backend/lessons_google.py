"""Google operations for the Lessons module."""

import base64
from datetime import datetime
import hashlib
import json
import os

from cryptography.fernet import Fernet, InvalidToken
import httpx
from fastapi import HTTPException

from . import classroom_calendar as google
from .db import lessons_repository as repository


SCOPES = google.CLASSROOM_SCOPES | {google.SCOPE, google.DRIVE_FILE_SCOPE}


def _token_cipher() -> Fernet:
    secret = os.getenv("LESSONS_GOOGLE_TOKEN_SECRET") or os.getenv("AUTH_SESSION_SECRET", "")
    if not secret:
        raise HTTPException(503, "Configurazione delle credenziali Google mancante.")
    key = hashlib.sha256(("rebekko-lessons-google:" + secret).encode()).digest()
    return Fernet(base64.urlsafe_b64encode(key))


def save_grant(email: str, token: dict, scopes: frozenset[str]) -> None:
    if not SCOPES <= scopes or not token.get("refresh_token"):
        raise HTTPException(403, "Consenti Calendar, Classroom e Drive per collegare Lessons.")
    encrypted = _token_cipher().encrypt(token["refresh_token"].encode()).decode()
    repository.save_google_grant(email, encrypted, " ".join(sorted(scopes)))


def google_session(email: str) -> google.CalendarSession:
    grant = repository.google_grant(email)
    if not grant:
        raise HTTPException(401, "Collega Google prima di sincronizzare.")
    encrypted, scopes = grant
    try:
        refresh_token = _token_cipher().decrypt(encrypted.encode()).decode()
    except InvalidToken:
        raise HTTPException(401, "Collega di nuovo Google per aggiornare l’autorizzazione.") from None
    client_id, secret, _ = google.oauth_settings()
    try:
        response = httpx.post("https://oauth2.googleapis.com/token", data={
            "client_id": client_id, "client_secret": secret,
            "grant_type": "refresh_token", "refresh_token": refresh_token,
        }, timeout=15)
    except httpx.RequestError:
        raise HTTPException(502, "Google non ha risposto.") from None
    if response.status_code in (400, 401):
        raise HTTPException(401, "Autorizzazione scaduta. Collega di nuovo Google.")
    if response.is_error:
        raise HTTPException(502, "Impossibile rinnovare l’accesso Google.")
    token = response.json()
    if token.get("refresh_token"):
        save_grant(email, token, frozenset(scopes.split()))
    return google.CalendarSession(email, token["access_token"], 0, "", frozenset(scopes.split()))


def sync_event(session, lesson: dict, target: dict) -> str:
    event_id = target["event_id"] or hashlib.sha256(
        f"rebekko-lesson:{lesson['id']}:{target['course_id']}".encode()
    ).hexdigest()
    payload = {"summary": lesson["title"], "description": lesson["description"]}
    for key in ("start", "end"):
        value = datetime.combine(lesson["lesson_date"], lesson[f"{key}_time"], google.EVENT_ZONE)
        payload[key] = {"dateTime": value.isoformat(), "timeZone": google.EVENT_ZONE.key}
    params = {"sendUpdates": "none"}
    if not target["event_id"]:
        try:
            event = google._google_request(
                session, "POST", google._events_url(target["calendar_id"]), params=params,
                json=dict(payload, id=event_id),
            )
            return event["id"]
        except HTTPException as exc:
            if exc.status_code != 409:
                raise
    event = google._google_request(
        session, "PATCH", google._event_url(target["calendar_id"], event_id), params=params, json=payload,
    )
    return event["id"]


def protect_video_attachment(session, drive_id: str) -> None:
    if not drive_id or not drive_id.isascii() or not all(character.isalnum() or character in "_-" for character in drive_id):
        raise HTTPException(422, "Il riferimento al file Drive non è valido.")
    restriction = {"restrictedForReaders": True, "restrictedForWriters": True}
    endpoint = "https://www.googleapis.com/drive/v3/files/" + drive_id
    params = {"supportsAllDrives": "true",
              "fields": "mimeType,downloadRestrictions,capabilities(canChangeItemDownloadRestriction)"}
    result = google._google_request(session, "GET", endpoint, service="Drive", params=params)
    if not result.get("mimeType"):
        raise HTTPException(502, "Drive non ha restituito il tipo del file.")
    if not result["mimeType"].startswith("video/"):
        return
    current = result.get("downloadRestrictions", {}).get("itemDownloadRestriction", {})
    if all(current.get(role) for role in restriction):
        return
    owner_error = (
        "Il proprietario del file Drive o un organizzatore del Drive condiviso deve bloccare download, "
        "stampa e copia per lettori ed editor. Poi riprova a pubblicare."
    )
    if result.get("capabilities", {}).get("canChangeItemDownloadRestriction") is False:
        raise HTTPException(403, owner_error)
    try:
        result = google._google_request(
            session, "PATCH", endpoint, service="Drive", params=params,
            json={"downloadRestrictions": {"itemDownloadRestriction": restriction}},
        )
    except HTTPException as exc:
        if exc.status_code == 403 and "owner or an organizer" in str(exc.detail).casefold():
            raise HTTPException(403, owner_error) from None
        raise
    effective = result.get("downloadRestrictions", {}).get("effectiveDownloadRestrictionWithContext", {})
    if not effective:
        result = google._google_request(session, "GET", endpoint, service="Drive", params=params)
        effective = result.get("downloadRestrictions", {}).get("effectiveDownloadRestrictionWithContext", {})
    if not all(effective.get(role) for role in restriction):
        raise HTTPException(409, "Drive non ha confermato il blocco di download, stampa e copia.")


def _classroom(session, method: str, url: str, **kwargs) -> dict:
    return google._google_request(session, method, url, service="Classroom", **kwargs)


def _delete_material(session, url: str) -> None:
    try:
        _classroom(session, "DELETE", url)
    except HTTPException as exc:
        if exc.status_code not in (404, 410):
            raise


def _finish_pending(
    session, connection, cursor, lesson_id, target: dict, materials_url: str, fingerprint: str,
) -> None:
    pending_url = materials_url + "/" + target["pending_material_id"]
    try:
        draft = _classroom(session, "GET", pending_url)
    except HTTPException as exc:
        if exc.status_code not in (404, 410):
            raise
        draft = {"state": "DELETED"}
    if draft["state"] == "DELETED" or (
        draft["state"] == "DRAFT" and target["pending_material_hash"] != fingerprint
    ):
        if draft["state"] == "DRAFT":
            _delete_material(session, pending_url)
        repository.discard_material_stage(cursor, lesson_id, target["course_id"])
        connection.commit()
        target["pending_material_id"] = None
        return
    if draft["state"] == "DRAFT":
        for attachment in draft.get("materials", []):
            drive_file = attachment["driveFile"]["driveFile"]
            try:
                protect_video_attachment(session, drive_file["id"])
            except HTTPException as exc:
                name = drive_file.get("title") or drive_file["id"]
                raise HTTPException(exc.status_code, f"{name} · {exc.detail}") from None
        _classroom(session, "PATCH", pending_url, params={"updateMask": "state,description"},
                   json={"state": "PUBLISHED", "description": draft["title"]})
    elif draft["state"] != "PUBLISHED":
        raise HTTPException(409, "La bozza Classroom non è più disponibile.")
    if target["material_id"]:
        _delete_material(session, materials_url + "/" + target["material_id"])
    repository.finish_material(cursor, lesson_id, target["course_id"])
    connection.commit()
    target["material_id"] = target["pending_material_id"]
    target["material_hash"] = target["pending_material_hash"]
    target["pending_material_id"] = None


def sync_material(session, connection, cursor, lesson: dict, target: dict) -> str:
    course_url = "https://classroom.googleapis.com/v1/courses/" + target["classroom_id"]
    topics_url = course_url + "/topics"
    materials_url = course_url + "/courseWorkMaterials"
    topic_name = " ".join(lesson["title"].split())
    label = lesson["lesson_date"].strftime("%d.%m.%Y")
    drive_ids = sorted(attachment["drive_id"] for attachment in lesson["attachments"])
    fingerprint = hashlib.sha256(json.dumps([topic_name, label, drive_ids]).encode()).hexdigest()
    if target["pending_material_id"]:
        _finish_pending(session, connection, cursor, lesson["id"], target, materials_url, fingerprint)
    if target["material_hash"] == fingerprint and target["material_id"]:
        try:
            existing = _classroom(session, "GET", materials_url + "/" + target["material_id"])
            if existing.get("state") == "PUBLISHED":
                return target["material_id"]
        except HTTPException as exc:
            if exc.status_code not in (404, 410):
                raise

    topic = next((item for item in google._classroom_items(session, topics_url, "topic")
                  if item["name"] == topic_name), None)
    if topic is None:
        try:
            topic = _classroom(session, "POST", topics_url, json={"name": topic_name})
        except HTTPException as exc:
            if exc.status_code != 409:
                raise
            topic = next((item for item in google._classroom_items(session, topics_url, "topic")
                          if item["name"] == topic_name), None)
            if topic is None:
                raise
    marker = f"[REBEKKO_DRAFT={lesson['id']}:{fingerprint}]"
    draft = next((item for item in google._classroom_items(session, materials_url, "courseWorkMaterial")
                  if item.get("state") == "DRAFT" and item.get("description") == marker), None)
    if draft is None:
        attachments = [{"driveFile": {"driveFile": {"id": drive_id}, "shareMode": "VIEW"}} for drive_id in drive_ids]
        draft = _classroom(session, "POST", materials_url, json={
            "title": label, "description": marker, "topicId": topic["topicId"], "state": "DRAFT",
            "materials": attachments,
        })
    repository.stage_material(cursor, lesson["id"], target["course_id"], topic["topicId"], draft["id"], fingerprint)
    connection.commit()
    target["pending_material_id"] = draft["id"]
    target["pending_material_hash"] = fingerprint
    _finish_pending(session, connection, cursor, lesson["id"], target, materials_url, fingerprint)
    return target["material_id"]
