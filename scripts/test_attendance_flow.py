"""Run the attendance API against disposable PostgreSQL and Redis over private Unix sockets.

Run from the repository root with python3 scripts/test_attendance_flow.py.
Requires initdb, pg_ctl, redis-server, httpx and the application's dependencies.
"""
import asyncio
import base64
import hashlib
import hmac
import json
import os
from pathlib import Path
import secrets
import subprocess
import sys
from tempfile import TemporaryDirectory
import time
from datetime import datetime, timedelta, timezone
from uuid import uuid4

from cryptography.hazmat.primitives import serialization
from cryptography.hazmat.primitives.asymmetric import rsa
from httpx import ASGITransport, AsyncClient
from jose import jwt
from sqlalchemy import select, text

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))
APP_ID = "vpaas-magic-cookie-" + uuid4().hex
SIGNING = secrets.token_hex(32)
KEY = rsa.generate_private_key(public_exponent=65537, key_size=2048)


def run():
    os.chdir(ROOT)
    with TemporaryDirectory(prefix="spms-", dir="/tmp") as tmp:
        db = str(Path(tmp) / "pg")
        sock = str(Path(tmp) / "redis.sock")
        env = dict(
            DATABASE_URL=f"postgresql+asyncpg://tester@/postgres?host={tmp}&port=55433",
            REDIS_URL=f"unix://{sock}",
            APP_ENV="test",
            DEBUG="false",
            ALLOWED_HOSTS="localhost",
            JWT_SECRET_KEY=secrets.token_hex(32),
            SECRET_KEY=secrets.token_hex(32),
            JAAS_APP_ID=APP_ID,
            JAAS_API_KEY_ID=APP_ID + "/test",
            JAAS_WEBHOOK_SECRET=SIGNING,
            JAAS_PRIVATE_KEY_BASE64=base64.b64encode(
                KEY.private_bytes(
                    serialization.Encoding.PEM,
                    serialization.PrivateFormat.PKCS8,
                    serialization.NoEncryption(),
                )
            ).decode(),
            POSTGRES_USER="tester",
            POSTGRES_DB="postgres",
            POSTGRES_PASSWORD="unused",
            REDIS_PASSWORD="unused",
            CELERY_BROKER_URL="memory://",
            CELERY_RESULT_BACKEND="cache+memory://",
        )
        os.environ.update(env)
        subprocess.run(
            ["initdb", "-D", db, "-U", "tester", "-A", "trust", "--locale=C", "-E", "UTF8"],
            check=True,
            stdout=subprocess.DEVNULL,
        )
        pg_ctl = ["pg_ctl", "-D", db]
        subprocess.run(
            pg_ctl + ["-l", tmp + "/postgres.log", "-o", f"-k {tmp} -h '' -p 55433", "start"],
            check=True,
        )
        try:
            redis = subprocess.Popen(
                [
                    "redis-server",
                    "--port",
                    "0",
                    "--unixsocket",
                    sock,
                    "--dir",
                    tmp,
                    "--save",
                    "",
                    "--appendonly",
                    "no",
                ],
                stdout=subprocess.DEVNULL,
            )
            try:
                subprocess.run([sys.executable, "-m", "alembic", "upgrade", "head"], check=True)
                asyncio.run(exercise())
            finally:
                redis.terminate()
                redis.wait(timeout=10)
        finally:
            subprocess.run(pg_ctl + ["-m", "fast", "stop"], check=True)


async def exercise():
    from app.core.cache import pool
    from app.core.config import settings
    from app.core.database import AsyncSessionLocal, engine
    from app.main import app

    assert settings.DATABASE_URL == os.environ["DATABASE_URL"]
    assert settings.REDIS_URL == os.environ["REDIS_URL"]
    assert settings.jaas_app_id == APP_ID
    try:
        async with AsyncSessionLocal() as db:
            assert (
                await db.scalar(text("SELECT version_num FROM alembic_version"))
                == "017_attendance_proximity"
            )
            print("PASS fresh migration to 017")
            fixture = await seed(db)
        async with AsyncClient(
            transport=ASGITransport(app=app), base_url="http://localhost"
        ) as client:
            await scenario(client, *fixture)
    finally:
        await pool.disconnect()
        await engine.dispose()


