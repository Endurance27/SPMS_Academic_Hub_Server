import asyncio
import os
import runpy
import unittest
from datetime import UTC, datetime, timedelta
from uuid import uuid4

from alembic.migration import MigrationContext
from alembic.operations import Operations
from fastapi import FastAPI, Request
from httpx import AsyncClient
from pydantic import ValidationError
from sqlalchemy import select, text
from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine

from app.api.v1.endpoints.exam_printing import router
from app.core.database import Base
from app.core.deps import get_current_user, get_db
from app.models.audit import AuditLog
from app.models.department import Department
from app.models.exam_printing import PrintingRequest, PrintingSlot
from app.models.notification import Notification
from app.models.user import User, UserRole, UserStatus
from app.schemas.exam_printing import Booking, PublishSlots, Review


def window(start="07:30", end="09:30", days=2):
    return {
        "day": (datetime.now(UTC).date() + timedelta(days=days)).isoformat(),
        "start": start,
        "end": end,
    }


class Validation(unittest.TestCase):
    def test_slots(self):
        PublishSlots(slots=[window(), window("09:30", "10:30")])
        for slots in [
            [],
            [window("09:30")],
            [window("25:00")],
            [window(), window("09:29", "11:00")],
        ]:
            with self.assertRaises(ValidationError):
                PublishSlots(slots=slots)

    def test_clock_formats(self):
        for start, end, expected in [
            ("04:30", "05:30", (4, 5)),
            ("04:30 PM", "5:30pm", (16, 17)),
            ("12:30 am", "12:30 PM", (0, 12)),
            ("11:30 AM", "13:30", (11, 13)),
        ]:
            slot = PublishSlots(slots=[window(start, end)]).slots[0]
            self.assertEqual(tuple(t.hour for t in slot.bounds()), expected)
            self.assertEqual(slot.bounds()[0].minute, 30)
        for slots in [
            [window("00:30 AM")],
            [window("13:30 PM", "16:00")],
            [window("4:30 PM", "05:30")],
            [window("4:30 PM", "5:30 PM"), window("17:00", "18:00")],
        ]:
            with self.assertRaises(ValidationError):
                PublishSlots(slots=slots)

    def test_booking_and_decision(self):
        for extra in (
            {"department_id": uuid4()},
            {"file": "paper"},
            {"paper_count": 0},
            {"estimated_pages": True},
        ):
            with self.assertRaises(ValidationError):
                Booking(slot_id=uuid4(), **extra)
        for reason in (None, "  "):
            with self.assertRaises(ValidationError):
                Review(decision="reject", reason=reason)


