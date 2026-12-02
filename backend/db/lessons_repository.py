"""Persistence for lessons and their Google publication references."""

from contextlib import contextmanager
from uuid import UUID

from psycopg.rows import dict_row

from .connection import get_db_connection


@contextmanager
def locked_lesson(lesson_id: UUID):
    # A session lock survives commits of individual successful Google operations.
    with get_db_connection() as connection:
        connection.execute("SELECT pg_advisory_lock(hashtextextended(%s, 0))", (str(lesson_id),))
        with connection.cursor(row_factory=dict_row) as cursor:
            yield connection, cursor


def read_lesson(cursor, lesson_id: UUID) -> dict | None:
    cursor.execute("SELECT * FROM lessons WHERE id = %s", (lesson_id,))
    lesson = cursor.fetchone()
    if lesson is None:
        return None
    cursor.execute(
        "SELECT * FROM lesson_targets WHERE lesson_id = %s AND position IS NOT NULL ORDER BY position",
        (lesson_id,),
    )
    lesson["targets"] = cursor.fetchall()
    cursor.execute("SELECT drive_id, name FROM lesson_attachments WHERE lesson_id = %s ORDER BY name, drive_id", (lesson_id,))
    lesson["attachments"] = cursor.fetchall()
    return lesson


def list_lessons() -> list[dict]:
    with get_db_connection() as connection, connection.cursor(row_factory=dict_row) as cursor:
        cursor.execute("""
            SELECT l.id, l.title, l.lesson_date, l.start_time, l.end_time,
                   teacher.instructor_name AS teacher, tutor.instructor_name AS tutor,
                   (SELECT array_agg(t.course_label ORDER BY t.position)
                    FROM lesson_targets t WHERE t.lesson_id = l.id AND t.position IS NOT NULL) AS targets
            FROM lessons l
            LEFT JOIN attendance_instructors teacher ON teacher.id = l.teacher_id
            LEFT JOIN attendance_instructors tutor ON tutor.id = l.tutor_id
            ORDER BY l.lesson_date DESC, l.start_time, l.id
        """)
        return cursor.fetchall()


def get_lesson(lesson_id: UUID) -> dict | None:
    with get_db_connection() as connection, connection.cursor(row_factory=dict_row) as cursor:
        return read_lesson(cursor, lesson_id)


def save_lesson(cursor, lesson_id: UUID, data: dict, courses: list[dict]) -> None:
    cursor.execute(
        """
        INSERT INTO lessons (id, title, topic, description, lesson_date, start_time, end_time, teacher_id, tutor_id)
        VALUES (%(id)s, %(title)s, %(topic)s, %(description)s, %(lesson_date)s, %(start_time)s,
                %(end_time)s, %(teacher_id)s, %(tutor_id)s)
        ON CONFLICT (id) DO UPDATE SET title = EXCLUDED.title, topic = EXCLUDED.topic,
            description = EXCLUDED.description, lesson_date = EXCLUDED.lesson_date,
            start_time = EXCLUDED.start_time, end_time = EXCLUDED.end_time,
            teacher_id = EXCLUDED.teacher_id, tutor_id = EXCLUDED.tutor_id, updated_at = NOW()
        """,
        {"id": lesson_id, **data},
    )
    cursor.execute("UPDATE lesson_targets SET position = NULL WHERE lesson_id = %s", (lesson_id,))
    for position, course in enumerate(courses):
        cursor.execute(
            """
            INSERT INTO lesson_targets (lesson_id, course_id, course_label, calendar_id, classroom_id, position)
            VALUES (%s, %s, %s, %s, %s, %s)
            ON CONFLICT (lesson_id, course_id) DO UPDATE SET position = EXCLUDED.position
            """,
            (lesson_id, course["id"], course["label"], course["calendar_id"], course["classroom_id"], position),
        )
    cursor.execute("DELETE FROM lesson_attachments WHERE lesson_id = %s", (lesson_id,))
    for attachment in data["attachments"]:
        cursor.execute(
            "INSERT INTO lesson_attachments (lesson_id, drive_id, name) VALUES (%s, %s, %s)",
            (lesson_id, attachment["drive_id"], attachment["name"]),
        )


def save_event(cursor, lesson_id: UUID, course_id: int, event_id: str) -> None:
    cursor.execute("UPDATE lesson_targets SET event_id = %s WHERE lesson_id = %s AND course_id = %s",
                   (event_id, lesson_id, course_id))


def stage_material(cursor, lesson_id: UUID, course_id: int, topic_id: str, material_id: str, fingerprint: str) -> None:
    cursor.execute("""
        UPDATE lesson_targets SET topic_id = %s, pending_material_id = %s, pending_material_hash = %s
        WHERE lesson_id = %s AND course_id = %s
    """, (topic_id, material_id, fingerprint, lesson_id, course_id))


def finish_material(cursor, lesson_id: UUID, course_id: int) -> None:
    cursor.execute("""
        UPDATE lesson_targets SET material_id = pending_material_id, material_hash = pending_material_hash,
            pending_material_id = NULL, pending_material_hash = NULL
        WHERE lesson_id = %s AND course_id = %s
    """, (lesson_id, course_id))


def discard_material_stage(cursor, lesson_id: UUID, course_id: int) -> None:
    cursor.execute("""
        UPDATE lesson_targets SET pending_material_id = NULL, pending_material_hash = NULL
        WHERE lesson_id = %s AND course_id = %s
    """, (lesson_id, course_id))


def google_grant(email: str) -> tuple[str, str] | None:
    with get_db_connection() as connection:
        return connection.execute("SELECT encrypted_token, scopes FROM lessons_google_grants WHERE email = %s",
                                  (email,)).fetchone()


def save_google_grant(email: str, token: str, scopes: str) -> None:
    with get_db_connection() as connection:
        connection.execute("""
            INSERT INTO lessons_google_grants (email, encrypted_token, scopes) VALUES (%s, %s, %s)
            ON CONFLICT (email) DO UPDATE SET encrypted_token = EXCLUDED.encrypted_token, scopes = EXCLUDED.scopes
        """, (email, token, scopes))
        connection.commit()


def add_course(data: dict) -> None:
    with get_db_connection() as connection:
        logical_id = connection.execute("""
            INSERT INTO attendance_catalog_courses (code, display_name, description)
            VALUES (%(key)s, %(name)s, %(description)s)
            ON CONFLICT (lower(code)) DO UPDATE SET updated_at = attendance_catalog_courses.updated_at
            RETURNING id
        """, data).fetchone()[0]
        edition_id = connection.execute("""
            INSERT INTO attendance_catalog_course_editions (edition_key, display_name, course_id, source_system)
            VALUES (%(key)s, %(name)s, %(logical_id)s, 'manual') RETURNING id
        """, {**data, "logical_id": logical_id}).fetchone()[0]
        with connection.cursor() as cursor:
            cursor.executemany("""
                INSERT INTO attendance_catalog_course_identifiers
                    (course_edition_id, identifier_type, identifier_value, source_system)
                VALUES (%s, %s, %s, 'manual')
            """, [
                (edition_id, kind, data[field])
                for kind, field in (("recipient_key", "key"), ("calendar_id", "calendar_id"),
                                    ("classroom_course_id", "classroom_id"))
            ])
        connection.commit()