async def seed(db):
    from app.core.security import SecurityService
    from app.models.course import Course, CourseType
    from app.models.department import Department
    from app.models.master_timetable import MasterTimetable, MasterEntry
    from app.models.registration import CourseRegistration, RegistrationStatus, RegistrationType
    from app.models.role import Permission, Role
    from app.models.semester import Semester
    from app.models.schedule_item import ScheduleItem, ScheduleItemStatus
    from app.models.user import User, UserRole, UserStatus

    now = datetime.now(timezone.utc)
    department = Department(name="Test Department", code="QA", email="qa@example.com")
    semester = Semester(
        academic_year="2026/2027",
        number=1,
        label="Test",
        is_active=True,
        start_date=now - timedelta(days=30),
        end_date=now + timedelta(days=30),
    )
    db.add_all([department, semester])
    await db.flush()
    permissions = [Permission(name=p, code="attendance." + p) for p in ("view", "record", "manage")]
    lecturer = Role(name="Teaching", code="teaching", permissions=permissions[:2])
    timetable = Permission(name="View timetable", code="timetable.view")
    student = Role(name="Learning", code="learning", permissions=[permissions[0], timetable])
    admin = Role(name="Department", code="department", permissions=permissions)
    password = secrets.token_urlsafe(15)
    hashed = SecurityService.get_password_hash(password)
    users = {}
    for name in ("owner", "other", "admin", "present", "short", "absent", "dropped"):
        role = lecturer if name in ("owner", "other") else admin if name == "admin" else student
        kind = {lecturer: UserRole.LECTURER, student: UserRole.STUDENT, admin: UserRole.DEPARTMENT}[
            role
        ]
        users[name] = User(
            name=name,
            email=name + "@example.com",
            hashed_password=hashed,
            role=kind,
            department_id=department.id,
            status=UserStatus.ACTIVE,
            roles=[role],
        )
    users["super"] = User(
        name="Test scheduler",
        role=UserRole.SUPER,
        email="super@example.com",
        status=UserStatus.ACTIVE,
        hashed_password=hashed,
    )
    db.add_all(users.values())
    await db.flush()
    course = Course(
        code="QA101",
        title="Test",
        lecturer_id=users["owner"].id,
        type=CourseType.CORE,
        department_id=department.id,
        credit_hours=3,
        student_count=3,
    )
    master = MasterTimetable(
        semester_id=semester.id, level=100, filename="test.xlsx", uploaded_by_id=users["super"].id
    )
    master.entries = [
        MasterEntry(level=100, day=0, period=period, subject="FREE", venue_code="N3", is_free=True)
        for period in (10, 11)
    ]
    db.add(master)
    db.add(course)
    await db.flush()
    for day, lecturer_id in enumerate([users["owner"].id, users["other"].id, None]):
        db.add(
            ScheduleItem(
                semester_id=semester.id,
                department_id=department.id,
                course_id=course.id,
                lecturer_id=lecturer_id,
                day=day,
                start="09:00",
                end="10:00",
                venue_code="QA",
                mode="virtual",
                status=ScheduleItemStatus.PUBLISHED,
            )
        )
    for name in ("present", "short", "absent", "dropped"):
        db.add(
            CourseRegistration(
                course_id=course.id,
                semester_id=semester.id,
                student_id=users[name].id,
                status=RegistrationStatus.DROPPED
                if name == "dropped"
                else RegistrationStatus.REGISTERED,
                registration_type=RegistrationType.CORE,
                credits=3,
                level=100,
            )
        )
    await db.commit()
    return {name: str(u.id) for name, u in users.items()}, str(course.id), password


