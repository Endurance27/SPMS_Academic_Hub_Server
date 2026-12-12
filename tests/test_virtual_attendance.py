import base64
import hashlib
import hmac
import json
import time
import unittest
from datetime import datetime, timedelta, timezone
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock, patch
from uuid import uuid4

from cryptography.hazmat.primitives import serialization
from cryptography.hazmat.primitives.asymmetric import rsa
from fastapi import FastAPI, HTTPException
from jose import jwt
from pydantic import ValidationError
from sqlalchemy import DateTime, create_engine, select
from sqlalchemy.dialects.sqlite import DATETIME
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy.orm import Session

from app.api.v1.endpoints.attendance import router
from app.core.config import settings
from app.core.database import get_db
from app.models.attendance import AttendanceRecord, AttendanceSession, AttendanceStatus, JaaSEvent
from app.models.user import UserRole
from app.schemas.attendance import AttendanceSessionCreate, AttendanceSessionResponse
from app.services import jitsi_service as jitsi
from app.services.attendance_service import AttendanceService


class SQLiteUTC(DATETIME):
    """Match Postgres timestamptz for the isolated test engine."""
    def result_processor(self, dialect, coltype):
        parse = super().result_processor(dialect, coltype)
        return lambda value: parse(value).replace(tzinfo=timezone.utc) if value else None


