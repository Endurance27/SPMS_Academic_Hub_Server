"""Run against a disposable PostgreSQL database via HUB_TEST_URL."""
import os
import runpy
import unittest
from datetime import UTC, datetime, timedelta
from unittest.mock import AsyncMock
from uuid import uuid4

from alembic.migration import MigrationContext
from alembic.operations import Operations
from fastapi import FastAPI, HTTPException, Response
from sqlalchemy import select, text
from sqlalchemy.ext.asyncio import AsyncSession, create_async_engine

from app.api.v1.endpoints import announcements as a
from app.api.v1.endpoints import grade_cases as g
from app.api.v1.endpoints import register as r
from app.core.database import Base
from app.models.academic import Announcement, GradeCase, GradeEvent
from app.models.attendance import AttendanceRecord, AttendanceSession, AttendanceStatus
from app.models.course import Course, CourseType
from app.models.department import Department
from app.models.notification import Notification
from app.models.programme import Programme, ProgrammeCategory, programme_departments
from app.models.registration import CourseRegistration, RegistrationType
from app.models.semester import Semester
from app.models.user import User, UserRole, UserStatus
from app.repositories.notification_repository import NotificationRepository
from app.services.attendance_service import AttendanceService


class Contracts(unittest.TestCase):
    def test_routes(self):
        app = FastAPI()
        for module in (a, g, r):
            app.include_router(module.router)
        self.assertIn("/attendance/register", app.openapi()["paths"])

    def test_transitions(self):
        self.assertEqual(g.transition("needs_info", "reply", True), "reviewing")
        self.assertEqual(g.transition("resolved", "confirm", True), "closed")
        self.assertEqual(g.transition("closed", "reopen", True), "escalated")
        for args in [
            ("submitted", "resolve", True),
            ("closed", "resolve", False),
            ("submitted", "confirm", True),
        ]:
            with self.assertRaises(HTTPException):
                g.transition(*args)