async def request_slot(client, headers, semester_id, course):
    base = "/api/slot-requests"
    body = dict(
        course_id=course,
        semester_id=str(semester_id),
        level=100,
        day=0,
        venue_code="N3",
        start_period=11,
        period_count=1,
    )
    adjacent = await client.post(base, headers=headers, json=dict(body, start_period=10))
    assert adjacent.status_code == 201
    checked = await client.post(base + "/check", headers=headers, json=body)
    assert checked.json() == {"blocking": False, "clashes": []}
    created = await client.post(base, headers=headers, json=body)
    assert created.status_code == 201 and created.json()["status"] == "Pending"
    duplicate = await client.post(base, headers=headers, json=body)
    assert duplicate.status_code == 422
    assert {c["kind"] for c in duplicate.json()["detail"]["clashes"]} == {
        "pending-venue",
        "lecturer",
    }
    approved = await client.post(base + "/" + created.json()["id"] + "/approve", headers=headers)
    assert approved.status_code == 200
    item = approved.json()["schedule_item"]
    assert (item["start"], item["end"], item["source"]) == ("18:30", "19:20", "request")
    blocked = await client.post(base + "/check", headers=headers, json=body)
    assert blocked.json()["blocking"] and any(
        c["kind"] == "venue-taken" for c in blocked.json()["clashes"]
    )
    listed = await client.get(base, params={"semester_id": str(semester_id)}, headers=headers)
    assert listed.status_code == 200
    assert {r["start_period"]: r["status"] for r in listed.json()["data"]} == {
        10: "Pending",
        11: "Approved",
    }
    print("PASS slot submission, pending and approved conflicts, adjacent periods and approval")
    return item["id"]


