from datetime import date, time
from unittest.mock import Mock, patch
from uuid import uuid4

import pytest
from fastapi import HTTPException

from backend import lessons_google


def lesson():
    return {
        "id": uuid4(), "title": "Colori", "description": "Lezione di prova",
        "lesson_date": date(2026, 12, 2), "start_time": time(19), "end_time": time(22),
        "attachments": [],
    }


def target(course_id):
    return {
        "course_id": course_id, "calendar_id": f"calendar-{course_id}",
        "classroom_id": str(course_id), "event_id": None, "material_id": None,
        "material_hash": None, "pending_material_id": None, "pending_material_hash": None,
    }


def test_add_second_target_and_update_both_events_in_place():
    item = lesson()
    red, blue = target(1), target(2)
    events = {}

    def google_request(session, method, url, *, json, **kwargs):
        if method == "POST":
            events[json["id"]] = json
            return json
        event_id = url.split("/")[-1]
        assert event_id in events
        events[event_id].update(json)
        return events[event_id]

    with patch.object(lessons_google.google, "_google_request", side_effect=google_request) as request:
        red["event_id"] = lessons_google.sync_event(None, item, red)
        assert len(events) == 1
        assert lessons_google.sync_event(None, item, red) == red["event_id"]
        blue["event_id"] = lessons_google.sync_event(None, item, blue)
        assert len(events) == 2 and red["event_id"] != blue["event_id"]
        item["start_time"] = time(19, 30)
        for course in (red, blue):
            assert lessons_google.sync_event(None, item, course) == course["event_id"]
        assert [call.args[1] for call in request.call_args_list] == ["POST", "PATCH", "POST", "PATCH", "PATCH"]
    assert all(event["start"]["dateTime"] == "2026-12-02T19:30:00+01:00" for event in events.values())


def test_republish_two_courses_with_one_protected_attachment_and_no_duplicates():
    item = lesson()
    red, blue = target(1), target(2)
    connection, cursor = Mock(), Mock()
    materials = {}
    operations = []
    restricted = False

    def google_request(session, method, url, **kwargs):
        nonlocal restricted
        operations.append((method, url))
        if "/drive/v3/" in url:
            if method == "GET":
                return {"mimeType": "video/mp4", "capabilities": {"canChangeItemDownloadRestriction": True}, "downloadRestrictions": {
                    "itemDownloadRestriction": {"restrictedForReaders": restricted, "restrictedForWriters": restricted},
                }}
            assert kwargs["json"]["downloadRestrictions"]["itemDownloadRestriction"] == {
                "restrictedForReaders": True, "restrictedForWriters": True,
            }
            restricted = True
            return {"downloadRestrictions": {"effectiveDownloadRestrictionWithContext": {
                "restrictedForReaders": True, "restrictedForWriters": True,
            }}}
        if url.endswith("/topics"):
            return {"topic": [{"name": "Colori", "topicId": "topic"}]}
        if url.endswith("/courseWorkMaterials"):
            if method == "GET":
                return {"courseWorkMaterial": [value for key, value in materials.items() if key.startswith(url + "/")]}
            material_id = str(len(operations))
            value = dict(kwargs["json"], id=material_id)
            materials[url + "/" + material_id] = value
            return value
        if method == "PATCH":
            if materials[url]["materials"]:
                assert restricted
            materials[url].update(kwargs["json"])
        if method == "DELETE":
            del materials[url]
            return {}
        return materials[url]

    with (
        patch.object(lessons_google.google, "_google_request", side_effect=google_request),
        patch.object(lessons_google.repository, "stage_material"),
        patch.object(lessons_google.repository, "finish_material"),
    ):
        old = [lessons_google.sync_material(None, connection, cursor, item, course) for course in (red, blue)]
        assert len(materials) == 2
        item["attachments"] = [{"drive_id": "video-test", "name": "Colori.mp4"}]
        current = [lessons_google.sync_material(None, connection, cursor, item, course) for course in (red, blue)]
        assert current != old
        assert current == [lessons_google.sync_material(None, connection, cursor, item, course) for course in (red, blue)]
    assert len(materials) == 2
    for published in materials.values():
        assert published["state"] == "PUBLISHED"
        assert published["title"] == published["description"] == "02.12.2026"
        assert published["materials"] == [{"driveFile": {"driveFile": {"id": "video-test"}, "shareMode": "VIEW"}}]


def test_failed_drive_restriction_keeps_existing_publication():
    course = target(1)
    course.update(material_id="original", pending_material_id="draft", pending_material_hash="signature")

    with (
        patch.object(lessons_google, "_classroom", return_value={
            "state": "DRAFT", "title": "02.12.2026",
            "materials": [{"driveFile": {"driveFile": {"id": "video-test"}}}],
        }) as classroom,
        patch.object(lessons_google, "protect_video_attachment", side_effect=HTTPException(403, "Drive")),
        pytest.raises(HTTPException, match="Drive"),
    ):
        lessons_google._finish_pending(None, Mock(), Mock(), uuid4(), course, "https://example.com", "signature")
    assert [call.args[1] for call in classroom.call_args_list] == ["GET"]
    assert course["material_id"] == "original" and course["pending_material_id"] == "draft"


@pytest.mark.parametrize("protected", [True, False])
def test_drive_file_without_owner_permissions_is_accepted_only_if_already_protected(protected):
    result = {
        "mimeType": "video/mp4",
        "capabilities": {"canChangeItemDownloadRestriction": False},
        "downloadRestrictions": {
            "itemDownloadRestriction": {"restrictedForReaders": protected, "restrictedForWriters": protected},
        },
    }
    with patch.object(lessons_google.google, "_google_request", return_value=result) as request:
        if protected:
            lessons_google.protect_video_attachment(None, "video-test")
        else:
            with pytest.raises(HTTPException, match="proprietario del file Drive"):
                lessons_google.protect_video_attachment(None, "video-test")
    assert [call.args[1] for call in request.call_args_list] == ["GET"]


def test_pdf_does_not_require_permission_to_change_download_restrictions():
    result = {"mimeType": "application/pdf", "capabilities": {"canChangeItemDownloadRestriction": False}}
    with patch.object(lessons_google.google, "_google_request", return_value=result) as request:
        lessons_google.protect_video_attachment(None, "pdf-test")
    assert [call.args[1] for call in request.call_args_list] == ["GET"]