@unittest.skipUnless(os.getenv("HUB_TEST_URL"), "requires isolated PostgreSQL")
class Workflows(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        engine = create_async_engine(os.environ["HUB_TEST_URL"])
        self.addAsyncCleanup(engine.dispose)
        conn = await engine.connect()
        self.addAsyncCleanup(conn.close)
        await conn.begin()
        schema = "test_" + uuid4().hex
        await conn.execute(text(f"CREATE SCHEMA {schema}"))
        await conn.execute(text(f"SET LOCAL search_path TO {schema}"))

        def migrate(sync):
            tables = [
                t
                for t in Base.metadata.tables.values()
                if t not in (GradeCase.__table__, GradeEvent.__table__, Announcement.__table__)
            ]
            Base.metadata.create_all(sync, tables=tables)
            migration = runpy.run_path("alembic/versions/018_academic_communication.py")
            with Operations.context(MigrationContext.configure(sync)):
                migration["upgrade"]()
                migration["downgrade"]()
                migration["upgrade"]()

        await conn.run_sync(migrate)
        db = self.db = AsyncSession(conn, expire_on_commit=False, autoflush=False)
        self.addAsyncCleanup(db.close)
        now = datetime.now(UTC)
        dept = Department(name="Math", code="MAT", email="math@test")
        term = self.term = Semester(
            academic_year="2026",
            number=1,
            label="S1",
            start_date=now - timedelta(days=20),
            end_date=now + timedelta(days=20),
            is_active=True,
        )
        db.add_all([dept, term])
        await db.flush()

        def account(name, role):
            return User(
                name=name,
                email=name + "@test",
                hashed_password="test",
                role=role,
                status=UserStatus.ACTIVE,
                department_id=dept.id,
            )

        self.host = account("host", UserRole.LECTURER)
        self.student = account("student", UserRole.STUDENT)
        self.other = account("other", UserRole.STUDENT)
        self.staff = account("dept", UserRole.DEPARTMENT)
        db.add_all([self.host, self.student, self.other, self.staff])
        await db.flush()
        self.course = Course(
            code="M1",
            title="Linear Algebra",
            department_id=dept.id,
            lecturer_id=self.host.id,
            type=CourseType.CORE,
            credit_hours=3,
            student_count=1,
        )
        db.add(self.course)
        await db.flush()
        db.add(
            CourseRegistration(
                course_id=self.course.id,
                semester_id=term.id,
                student_id=self.student.id,
                level=100,
                registration_type=RegistrationType.CORE,
                credits=3,
            )
        )
        await db.flush()

    async def test_grade_workflow(self):
        db = self.db
        data = g.Report(course_id=self.course.id, semester_id=self.term.id, message="Missing")
        with self.assertRaises(HTTPException):
            await g.report(data, self.other, db)
        case = await g.report(data, self.student, db)
        with self.assertRaises(HTTPException):
            await g.report(data, self.student, db)
        with self.assertRaises(HTTPException):
            await g.detail(case["id"], self.other, db)
        update = g.Update(action="resolve", version=1, message="Portal updated")
        await g.update(case["id"], update, self.host, db)
        with self.assertRaises(HTTPException):
            await g.update(case["id"], update, self.host, db)
        history = await g.detail(case["id"], self.student, db)
        self.assertEqual(len(history["history"]), 2)
        self.assertEqual(history["status"], "resolved")
        for version, (action, actor) in enumerate(
            [("reopen", self.student), ("request_info", self.staff), ("reply", self.student)],
            start=2,
        ):
            updated = await g.update(
                case["id"], g.Update(action=action, version=version, message="Details"), actor, db
            )
        self.assertEqual(updated["status"], "escalated")
        self.assertEqual(await NotificationRepository(db).get_unread_count(self.staff.id), 2)

    async def test_scope(self):
        db = self.db
        programme = Programme(code="M", name="Math", category=ProgrammeCategory.UNDERGRADUATE)
        db.add(programme)
        await db.flush()
        await db.execute(
            programme_departments.insert().values(
                programme_id=programme.id, department_id=self.staff.department_id
            )
        )
        self.student.department_id = None
        self.student.programme_id = programme.id
        self.student.level = 200
        self.other.status = UserStatus.DISABLED
        await db.flush()
        audience = a.Audience(group="students", programme_id=programme.id, level=200)
        for user in (self.staff, self.host):
            self.assertEqual((await a.preview(audience, user, db))["recipient_count"], 1)
        with self.assertRaises(HTTPException):
            await a.preview(a.Audience(group="students", course_id=uuid4()), self.host, db)
        with self.assertRaises(HTTPException):
            await a.preview(a.Audience(group="all", department_id=uuid4()), self.staff, db)
        admin = User(role=UserRole.SUPER)
        for group, count in [
            ("all", 3),
            ("departments", 1),
            ("staff", 2),
            ("students", 1),
            ("lecturers", 1),
        ]:
            self.assertEqual(
                (await a.preview(a.Audience(group=group), admin, db))["recipient_count"], count
            )

    async def test_announcements(self):
        db = self.db
        audience = a.Audience(group="students")
        self.assertEqual((await a.preview(audience, self.staff, db))["recipient_count"], 2)
        self.assertEqual((await a.preview(audience, self.host, db))["recipient_count"], 1)
        with self.assertRaises(HTTPException):
            await a.preview(a.Audience(group="all"), self.host, db)
        item = await a.publish(
            a.Publish(title="News", body="Hello", audience=audience), self.host, db
        )
        self.assertEqual((await a.read(item.id, self.student, db))["body"], "Hello")
        with self.assertRaises(HTTPException):
            await a.read(item.id, self.other, db)
        repo = NotificationRepository(db)
        messages, count = await repo.get_user_notifications(self.student.id)
        self.assertEqual(count, 1)
        await repo.mark_as_read([messages[0].id], self.other.id)
        self.assertEqual(await repo.get_unread_count(self.student.id), 1)
        await repo.mark_as_read(None, self.student.id)
        self.assertEqual(await repo.get_unread_count(self.student.id), 0)
        await a.withdraw(item.id, self.host, db)
        self.assertIsNone(
            await db.scalar(select(Notification).where(Notification.entity_id == item.id))
        )

    async def test_register_and_presence(self):
        db = self.db
        for i in range(2):
            session = AttendanceSession(
                date=datetime.now(UTC),
                course_id=self.course.id,
                lecturer_id=self.host.id,
                status=AttendanceStatus.COMPLETED,
                start_time="10:00",
                end_time="11:00",
                expected_count=1,
            )
            db.add(session)
            await db.flush()
            db.add(
                AttendanceRecord(
                    session_id=session.id,
                    course_id=self.course.id,
                    student_id=self.student.id,
                    status="Present" if i else "Absent",
                    recorded_by_id=self.host.id,
                )
            )
        await db.flush()
        args = {
            "semester_id": self.term.id,
            "course_title": "algebra",
            "student_search": None,
            "page": 1,
            "page_size": 1,
            "db": db,
        }
        for user in (self.host, self.student):
            result = await r.register(**args, user=user)
            self.assertEqual(result["meta"]["total"], 2)
            self.assertEqual(result["meta"]["stats"]["rate"], 0.5)
        self.assertEqual((await r.register(**args, user=self.other))["data"], [])
        _, total, stats = await AttendanceService(db).list_records(
            None, None, None, None, self.host, limit=1
        )
        self.assertEqual(total, 2)
        self.assertEqual(stats["rate"], 0.5)
        session.status = AttendanceStatus.LIVE
        session.proximity_radius_m = 50
        session.venue_latitude = session.venue_longitude = 0
        await db.flush()
        cache = AsyncMock()
        await r.share(
            session.id, r.Location(latitude=0, longitude=0, accuracy_m=10), self.student, db, cache
        )
        cache.setex.assert_awaited_once_with(r.key(session.id, self.student.id), 120, "1")
        cache.mget.return_value = ["1"]
        result = await r.nearby(session.id, Response(), self.host, db, cache)
        self.assertEqual(result["students"][0]["id"], self.student.id)
        with self.assertRaises(HTTPException):
            await r.share(
                session.id,
                r.Location(latitude=1, longitude=1, accuracy_m=10),
                self.student,
                db,
                cache,
            )