async def scenario(client, ids, course, password):
    auth = {}
    for name in ids:
        response = await client.post(
            "/api/auth/login", json={"email": name + "@example.com", "password": password}
        )
        assert response.status_code == 200, (name, response.status_code)
        auth[name] = {"Authorization": "Bearer " + response.json()["access_token"]}
    print("PASS real login and Redis sessions for eight accounts")

    async def call(who, method, path, expected=200, **kwargs):
        response = await client.request(
            method, "/api/attendance" + path, headers=auth.get(who, {}), **kwargs
        )
        assert response.status_code == expected, (
            who,
            method,
            path.split("?")[0],
            response.status_code,
            expected,
        )
        if "application/json" in response.headers["content-type"]:
            return response.json()
        return response.text

    today = datetime.now(timezone.utc).date().isoformat()
    data = dict(
        course_id=course, date=today, start_time="09:00", end_time="10:00", session_type="virtual"
    )
    await call(None, "GET", "/sessions", 403)
    await call("present", "POST", "/sessions", 403, json=data)
    await call("other", "POST", "/sessions", 403, json=data)
    await call("owner", "POST", "/sessions", 422, json=dict(data, minimum_attendance_percent=0))
    module = await call(None, "GET", "/lecture.js")
    assert "mountLecture" in module

    async def create(mode):
        session = await call("owner", "POST", "/sessions", 201, json=dict(data, session_type=mode))
        assert session["schedule_item_id"] == data.get("schedule_item_id")
        path = "/sessions/" + session["id"]
        assert session["expected_count"] == 3 and session["status"] == "scheduled"
        await call("other", "POST", path + "/open", 403)
        await call("present", "POST", path + "/meeting", 404 if mode == "in-person" else 409)
        opened = await call("owner", "POST", path + "/open")
        assert opened["status"] == "live"
        await call("owner", "POST", path + "/open", 409)
        return path

    from app.core.database import AsyncSessionLocal
    from app.models.semester import Semester

    async with AsyncSessionLocal() as db:
        semester_id = await db.scalar(select(Semester.id).where(Semester.is_active.is_(True)))
    url = f"/api/schedule?semester_id={semester_id}&page=1&page_size=25"
    own = await client.get(url, headers=auth["owner"])
    assert own.status_code == 200
    assert own.json()["meta"]["total"] == 2
    assert [slot["day"] for slot in own.json()["data"]] == [0, 2]
    slot_id = own.json()["data"][0]["id"]
    assert (await client.get(url, headers=auth["present"])).status_code == 403
    other = await client.get(url, headers=auth["other"])
    assert other.json()["meta"]["total"] == 1
    foreign_id = other.json()["data"][0]["id"]
    assert (
        await client.get("/api/schedule/" + foreign_id, headers=auth["owner"])
    ).status_code == 404
    assert (await client.get("/api/schedule/" + slot_id, headers=auth["owner"])).status_code == 200
    for invalid in (foreign_id, str(uuid4())):
        await call("owner", "POST", "/sessions", 404, json=dict(data, schedule_item_id=invalid))
    print("PASS lecturer schedule scoping, unassigned slot fallback and invalid links")

    data["schedule_item_id"] = await request_slot(client, auth["super"], semester_id, course)
    path = await create("virtual")
    del data["schedule_item_id"]
    for who in ("present", "owner"):
        sessions = await call(who, "GET", "/sessions?status=live&date=" + today)
        assert sessions["meta"]["total"] == 1
    for who in ("other", "dropped"):
        assert not (await call(who, "GET", "/sessions"))["data"]
        await call(who, "POST", path + "/meeting", 403)
    await call("owner", "GET", path + "/qr", 409)
    await call("present", "GET", path + "/meeting/roster", 403)
    await call("other", "GET", path + "/meeting/roster", 403)
    await call("other", "POST", path + "/close", 403)
    await call("owner", "GET", path + "/report", 409)
    await call("owner", "GET", f"/sessions/{uuid4()}/report", 404)
    print("PASS session creation, discovery, registration and permissions")

    rooms = set()
    public = KEY.public_key().public_bytes(
        serialization.Encoding.PEM, serialization.PublicFormat.SubjectPublicKeyInfo
    )
    for whom in ("owner", "present", "short"):
        access = await call(whom, "POST", path + "/meeting")
        claims = jwt.decode(
            access["jwt"], public, algorithms=["RS256"], audience="jitsi", issuer="chat"
        )
        assert claims["sub"] == APP_ID and claims["context"]["user"]["id"] == ids[whom]
        assert claims["context"]["user"]["moderator"] == ("true" if whom == "owner" else "false")
        assert access["room_name"] == APP_ID + "/" + claims["room"]
        assert jwt.get_unverified_header(access["jwt"])["kid"] == APP_ID + "/test"
        rooms.add(access["room_name"])
    assert len(rooms) == 1
    room = rooms.pop()
    print("PASS lecturer and student room token signature, identity and moderator assignment")

    from app.models.attendance import AttendanceSession, JaaSEvent
    from uuid import UUID

    start = datetime.now(timezone.utc).replace(microsecond=0) - timedelta(minutes=61)
    session_id = UUID(path.split("/")[-1])
    async with AsyncSessionLocal() as db:
        # Simulate an hour of elapsed lecture time without sleeping.
        (await db.get(AttendanceSession, session_id)).opened_at = start
        await db.commit()

    def event(kind, second, who="owner", device="a"):
        return {
            "appId": APP_ID,
            "fqn": room,
            "sessionId": "qa-meeting",
            "idempotencyKey": str(uuid4()),
            "timestamp": int(start.timestamp() + second) * 1000,
            "eventType": kind,
            "data": {"id": ids[who], "participantJid": who + "-" + device + "@8x8.vc"},
        }

    async def send(item, *, bad=False):
        payload = json.dumps(item).encode()
        stamp = str(int(time.time()))
        mac = hmac.digest(SIGNING.encode(), stamp.encode() + b"." + payload, hashlib.sha256)
        header = f"t={stamp},v1={base64.b64encode(mac).decode()}"
        response = await client.post(
            "/api/attendance/webhooks/jaas",
            content=payload + (b" " if bad else b""),
            headers={"X-Jaas-Signature": header, "Content-Type": "application/json"},
        )
        assert response.status_code == (401 if bad else 200), response.status_code
        return response.json().get("status")

    created = event("ROOM_CREATED", 0)
    await send(created, bad=True)
    assert not (await call("owner", "GET", path + "/meeting/roster"))["receiving_events"]
    join = event("PARTICIPANT_JOINED", 0, "present")
    results = await asyncio.gather(*(send(join) for _ in range(6)))
    assert results.count("accepted") == 1 and results.count("duplicate") == 5
    await send(created)
    assert await send(dict(event("ROOM_DESTROYED", 20), sessionId="another")) == "ignored"
    roster = await call("owner", "GET", path + "/meeting/roster")
    assert [s["student_id"] for s in roster["students"] if s["online"]] == [ids["present"]]
    assert not (await call("owner", "GET", "/records"))["data"]
    print("PASS signed callback, tamper rejection, concurrent retries and live roster")

    # Union [0,1800] and [2700,3600] gives exactly 75%. Second attendee misses by one second.
    end = event("ROOM_DESTROYED", 3600)
    batch = [
        event("PARTICIPANT_LEFT", 1800, "present", "b"),
        event("PARTICIPANT_JOINED", 600, "present", "b"),
        event("PARTICIPANT_LEFT", 900, "present"),
        event("PARTICIPANT_JOINED", 2700, "present", "c"),
        event("PARTICIPANT_JOINED", 0, "short"),
        end,
        end,
    ]
    await asyncio.gather(*(send(item) for item in batch))
    assert (await call("owner", "GET", "/sessions?status=completed"))["meta"]["total"] == 1
    assert (await call("owner", "GET", "/records"))["meta"]["stats"]["present"] == 2
    await send(event("PARTICIPANT_LEFT", 2699, "short"))
    roster = await call("owner", "GET", path + "/meeting/roster")
    assert {s["name"]: s["seconds"] for s in roster["students"]} == {
        "present": 2700,
        "short": 2699,
        "absent": 0,
    }
    assert not any(s["online"] for s in roster["students"])
    records = (await call("owner", "GET", "/records"))["data"]
    assert len(records) == 3
    assert {r["student_id"]: r["status"] for r in records} == {
        ids["present"]: "Present",
        ids["short"]: "Absent",
        ids["absent"]: "Absent",
    }
    async with AsyncSessionLocal() as db:
        assert (
            len(
                (
                    await db.scalars(select(JaaSEvent).where(JaaSEvent.session_id == session_id))
                ).all()
            )
            == 9
        )
    await call("present", "POST", path + "/meeting", 409)
    assert (await call("owner", "POST", path + "/close"))["present_count"] == 1
    print(
        "PASS automatic close, concurrent events, reconnects, multiple devices, 75% boundary and late correction"
    )

    assert len((await call("present", "GET", "/records"))["data"]) == 1
    assert not (await call("present", "GET", "/records?student_id=" + ids["short"]))["data"]
    assert not (await call("other", "GET", "/records"))["data"]
    csv = await call("admin", "GET", "/export")
    assert "QA101,present," in csv and "Present,Virtual session" in csv
    row = next(r for r in records if r["student_id"] == ids["short"])
    patch_path = "/records/" + row["id"] + "?record_status=Excused"
    await call("present", "PATCH", patch_path, 403)
    await call("admin", "PATCH", patch_path)
    await send(event("PARTICIPANT_LEFT", 3600, "owner"))
    assert (await call("short", "GET", "/records"))["data"][0]["status"] == "Excused"
    for who in ("present", "other", "admin"):
        await call(who, "GET", path + "/report", 403)
    report = await call("owner", "GET", path + "/report")
    assert report["total_duration_seconds"] == 3600 and report["session_id"] == str(session_id)
    assert [report[k + "_count"] for k in ("present", "late", "absent", "excused")] == [1, 0, 1, 1]
    by_name = {s["name"]: s for s in report["students"]}
    assert set(by_name) == {"present", "short", "absent"}
    attendee = by_name["present"]
    assert attendee["attendance_percentage"] == 75 and attendee["total_duration_seconds"] == 2700
    assert attendee["qualified"] and attendee["attendance_status"] == "Present"
    assert attendee["join_count"] == 3 and attendee["qr_check_in_at"] is None
    intervals = attendee["participation_history"]
    assert [i["duration_seconds"] for i in intervals] == [900, 1200, 900]
    assert datetime.fromisoformat(attendee["first_join"]) == start
    assert datetime.fromisoformat(attendee["last_leave"]) == start + timedelta(seconds=1800)
    assert intervals[-1]["left_at"] is None
    assert by_name["absent"]["participation_history"] == [] and by_name["absent"]["first_join"] is None
    assert by_name["short"]["attendance_status"] == "Excused" and not by_name["short"]["qualified"]
    assert by_name["short"]["attendance_percentage"] == 74.97
    print("PASS completed report, permissions, concurrent devices, missing leave and saved override")
    print("PASS report visibility, CSV export and manual correction after late callbacks")

    for mode in ("hybrid", "in-person"):
        path = await create(mode)
        qr = await call("owner", "GET", path + "/qr")
        check = "/check-in?token=" + qr["token"]
        await call("dropped", "POST", check, 400)
        await call("present", "POST", check)
        await call("present", "POST", check)
        await call(
            "owner",
            "POST",
            "/records",
            201,
            json={
                "session_id": path.split("/")[-1],
                "student_id": ids["short"],
                "status": "Excused",
            },
        )
        result = await call("owner", "POST", path + "/close")
        assert [result[k + "_count"] for k in ("present", "absent", "excused")] == [1, 1, 1]
        report = await call("owner", "GET", path + "/report")
        by_name = {s["name"]: s for s in report["students"]}
        assert by_name["present"]["qr_check_in_at"] == by_name["present"]["recorded_at"] is not None
        assert by_name["present"]["join_count"] == 0 and by_name["present"]["attendance_status"] == "Present"
        assert by_name["short"]["source"] == "Manual entry" and by_name["short"]["qr_check_in_at"] is None
        if mode == "in-person":
            assert by_name["present"]["attendance_percentage"] is None
        await call("present", "POST", check, 400)
    print("PASS hybrid and physical QR, duplicate scans, manual excuses and closed sessions")

    from app.models.venue import Venue, VenueType

    async with AsyncSessionLocal() as db:
        db.add(Venue(code="LAB1", building="Science", room_number="1", type=VenueType.LABORATORY,
                     latitude="5.65", longitude="-0.19"))
        await db.commit()
    session = await call("owner", "POST", "/sessions", 201, json=data)
    path = "/sessions/" + session["id"]
    changes = dict(session_type="in-person", venue_code="LAB1", proximity_radius_m=50,
                   schedule_item_id=slot_id, end_time="11:00")
    await call("other", "PATCH", path, 403, json=changes)
    await call("present", "PATCH", path, 403, json=changes)
    for invalid in ({}, {"course_id": course}, {"date": None}, {"start_time": "10:01"},
                    {"end_time": "25:00"}, {"proximity_radius_m": 50}, dict(changes, venue_code="missing")):
        await call("owner", "PATCH", path, 422, json=invalid)
    await call("owner", "PATCH", path, 404, json={"schedule_item_id": foreign_id})
    edited = await call("owner", "PATCH", path, json=changes)
    assert all(edited[k] == v for k, v in changes.items())
    edited = await call("owner", "PATCH", path, json={"schedule_item_id": None})
    assert edited["schedule_item_id"] is None and edited["proximity_radius_m"] == 50
    await call("owner", "POST", path + "/open")
    await call("owner", "PATCH", path, 409, json=changes)
    await call("owner", "POST", path + "/meeting", 404)
    await call("present", "GET", path + "/qr", 403)
    qr = await call("owner", "GET", path + "/qr")
    assert base64.b64decode(qr["qr_png_base64"]).startswith(b"\x89PNG")
    assert qr["proximity_radius_m"] == 50
    near = dict(token=qr["token"], latitude=5.6504, longitude=-0.19)
    await call("owner", "POST", "/check-in", 403, json=near)
    await call("present", "POST", "/check-in?token=" + qr["token"], 422)
    await call("present", "POST", "/check-in", 422, json=dict(near, latitude=91))
    await call("present", "POST", "/check-in", 403, json=dict(near, latitude=5.6505))
    assert (await call("present", "POST", "/check-in", json=near))["status"] == "Present"
    async with AsyncSessionLocal() as db:
        await db.execute(text("UPDATE attendance_sessions SET opened_at = now() - interval '16 minutes' WHERE id = :id"),
                         {"id": session["id"]})
        await db.commit()
    assert (await call("present", "POST", "/check-in", json=near))["status"] == "Present"
    assert (await call("short", "POST", "/check-in", json=near))["status"] == "Late"
    result = await call("owner", "POST", path + "/close")
    assert [result[k + "_count"] for k in ("present", "late", "absent")] == [1, 1, 1]
    await call("owner", "PATCH", path, 409, json=changes)
    print("PASS scheduled edits, QR image, venue proximity, repeat scans, lateness and final counts")

    if "--browser" in sys.argv:
        session = await call("owner", "POST", "/sessions", 201, json=data)
        await browser_test(client, session, ids, auth, event, send)