class VirtualAttendanceTests(unittest.IsolatedAsyncioTestCase):
    @classmethod
    def setUpClass(cls):
        cls.key = rsa.generate_private_key(public_exponent=65537, key_size=2048)
        pem = cls.key.private_bytes(serialization.Encoding.PEM, serialization.PrivateFormat.PKCS8,
                                    serialization.NoEncryption())
        cls.config = patch.multiple(
            settings, JAAS_APP_ID="", JITSI_APP_ID="test", JAAS_API_KEY_ID="test/key",
            JAAS_WEBHOOK_SECRET="test-secret", JAAS_PRIVATE_KEY_BASE64=base64.b64encode(pem).decode(),
        )
        cls.config.start()
        cls.addClassCleanup(cls.config.stop)

    def setUp(self):
        engine = create_engine("sqlite://")
        engine.dialect.type_compiler_instance.visit_UUID = lambda *a, **kw: "CHAR(32)"
        engine.dialect.colspecs = {**engine.dialect.colspecs, DateTime: SQLiteUTC}
        self.addCleanup(engine.dispose)
        for model in (AttendanceSession, AttendanceRecord, JaaSEvent):
            model.__table__.create(engine)
        self.sql = Session(engine, expire_on_commit=False, autoflush=False)
        self.addCleanup(self.sql.close)
        self.db = Mock(spec=AsyncSession)
        self.db.add = self.sql.add
        for method in ("execute", "commit", "get", "flush", "refresh"):
            setattr(self.db, method, AsyncMock(side_effect=getattr(self.sql, method)))
        self.service = AttendanceService(self.db)
        self.host = SimpleNamespace(id=uuid4(), name="Lecturer", role=UserRole.LECTURER)
        self.student = SimpleNamespace(id=uuid4(), name="Student", role=UserRole.STUDENT)
        self.missing = uuid4()
        self.start = datetime.now(timezone.utc).replace(microsecond=0) - timedelta(minutes=5)
        self.session = AttendanceSession(
            id=uuid4(), lecturer_id=self.host.id, course_id=uuid4(), status=AttendanceStatus.LIVE,
            session_type="virtual", jitsi_room_name="spms-test", minimum_attendance_percent=75,
            opened_at=self.start, date=self.start, expected_count=2, start_time="09:00", end_time="10:00",
        )
        self.sql.add(self.session)
        self.sql.commit()
        self.enrolled = {self.student.id, self.missing}
        enrolled = patch.object(AttendanceService, "_get_enrolled_students",
                                AsyncMock(return_value=self.enrolled))
        enrolled.start()
        self.addCleanup(enrolled.stop)
        self.app = FastAPI()
        self.app.include_router(router, prefix="/api/attendance")
        self.app.dependency_overrides[get_db] = lambda: self.db

    def payload(self, kind, offset, device="a", **changes):
        return dict({
            "eventType": kind, "appId": "test", "fqn": "test/spms-test",
            "sessionId": "meeting", "idempotencyKey": str(uuid4()),
            "timestamp": int(self.start.timestamp() + offset) * 1000,
            "data": {"id": str(self.student.id), "participantJid": device},
        }, **changes)

    async def post(self, event, *, age=0, tamper=False, expected=200):
        body = json.dumps(event).encode()
        timestamp = str(int(time.time() - age))
        mac = hmac.new(b"test-secret", timestamp.encode() + b"." + body, hashlib.sha256)
        header = b"t=" + timestamp.encode() + b",v1=" + base64.b64encode(mac.digest())
        messages = []

        async def receive():
            return {"type": "http.request", "body": body + (b" " if tamper else b"")}

        async def send(message):
            messages.append(message)

        await self.app({"type": "http", "method": "POST", "path": "/api/attendance/webhooks/jaas",
                        "headers": [(b"x-jaas-signature", header)], "query_string": b""}, receive, send)
        self.assertEqual(messages[0]["status"], expected, messages)
        return json.loads(messages[1]["body"])

    def records(self):
        return {r.student_id: r.status for r in self.sql.scalars(select(AttendanceRecord))}

    async def test_automatic_close_without_browser_and_late_events(self):
        destroy = self.payload("ROOM_DESTROYED", 110)
        await self.post(destroy)
        self.assertEqual(self.session.status, AttendanceStatus.COMPLETED)
        self.assertEqual(self.records(), {self.student.id: "Absent", self.missing: "Absent"})
        await self.post(self.payload("PARTICIPANT_LEFT", 85))
        await self.post(self.payload("PARTICIPANT_JOINED", 10))
        self.assertEqual(self.records()[self.student.id], "Absent")
        await self.post(self.payload("ROOM_CREATED", 10))
        self.assertEqual(self.records()[self.student.id], "Present")
        self.assertEqual(await self.post(destroy), {"status": "duplicate"})
        self.assertEqual(self.sql.query(JaaSEvent).count(), 4)
        self.assertEqual(self.sql.query(AttendanceRecord).count(), 2)
        self.assertEqual((await self.service.close_session(self.session.id, self.host))["present_count"], 1)
        with self.assertRaises(HTTPException):
            await self.service.meeting(self.session.id, self.student)

    async def test_reconnect_and_overlapping_devices(self):
        for kind, offset, device in [
            ("JOINED", 0, "a"), ("JOINED", 10, "b"), ("LEFT", 25, "a"),
            ("LEFT", 50, "b"), ("JOINED", 76, "c"),
        ]:
            await self.post(self.payload("PARTICIPANT_" + kind, offset, device))
        await self.post(self.payload("ROOM_DESTROYED", 100))
        self.assertEqual(self.records()[self.student.id], "Absent")
        events = await jitsi.events_for(self.db, self.session)
        summary = jitsi.summarize(self.session, events, self.session.closed_at)
        self.assertEqual(summary[1][self.student.id], timedelta(seconds=74))

    async def test_invalid_and_unrelated_callbacks(self):
        event = self.payload("ROOM_CREATED", 0)
        await self.post(event, age=600, expected=401)
        await self.post(event, tamper=True, expected=401)
        await self.post(dict(event, appId="other"), expected=403)
        await self.post(dict(event, fqn="test/other"))
        await self.post(dict(event, data={"isBreakout": True}))
        await self.post(dict(event, timestamp="invalid"), expected=400)
        self.assertEqual(self.sql.query(JaaSEvent).count(), 0)
        await self.post(event)
        await self.post(self.payload("ROOM_DESTROYED", 100, sessionId="unrelated"))
        self.assertEqual(self.session.status, AttendanceStatus.LIVE)

    async def test_hybrid_and_manual_corrections_survive_replay(self):
        self.session.session_type = "hybrid"
        self.sql.add(AttendanceRecord(session_id=self.session.id, student_id=self.missing,
                                      course_id=self.session.course_id, status="Present",
                                      recorded_by_id=self.missing, source="QR scan"))
        self.sql.commit()
        await self.post(self.payload("PARTICIPANT_JOINED", 0))
        await self.service.close_session(self.session.id, self.host)
        self.assertEqual(self.records()[self.student.id], "Present")
        await self.service.create_record({"session_id": self.session.id, "student_id": self.student.id,
                                          "status": "Excused"}, self.host)
        await self.post(self.payload("PARTICIPANT_LEFT", 10))
        await self.post(self.payload("ROOM_DESTROYED", 100))
        self.assertEqual(self.records(), {self.student.id: "Excused", self.missing: "Present"})

    async def test_token_and_access(self):
        public = self.key.public_key().public_bytes(serialization.Encoding.PEM,
                                                    serialization.PublicFormat.SubjectPublicKeyInfo)
        for user in (self.student, self.host):
            access = await self.service.meeting(self.session.id, user)
            self.assertEqual(access["room_name"], "test/spms-test")
            self.assertEqual(jwt.get_unverified_header(access["jwt"])["kid"], "test/key")
            claims = jwt.decode(access["jwt"], public, algorithms=["RS256"], audience="jitsi", issuer="chat")
            self.assertEqual(claims["sub"], "test")
            self.assertEqual(claims["room"], "spms-test")
            self.assertEqual(claims["context"]["user"]["id"], str(user.id))
            self.assertEqual(claims["context"]["user"]["moderator"], str(user == self.host).lower())
        self.enrolled.clear()
        with self.assertRaises(HTTPException) as error:
            await self.service.meeting(self.session.id, self.student)
        self.assertEqual(error.exception.status_code, 403)
        with self.assertRaises(HTTPException):
            await self.service.roster(self.session.id, self.student)

    async def test_roster_is_read_only_and_stops_at_close(self):
        # The roster selects only these user fields. Avoid creating unrelated Postgres user columns.
        self.sql.connection().exec_driver_sql(
            "CREATE TABLE users (id CHAR(32) PRIMARY KEY, name TEXT, student_number TEXT)"
        )
        self.sql.connection().exec_driver_sql(
            "INSERT INTO users VALUES (?, ?, ?)", (self.student.id.hex, "Student", "001")
        )
        await self.post(self.payload("ROOM_CREATED", 0))
        await self.post(self.payload("PARTICIPANT_JOINED", 10))
        result = await self.service.roster(self.session.id, self.host)
        self.assertTrue(result["students"][0]["online"])
        self.assertTrue(result["receiving_events"])
        self.assertFalse(self.records())
        await self.post(self.payload("ROOM_DESTROYED", 100))
        result = await self.service.roster(self.session.id, self.host)
        self.assertFalse(result["students"][0]["online"])
        self.assertEqual(result["students"][0]["seconds"], 90)
        self.assertTrue(result["students"][0]["qualified"])
        self.assertEqual(result["status"], "completed")

    async def test_no_browser_presence_route_and_missing_signature(self):
        paths = self.app.openapi()["paths"]
        self.assertNotIn("/api/attendance/sessions/{session_id}/meeting/presence", paths)
        self.assertIn("get", paths["/api/attendance/sessions/{session_id}/meeting/roster"])
        with self.assertRaises(HTTPException) as error:
            jitsi.verify_webhook(b"{}", "")
        self.assertEqual(error.exception.status_code, 401)

    async def test_invalid_private_key_rejected_before_opening(self):
        self.session.status = AttendanceStatus.SCHEDULED
        self.sql.commit()
        with patch.object(settings, "JAAS_PRIVATE_KEY_BASE64", "invalid!"), self.assertRaises(HTTPException) as error:
            await self.service.open_session(self.session.id, self.host)
        self.assertEqual(error.exception.status_code, 503)
        self.assertEqual(self.session.status, AttendanceStatus.SCHEDULED)

    async def test_virtual_session_rejects_qr_and_missing_configuration(self):
        with self.assertRaises(HTTPException):
            await self.service.get_qr_token(self.session.id, self.host)
        self.session.status = AttendanceStatus.SCHEDULED
        self.sql.commit()
        with patch.object(settings, "JAAS_WEBHOOK_SECRET", ""), self.assertRaises(HTTPException) as error:
            await self.service.open_session(self.session.id, self.host)
        self.assertEqual(error.exception.status_code, 503)
        self.assertEqual(self.session.status, AttendanceStatus.SCHEDULED)

    def test_schema_defaults(self):
        fields = dict(course_id=uuid4(), start_time="10:00", end_time="11:00", date="2026-12-12")
        self.assertEqual(AttendanceSessionCreate(**fields).session_type, "in-person")
        with self.assertRaises(ValidationError):
            AttendanceSessionCreate(**fields, minimum_attendance_percent=101)

    async def test_reject_schedule_from_another_course_or_semester(self):
        course = SimpleNamespace(id=uuid4(), lecturer_id=self.host.id)
        self.service._get_course = AsyncMock(return_value=course)
        self.db.scalar.return_value = uuid4()
        data = AttendanceSessionCreate(
            course_id=course.id, schedule_item_id=uuid4(), session_type="virtual",
            date="2026-12-12", start_time="09:00", end_time="10:00",
        )
        for course_id, reason in [(uuid4(), "course"), (course.id, "semester")]:
            slot = SimpleNamespace(course_id=course_id, semester_id=uuid4())
            with patch("app.services.attendance_service.ScheduleItemRepository.get_visible",
                       return_value=slot), self.assertRaises(HTTPException) as error:
                await self.service.create_session(data.model_dump(), self.host)
            self.assertEqual(error.exception.status_code, 422)
            self.assertIn(reason, error.exception.detail)
        self.db.commit.assert_not_awaited()

    async def test_create_and_open_modes(self):
        course = SimpleNamespace(id=uuid4(), lecturer_id=self.host.id)
        self.service._get_course = AsyncMock(return_value=course)
        for mode in ("in-person", "hybrid", "virtual"):
            data = AttendanceSessionCreate(
                course_id=course.id, session_type=mode, date="2026-12-12",
                start_time="09:00", end_time="10:00",
            )
            result = await self.service.create_session(data.model_dump(), self.host)
            created = AttendanceSessionResponse(**result)
            self.assertEqual(created.session_type, mode)
            session = await self.service.repo.get_session_by_id(created.id)
            self.assertEqual(bool(session.jitsi_room_name), mode != "in-person")
            await self.service.open_session(session.id, self.host)
            self.assertEqual(bool(session.qr_secret), mode != "virtual")
            with self.assertRaises(HTTPException):
                await self.service.open_session(session.id, self.host)
