from uuid import uuid4

import pytest
from pydantic import ValidationError

from app.main import app
from app.schemas.slot_request import SlotRequestCreate


def test_meeting_is_discoverable_in_swagger():
    paths = app.openapi()["paths"]
    base = "/api/attendance"
    meeting = base + "/sessions/{session_id}/meeting"
    operation = paths[meeting]["post"]
    assert operation["tags"] == ["Attendance"]
    assert operation["operationId"] == "join_meeting_api_attendance_sessions__session_id__meeting_post"
    assert "requestBody" not in operation
    assert operation["parameters"][0]["name"] == "session_id"
    report = paths[base + "/sessions/{session_id}/report"]["get"]
    assert report["tags"] == ["Attendance"]
    assert report["responses"]["200"]["content"]["application/json"]["schema"]["$ref"].endswith("/AttendanceSessionReport")
    assert paths[meeting + "/roster"]["get"]["tags"] == ["Attendance"]
    assert paths[base + "/records"]["get"]["tags"] == ["Attendance"]
    assert paths[base + "/records"]["post"]["tags"] == ["Attendance Records"]
    assert paths[base + "/check-in"]["post"]["tags"] == ["Attendance QR"]
    assert paths[base + "/webhooks/jaas"]["post"]["tags"] == ["JaaS Webhooks"]


def test_last_slot_fits_only_one_period():
    params = dict(course_id=uuid4(), semester_id=uuid4(), level=100, day=0, venue_code="N3")
    assert SlotRequestCreate(**params, start_period="18:30", period_count=1).start_period == 11
    with pytest.raises(ValidationError, match="beyond the timetable day"):
        SlotRequestCreate(**params, start_period=11, period_count=2)
