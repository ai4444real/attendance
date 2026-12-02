"""Internal Lessons API and validation."""

from datetime import date, time
import hmac
import json
import os
import re
from uuid import UUID, uuid4

from fastapi import APIRouter, HTTPException, Request
from fastapi.responses import JSONResponse, StreamingResponse
from pydantic import BaseModel, Field
from psycopg.errors import ForeignKeyViolation, UniqueViolation

from . import classroom_calendar as google, lessons_google
from .db import lessons_repository as repository
from .db.attendance_course_catalog_repository import PostgresAttendanceCourseCatalogRepository
from .db.attendance_instructor_repository import PostgresAttendanceInstructorRepository


router = APIRouter(prefix=google.LESSONS_URL, include_in_schema=False)


class Attachment(BaseModel):
    drive_id: str = Field(max_length=250)
    name: str = Field(max_length=500)


class LessonInput(BaseModel):
    title: str = Field(max_length=100)
    topic: str = Field(default="", max_length=500)
    description: str = Field(default="", max_length=10000)
    lesson_date: date
    start_time: time
    end_time: time
    teacher_id: int | None = None
    tutor_id: int | None = None
    targets: list[int]
    attachments: list[Attachment] = Field(default_factory=list)


class CourseInput(BaseModel):
    key: str = Field(max_length=100)
    name: str = Field(max_length=300)
    description: str = Field(default="", max_length=2000)
    calendar_id: str = Field(max_length=500)
    classroom_id: str = Field(max_length=100)


def form_token(request: Request) -> str:
    email = google.require_user(request)
    secret = os.getenv("AUTH_SESSION_SECRET", "")
    if not secret:
        raise HTTPException(503, "Autenticazione Rebekko non configurata.")
    return hmac.digest(secret.encode(), ("lessons:" + email).encode(), "sha256").hex()


def _require_write(request: Request) -> None:
    supplied = request.headers.get("x-lessons-csrf", "")
    if not hmac.compare_digest(form_token(request).encode(), supplied.encode()):
        raise HTTPException(403, "Ricarica Lessons prima di salvare.")


def connect_on_entry(request: Request) -> bool:
    email = google.require_user(request)
    if repository.google_grant(email):
        return False
    try:
        google.oauth_settings()
    except HTTPException:
        return False
    return True


def _courses() -> list[dict]:
    catalog = PostgresAttendanceCourseCatalogRepository()
    descriptions = {course["id"]: course["description"] for course in catalog.list_logical_courses()}
    courses = []
    for item in catalog.list_catalog():
        logical = item["logical_course"] or {}
        identifiers = item["identifiers"]
        calendars = identifiers.get("calendar_id", [])
        classroom = identifiers.get("classroom_course_id", [])
        name, key = item["display_name"], item["edition_key"]
        courses.append({
            "id": item["id"], "name": name, "key": key,
            "label": f"{name} ({key})" if name.casefold() != key.casefold() else name,
            "description": descriptions.get(logical.get("id")) or "",
            "calendar_id": calendars[0] if len(calendars) == 1 else "",
            "classroom_id": classroom[0] if len(classroom) == 1 and classroom[0].isascii() and classroom[0].isdigit() else "",
        })
    return courses


@router.get("/data")
def bootstrap(request: Request):
    email = google.require_user(request)
    instructors = PostgresAttendanceInstructorRepository().list_instructors()
    return {
        "lessons": repository.list_lessons(),
        "courses": _courses(),
        "instructors": [{"id": person.id, "name": person.instructor_name}
                        for person in instructors if person.alias_of_id is None],
        "google_connected": bool(repository.google_grant(email)),
    }


@router.get("/connect")
def connect(request: Request):
    return google.start_oauth(request, lessons=True)


@router.post("/courses", status_code=201)
def add_course(request: Request, course: CourseInput):
    _require_write(request)
    data = {field: value.strip() for field, value in course.dict().items()}
    if not all(data[field] for field in ("key", "name", "calendar_id")) or not re.fullmatch(r"[0-9]+", data["classroom_id"]):
        raise HTTPException(422, "Inserisci target, nome, ID calendario e ID numerico Classroom.")
    try:
        repository.add_course(data)
    except UniqueViolation:
        raise HTTPException(409, "Esiste già un corso con questo target.") from None
    return {"saved": True}