@unittest.skipUnless(os.getenv("HUB_TEST_URL"), "requires isolated PostgreSQL")
class PrintingAPI(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        engine = create_async_engine(os.environ["HUB_TEST_URL"])
        self.addAsyncCleanup(engine.dispose)
        schema = "printing_" + uuid4().hex
        self.path = text(f"SET LOCAL search_path TO {schema}")

        async def cleanup():
            async with engine.begin() as conn:
                await conn.execute(text(f"DROP SCHEMA {schema} CASCADE"))

        def migrate(conn):
            tables = [
                t
                for t in Base.metadata.tables.values()
                if t not in (PrintingSlot.__table__, PrintingRequest.__table__)
            ]
            Base.metadata.create_all(conn, tables=tables)
            revision = runpy.run_path("alembic/versions/019_exam_printing.py")
            with Operations.context(MigrationContext.configure(conn)):
                revision["upgrade"]()
                revision["downgrade"]()
                revision["upgrade"]()

        async with engine.begin() as conn:
            await conn.execute(text(f"CREATE SCHEMA {schema}"))
            await conn.execute(self.path)
            await conn.run_sync(migrate)
        self.addAsyncCleanup(cleanup)
        self.sessions = async_sessionmaker(engine, expire_on_commit=False, autoflush=False)
        self.users = {}
        async with self.sessions.begin() as db:
            await db.execute(self.path)
            for name, role in (
                ("admin", UserRole.SUPER),
                ("math", UserRole.DEPARTMENT),
                ("bio", UserRole.DEPARTMENT),
                ("student", UserRole.STUDENT),
                ("lecturer", UserRole.LECTURER),
            ):
                dept_id = None
                if role == UserRole.DEPARTMENT:
                    dept_id = uuid4()
                    db.add(
                        Department(id=dept_id, name=name, code=name, email=name + "@example.org")
                    )
                    await db.flush()
                person = User(
                    name=name,
                    role=role,
                    email=name + "@example.org",
                    hashed_password="test",
                    status=UserStatus.ACTIVE,
                    department_id=dept_id,
                )
                db.add(person)
                self.users[name] = person

        app = FastAPI()
        app.include_router(router)

        async def database():
            async with self.sessions.begin() as db:
                await db.execute(self.path)
                yield db

        async def actor(request: Request):
            return self.users[request.headers["actor"]]

        app.dependency_overrides[get_current_user] = actor
        app.dependency_overrides[get_db] = database
        self.client = AsyncClient(app=app, base_url="http://test")
        self.addAsyncCleanup(self.client.aclose)

    async def call(self, who, path, payload=None, code=200):
        response = await self.client.request(
            "POST" if payload is not None else "GET",
            "/exam-printing/" + path,
            headers={"actor": who},
            json=payload,
        )
        self.assertEqual(response.status_code, code, response.text)
        return response.json() if response.content else None

    async def test_workflow(self):
        batch = {"slots": [window(), window("10:30", "12:30")]}
        for actor in ("student", "lecturer"):
            await self.call(actor, "slots", code=403)
        await self.call("math", "slots", batch, 403)
        await self.call("admin", "slots", {"slots": [window(days=-1)]}, 422)
        first, second = await self.call("admin", "slots", batch, 201)
        await self.call(
            "admin", "slots", {"slots": [window("05:00", "06:00"), window("09:00", "10:00")]}, 409
        )
        self.assertEqual((await self.call("math", "slots"))["meta"]["total"], 2)
        data = {"slot_id": first["id"], "paper_count": 3}
        await self.call("admin", "requests", data, 403)
        request = await self.call("math", "requests", data, 201)
        path = "requests/" + request["id"]
        self.assertEqual((await self.call("bio", "slots"))["data"], [second])
        await self.call("bio", path, code=404)
        await self.call("bio", path + "/release", {"reason": "test"}, 404)
        self.assertEqual((await self.call("bio", "requests"))["data"], [])
        await self.call("math", path + "/review", {"decision": "approve"}, 403)
        await self.call("admin", path + "/review", {"decision": "reject"}, 422)
        await self.call(
            "admin", path + "/review", {"decision": "reject", "reason": "Insufficient time"}
        )
        self.assertEqual((await self.call("math", path))["review_reason"], "Insufficient time")
        replacement = await self.call("bio", "requests", data, 201)
        await self.call("admin", path + "/review", {"decision": "approve"}, 409)
        path = "requests/" + replacement["id"]
        await self.call("admin", path + "/review", {"decision": "approve"})
        await self.call("admin", path + "/review", {"decision": "reject", "reason": "late"}, 409)
        await self.call("math", "requests", data, 409)
        released = await self.call("bio", path + "/release", {"reason": "Changed plans"})
        self.assertEqual(released["status"], "withdrawn")
        self.assertTrue(released["reviewed_at"])
        last = await self.call("math", "requests", data, 201)
        for who, slot, total in [("admin", first, 3), ("math", first, 2), ("admin", second, 0)]:
            history = await self.call(who, "requests?slot_id=" + slot["id"])
            self.assertEqual(history["meta"]["total"], total)
        await self.call("admin", "slots/" + first["id"] + "/cancel", {"reason": "Maintenance"}, 204)
        self.assertEqual((await self.call("math", "requests/" + last["id"]))["status"], "cancelled")
        await self.call("bio", "requests", data, 409)
        await self.call("admin", "slots", {"slots": [window()]}, 201)
        async with self.sessions.begin() as db:
            await db.execute(self.path)
            messages = (await db.scalars(select(Notification))).all()
            self.assertEqual(len(messages), 7)
            self.assertTrue(all("Insufficient time" not in n.detail for n in messages))
            self.assertIn("printing.approved", await db.scalars(select(AuditLog.action)))

    async def test_race_and_expiry(self):
        (slot,) = await self.call("admin", "slots", {"slots": [window()]}, 201)
        results = await asyncio.gather(
            *[
                self.client.post(
                    "/exam-printing/requests",
                    headers={"actor": actor},
                    json={"slot_id": slot["id"]},
                )
                for actor in ("bio", "math")
            ]
        )
        self.assertEqual(sorted(r.status_code for r in results), [201, 409])
        pending = await self.call("admin", "requests?status=pending")
        self.assertEqual(pending["meta"]["total"], 1)
        async with self.sessions.begin() as db:
            await db.execute(self.path)
            await db.execute(
                text(
                    "UPDATE printing_slots SET starts_at=now()-interval '2 hours', ends_at=now()-interval '1 hour'"
                )
            )
        self.assertEqual((await self.call("admin", "requests?status=expired"))["meta"]["total"], 1)
        await self.call(
            "admin",
            "requests/" + pending["data"][0]["id"] + "/review",
            {"decision": "approve"},
            409,
        )