async def browser_test(client, session, ids, auth, event, send):
    """Route all browser traffic in process. Never load a real provider script."""
    from playwright.async_api import async_playwright, expect

    errors, requests = [], []
    rooms = {}
    fake = """
    window.JitsiMeetExternalAPI = class {
      constructor(domain, options) {
        this.listeners = {};
        this.frame = document.createElement('iframe');
        this.frame.title = 'Simulated meeting';
        options.parentNode.append(this.frame);
        window.meeting = this;
        setTimeout(() => this.listeners.videoConferenceJoined(), 20);
      }
      addListener(name, listener) { this.listeners[name] = listener; }
      dispose() { this.frame.remove(); }
      executeCommand(command) {
        window.command = command;
        this.listeners.videoConferenceLeft();
      }
    };
    """
    async with async_playwright() as playwright:
        browser = await playwright.chromium.launch(channel="chrome", headless=True)
        try:

            async def mount(name):
                page = await browser.new_page(service_workers="block")
                page.on("pageerror", lambda error: errors.append(str(error)))

                async def respond(route):
                    req = route.request
                    if req.url == "https://localhost/":
                        await route.fulfill(content_type="text/html", body='<div id="app"></div>')
                    elif req.url == f"https://8x8.vc/{APP_ID}/external_api.js":
                        await route.fulfill(content_type="text/javascript", body=fake)
                    elif req.url.startswith("https://localhost/api/attendance/"):
                        path = req.url.removeprefix("https://localhost")
                        requests.append((name, req.method, path))
                        response = await client.request(req.method, path, headers=auth[name])
                        if path.endswith("/meeting") and response.is_success:
                            rooms[name] = response.json()["room_name"]
                        await route.fulfill(
                            status=response.status_code,
                            body=response.content,
                            content_type=response.headers["content-type"],
                        )
                    else:
                        errors.append("Unexpected network request")
                        await route.abort()

                await page.route("**/*", respond)
                await page.goto("https://localhost/")
                await page.evaluate(
                    """async ([session, user]) => {
                    const {mountLecture} = await import('/api/attendance/lecture.js');
                    mountLecture(document.querySelector('#app'), session, user, async (path, body, method='POST') => {
                        const response = await fetch(path, {method});
                        const data = await response.json();
                        if (!response.ok) throw new Error(data.detail);
                        return data;
                    });
                }""",
                    [session, ids[name]],
                )
                return page

            host, student = await mount("owner"), await mount("present")
            await expect(student.locator("#close")).to_be_hidden()
            await student.locator("#join").click()
            await expect(student.get_by_role("alert")).to_contain_text("not live")
            await host.get_by_text("Start lecture").click()
            await expect(host.locator("h3")).to_contain_text("0 of 3 online")
            await student.get_by_text("Join lecture").click()
            await expect(student.get_by_role("status")).to_contain_text("time connected")
            assert rooms["present"] == rooms["owner"]

            async def deliver(kind, name):
                item = event(kind, 0, name)
                item.update(
                    fqn=rooms[name], timestamp=int(time.time() * 1000), sessionId="browser-room"
                )
                assert await send(item) == "accepted"

            await deliver("ROOM_CREATED", "owner")
            await deliver("PARTICIPANT_JOINED", "present")
            await expect(host.locator("h3")).to_contain_text("1 of 3 online", timeout=15000)
            await expect(host.locator("li.online")).to_contain_text("present")
            assert not any(who == "present" and url.endswith("/roster") for who, _, url in requests)
            await host.get_by_text("End lecture").click()
            await expect(host.get_by_role("status")).to_contain_text("Lecture ended")
            assert await host.evaluate("window.command") == "endConference"
            await deliver("ROOM_DESTROYED", "owner")
            await expect(host.locator("iframe")).to_have_count(0)
            assert not errors, errors
            print(
                "PASS isolated Chrome lecturer and student views, early join rejection, live roster and end call"
            )
        finally:
            await browser.close()


if __name__ == "__main__":
    run()