@router.get("/items/{lesson_id}")
def get_lesson(request: Request, lesson_id: UUID):
    google.require_user(request)
    lesson = repository.get_lesson(lesson_id)
    if lesson is None:
        raise HTTPException(404, "Lezione non trovata.")
    return lesson


@router.post("/items", status_code=201)
@router.put("/items/{lesson_id}")
def save_lesson(request: Request, lesson: LessonInput, lesson_id: UUID | None = None):
    _require_write(request)
    title = lesson.title.strip()
    if not title or lesson.start_time.tzinfo or lesson.end_time.tzinfo or lesson.end_time <= lesson.start_time:
        raise HTTPException(422, "Inserisci un titolo e orari validi nello stesso giorno.")
    if not lesson.targets or len(lesson.targets) != len(set(lesson.targets)):
        raise HTTPException(422, "Scegli almeno un corso e selezionalo una sola volta.")
    if len(lesson.attachments) > 20 or len({file.drive_id for file in lesson.attachments}) != len(lesson.attachments):
        raise HTTPException(422, "Puoi scegliere fino a 20 allegati distinti.")
    if any(not re.fullmatch(r"[A-Za-z0-9_-]+", file.drive_id) for file in lesson.attachments):
        raise HTTPException(422, "Un allegato non ha un ID Google Drive valido.")
    all_courses = {course["id"]: course for course in _courses()}
    if any(course not in all_courses for course in lesson.targets):
        raise HTTPException(422, "Un corso selezionato non è più nel catalogo.")
    courses = [all_courses[course_id] for course_id in lesson.targets]
    for field in ("calendar_id", "classroom_id"):
        identifiers = [course[field] for course in courses]
        if not all(identifiers) or len(identifiers) != len(set(identifiers)):
            raise HTTPException(422, "Ogni destinatario deve avere un calendario e un corso Classroom distinti.")
    data = lesson.dict()
    data["title"] = title
    new = lesson_id is None
    lesson_id = lesson_id or uuid4()
    try:
        with repository.locked_lesson(lesson_id) as (connection, cursor):
            if not new and repository.read_lesson(cursor, lesson_id) is None:
                raise HTTPException(404, "Lezione non trovata.")
            repository.save_lesson(cursor, lesson_id, data, courses)
            connection.commit()
    except ForeignKeyViolation:
        raise HTTPException(422, "Il docente o tutor selezionato non esiste.") from None
    return {"id": lesson_id}


@router.post("/items/{lesson_id}/sync/{operation}")
def synchronize(request: Request, lesson_id: UUID, operation: str, stream: bool = False):
    _require_write(request)
    email = google.require_user(request)
    if operation not in ("calendar", "classroom"):
        raise HTTPException(404, "Operazione non disponibile.")
    progress = _sync_progress(email, lesson_id, operation)
    if stream:
        return StreamingResponse(
            (json.dumps(update, ensure_ascii=False) + "\n" for update in progress),
            media_type="application/x-ndjson",
            headers={"Cache-Control": "no-store, no-transform", "X-Accel-Buffering": "no"},
        )
    results = []
    for update in progress:
        if update["type"] == "error":
            raise HTTPException(update["status"], update["message"])
        if update["type"] == "result":
            results.append(update["result"])
    return JSONResponse({"results": results})


def _sync_progress(email: str, lesson_id: UUID, operation: str):
    yield {"type": "connecting"}
    try:
        session = lessons_google.google_session(email)
    except HTTPException as exc:
        yield {"type": "error", "status": exc.status_code, "message": str(exc.detail)}
        return
    with repository.locked_lesson(lesson_id) as (connection, cursor):
        lesson = repository.read_lesson(cursor, lesson_id)
        if not lesson:
            yield {"type": "error", "status": 404, "message": "Lezione non trovata."}
            return
        targets = lesson["targets"]
        for index, target in enumerate(targets, 1):
            result = {"course": target["course_label"]}
            yield {"type": "working", "course": result["course"], "index": index, "total": len(targets)}
            try:
                if operation == "calendar":
                    event_id = lessons_google.sync_event(session, lesson, target)
                    repository.save_event(cursor, lesson_id, target["course_id"], event_id)
                    connection.commit()
                    result["id"] = event_id
                else:
                    result["id"] = lessons_google.sync_material(session, connection, cursor, lesson, target)
            except HTTPException as exc:
                result["error"] = str(exc.detail)
            yield {"type": "result", "result": result}
    yield {"type": "done"}
