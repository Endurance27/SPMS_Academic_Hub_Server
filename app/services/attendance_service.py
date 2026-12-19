import uuid
from collections import Counter
import base64
from io import BytesIO
from math import radians, sin, cos, asin, sqrt

import qrcode
from qrcode.image.pure import PyPNGImage
import hmac
import time
from typing import Optional, List, Dict
from datetime import date as Date, datetime, timezone, timedelta

from fastapi import HTTPException
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from app.models.attendance import AttendanceSession, AttendanceRecord, AttendanceStatus, AttendanceRecordStatus, JaaSEvent
from app.models.course import Course
from app.models.registration import CourseRegistration
from app.models.user import User, UserRole
from app.repositories.venue_repository import VenueRepository
from app.models.semester import Semester
from app.repositories.schedule_item_repository import ScheduleItemRepository
from app.services import jitsi_service as jitsi
from app.repositories.attendance_repository import AttendanceRepository, active_registrations


def session_datetime(value: Date | datetime) -> datetime:
    if not isinstance(value, datetime):
        return datetime.combine(value, datetime.min.time(), tzinfo=timezone.utc)
    return value if value.tzinfo else value.replace(tzinfo=timezone.utc)


class AttendanceService:
    def __init__(self, db: AsyncSession):
        self.db = db
        self.repo = AttendanceRepository(db)

    async def list_sessions(
        self,
        status: Optional[str],
        course_id: Optional[uuid.UUID],
        department_id: Optional[uuid.UUID],
        date: Optional[Date],
        user: User,
        skip: int = 0,
        limit: int = 25,
    ) -> tuple[List[Dict], int, Dict]:
        """List attendance sessions. Returns (items, total, status_counts)."""
        sessions, total = await self.repo.list_sessions_filtered(
            status=status,
            course_id=course_id,
            department_id=department_id,
            date=date,
            user_role=user.role,
            user_department_id=user.department_id,
            user_id=user.id,
            skip=skip,
            limit=limit,
        )

        result = []
        for session in sessions:
            result.append(await self._session_to_dict(session))

        counts = {
            "Live": sum(1 for s in sessions if s.status == AttendanceStatus.LIVE),
            "Completed": sum(1 for s in sessions if s.status == AttendanceStatus.COMPLETED),
            "Missed": sum(1 for s in sessions if s.status == AttendanceStatus.MISSED),
        }

        return result, total, counts

    @staticmethod
    def _authorize_course(course, user):
        if not course:
            raise HTTPException(404, "Course not found")
        if user.role == UserRole.SUPER or (user.role == UserRole.LECTURER and course.lecturer_id == user.id):
            return
        if user.role == UserRole.DEPARTMENT and user.department_id == course.department_id:
            return
        raise HTTPException(403, "Course outside your teaching assignment")

    async def _validate_settings(self, data, course, user):
        self._authorize_course(course, user)
        if data["start_time"] >= data["end_time"]:
            raise HTTPException(422, "End time must be after start time")
        mode = data.get("session_type", "in-person")
        if mode != "in-person" and user.id != course.lecturer_id:
            raise HTTPException(403, "Only the assigned lecturer can create this meeting")
        schedule_id = data.get("schedule_item_id")
        if schedule_id is not None:
            slot = await ScheduleItemRepository(self.db).get_visible(schedule_id, user)
            if not slot:
                raise HTTPException(404, "Schedule item not found")
            if slot.course_id != course.id:
                raise HTTPException(422, "Schedule item does not belong to this course")
            active_semester = await self.db.scalar(select(Semester.id).where(Semester.is_active.is_(True)))
            if slot.semester_id != active_semester:
                raise HTTPException(422, "Schedule item must belong to the active semester")

        if data.get("proximity_radius_m") is not None:
            if mode == "virtual":
                raise HTTPException(422, "Proximity applies only to in-person or hybrid sessions")
            data["venue_code"] = (data.get("venue_code") or "").strip().upper()
            await self._venue_location(data["venue_code"])

    async def _venue_location(self, code):
        venue = await VenueRepository(self.db).get_by_code(code) if code else None
        if venue:
            try:
                lat, lon = float(venue.latitude), float(venue.longitude)
                if -90 <= lat <= 90 and -180 <= lon <= 180:
                    return lat, lon
            except (TypeError, ValueError):
                pass
        raise HTTPException(422, "Proximity requires a venue with valid latitude and longitude")

    async def update_session(self, session_id, changes, user):
        session = await self._owned_session(session_id, user)
        if session.status != AttendanceStatus.SCHEDULED:
            raise HTTPException(409, "Only scheduled sessions can be edited")
        data = {key: getattr(session, key) for key in (
            "session_type", "schedule_item_id", "start_time", "end_time", "venue_code", "proximity_radius_m"
        )}
        data.update(changes)
        course = await self._get_course(session.course_id)
        await self._validate_settings(data, course, user)
        if data["session_type"] == "in-person":
            session.jitsi_room_name = None
        elif not session.jitsi_room_name:
            session.jitsi_room_name = f"spms-{uuid.uuid4().hex}"
        for key in changes:
            setattr(session, key, session_datetime(data[key]) if key == "date" else data[key])
        await self.db.commit()
        await self.db.refresh(session)
        return await self._session_to_dict(session)

    async def create_session(self, data: Dict, user: User) -> Dict:
        """Create attendance session"""
        course = await self._get_course(data["course_id"])
        if not course:
            raise HTTPException(404, "Course not found")

        await self._validate_settings(data, course, user)
        mode = data.get("session_type", "in-person")
        schedule_id = data.get("schedule_item_id")
        enrolled_count = len(await self._get_enrolled_students(course.id))

        session = AttendanceSession(
            course_id=data["course_id"],
            schedule_item_id=schedule_id,
            lecturer_id=user.id,
            date=session_datetime(data["date"]),
            session_type=mode,
            minimum_attendance_percent=data.get("minimum_attendance_percent", 75),
            jitsi_room_name=f"spms-{uuid.uuid4().hex}" if mode != "in-person" else None,
            start_time=data["start_time"],
            end_time=data["end_time"],
            venue_code=data.get("venue_code"),
            proximity_radius_m=data.get("proximity_radius_m"),
            status=AttendanceStatus.SCHEDULED,
            expected_count=enrolled_count
        )

        self.db.add(session)
        await self.db.commit()
        await self.db.refresh(session)

        return await self._session_to_dict(session)

    async def open_session(self, session_id: uuid.UUID, user: User) -> Dict:
        session = await self._owned_session(session_id, user)
        if session.status != AttendanceStatus.SCHEDULED:
            raise HTTPException(409, "Only scheduled sessions can be opened")
        if session.jitsi_room_name:
            jitsi.signing_key()
        if session.proximity_radius_m is not None:
            session.venue_latitude, session.venue_longitude = await self._venue_location(session.venue_code)
        session.status = AttendanceStatus.LIVE
        session.opened_at = datetime.now(timezone.utc)
        if session.session_type != "virtual":
            session.qr_secret = uuid.uuid4().hex
        session.qr_rotation_seconds = 30

        await self.db.commit()
        await self.db.refresh(session)

        return await self._session_to_dict(session)

    async def get_qr_token(self, session_id: uuid.UUID, user: User) -> Dict:
        """Get rotating QR token"""
        session = await self.repo.get_session_by_id(session_id)
        if not session or session.lecturer_id != user.id:
            raise HTTPException(403, "Invalid session")

        if session.status != AttendanceStatus.LIVE or not session.qr_secret:
            raise HTTPException(409, "QR check-in is unavailable")

        window = int(time.time() // session.qr_rotation_seconds)
        token = self._qr_code(session, window)
        image = BytesIO()
        qrcode.make(token, image_factory=PyPNGImage).save(image)
        return {
            "token": token,
            "expires_at": (window + 1) * session.qr_rotation_seconds,
            "qr_png_base64": base64.b64encode(image.getvalue()).decode("ascii"),
            "proximity_radius_m": session.proximity_radius_m,
        }

    @staticmethod
    def _qr_code(session, window):
        return hmac.new(session.qr_secret.encode(), str(window).encode(), "sha256").hexdigest()[:8]

    def _valid_token(self, session, token):
        if not session or session.status != AttendanceStatus.LIVE or not session.qr_secret or session.session_type == "virtual":
            return False
        window = int(time.time() // session.qr_rotation_seconds)
        return any(hmac.compare_digest(token.lower(), self._qr_code(session, w)) for w in (window, window - 1))

    @staticmethod
    def _check_proximity(session, latitude, longitude):
        if session.proximity_radius_m is None:
            return
        if latitude is None or longitude is None:
            raise HTTPException(422, "This session requires latitude and longitude")
        if session.venue_latitude is None or session.venue_longitude is None:
            raise HTTPException(409, "Session location unavailable")
        lat1, lat2 = radians(session.venue_latitude), radians(latitude)
        delta_lon = radians(longitude - session.venue_longitude)
        haversine = sin((lat2 - lat1) / 2)**2 + cos(lat1) * cos(lat2) * sin(delta_lon / 2)**2
        distance_m = 2 * 6371000 * asin(sqrt(min(1, haversine)))
        if distance_m > session.proximity_radius_m:
            raise HTTPException(403, "Outside the permitted attendance radius")

    async def check_in(self, token: str, user: User, latitude=None, longitude=None) -> Dict:
        if user.role != UserRole.STUDENT:
            raise HTTPException(403, "Only students can check in")
        sessions = await self.repo.get_live_sessions_for_student(user.id)
        for session in sessions:
            if not self._valid_token(session, token):
                continue
            session = await self.repo.get_session_by_id(session.id, lock=True)
            if not self._valid_token(session, token):
                continue
            self._check_proximity(session, latitude, longitude)
            existing = await self.repo.get_record(session.id, user.id)
            if existing:
                return {"status": existing.status, "session_id": str(session.id)}

            now = datetime.now(timezone.utc)
            late = now > session.opened_at + timedelta(minutes=15)
            status = AttendanceRecordStatus.LATE if late else AttendanceRecordStatus.PRESENT
            self.db.add(AttendanceRecord(
                session_id=session.id, course_id=session.course_id, student_id=user.id,
                status=status, source="QR scan", recorded_by_id=user.id, recorded_at=now,
            ))
            await self.db.commit()
            return {"status": status, "session_id": str(session.id)}

        raise HTTPException(400, "Invalid or expired token")

    async def _owned_session(self, session_id, user):
        session = await self.repo.get_session_by_id(session_id, lock=True)
        if not session:
            raise HTTPException(404, "Session not found")
        if session.lecturer_id != user.id:
            raise HTTPException(403, "Only the session lecturer can do this")
        return session

    async def meeting(self, session_id, user):
        session = await self.repo.get_session_by_id(session_id)
        if not session or not session.jitsi_room_name:
            raise HTTPException(404, "Meeting not found")
        if session.status != AttendanceStatus.LIVE:
            raise HTTPException(409, "Meeting is not live")
        enrolled = await self._get_enrolled_students(session.course_id)
        return jitsi.meeting_access(session, user, enrolled)

    async def roster(self, session_id, user):
        session = await self.repo.get_session_by_id(session_id)
        if not session or not session.jitsi_room_name or not session.opened_at:
            raise HTTPException(404, "Meeting not found")
        if user.id != session.lecturer_id:
            raise HTTPException(403, "Only the lecturer can see this roster")
        events = await jitsi.events_for(self.db, session)
        end = session.closed_at or datetime.now(timezone.utc)
        start, durations, joined, online, qualified = jitsi.summarize(session, events, end)
        if session.closed_at:
            records = await self.repo.get_records_by_session(session.id)
            enrolled = {r.student_id for r in records}
        else:
            enrolled = await self._get_enrolled_students(session.course_id)
        students = await self.db.execute(
            select(User.id, User.name, User.student_number).where(User.id.in_(enrolled)).order_by(User.name)
        )
        roster = [{
            "student_id": student.id, "name": student.name, "student_number": student.student_number,
            "online": not session.closed_at and student.id in online, "first_join": joined.get(student.id),
            "late": student.id in joined and joined[student.id] > start + timedelta(minutes=15),
            "seconds": int(durations[student.id].total_seconds()), "qualified": student.id in qualified,
        } for student in students]
        return {"students": roster, "minimum_attendance_percent": session.minimum_attendance_percent,
                "status": session.status.value, "receiving_events": bool(events)}

    async def session_report(self, session_id, user):
        session = await self.repo.get_session_by_id(session_id)
        if not session:
            raise HTTPException(404, "Session not found")
        if session.lecturer_id != user.id:
            raise HTTPException(403, "Only the session lecturer can view this report")
        if session.status != AttendanceStatus.COMPLETED:
            raise HTTPException(409, "Report available after session completion")

        records = {r.student_id: r for r in await self.repo.get_records_by_session(session.id)}
        counts = Counter(r.status for r in records.values())
        start, end = session.opened_at, session.closed_at
        events, history, durations, qualified = [], {}, {}, set()
        virtual = bool(session.jitsi_room_name and start and end)
        if virtual:
            events = await jitsi.events_for(self.db, session)
            start, durations, _, _, qualified = jitsi.summarize(session, events, end, history=history)
        # A manually created register can have no measured class times.
        elapsed = max(0.0, (end - start).total_seconds()) if start and end else None

        # Include verified student joiners who dropped before finalization, without
        # fabricating a saved result or counting the host as a student.
        students = await self.db.execute(
            select(User.id, User.name, User.student_number).where(
                User.id.in_(records.keys()) |
                (User.id.in_(history.keys()) & (User.role == UserRole.STUDENT))
            ).order_by(User.name, User.id)
        )
        rows = []
        for student in students:
            uid = student.id
            record = records.get(uid)
            intervals = history.get(uid, [])
            seconds = durations.get(uid, timedelta()).total_seconds()
            rows.append({
                "student_id": uid, "name": student.name, "student_number": student.student_number,
                "record_id": record.id if record else None,
                "attendance_status": record.status.value if record else None,
                "source": record.source if record else None,
                "recorded_at": record.recorded_at if record else None,
                "note": record.note if record else None,
                "qr_check_in_at": record.recorded_at if record and record.source == "QR scan" else None,
                "first_join": intervals[0]["joined_at"] if intervals else None,
                "last_leave": max((i["left_at"] for i in intervals if i["left_at"]), default=None),
                "join_count": len(intervals), "participation_history": intervals,
                "total_duration_seconds": seconds,
                "attendance_percentage": round(100 * seconds / elapsed, 2) if virtual and elapsed else None,
                "qualified": uid in qualified if virtual else None,
            })
        return {
            "session_id": session.id, "course_id": session.course_id,
            "session_type": session.session_type, "status": session.status.value,
            "opened_at": session.opened_at, "started_at": start, "closed_at": end,
            "minimum_attendance_percent": session.minimum_attendance_percent,
            "total_duration_seconds": elapsed, "receiving_events": bool(events),
            "expected_count": session.expected_count,
            "present_count": counts[AttendanceRecordStatus.PRESENT],
            "late_count": counts[AttendanceRecordStatus.LATE],
            "absent_count": counts[AttendanceRecordStatus.ABSENT],
            "excused_count": counts[AttendanceRecordStatus.EXCUSED],
            "students": rows,
        }

    async def process_webhook(self, event):
        if event.eventType not in jitsi.EVENT_TYPES or event.data.get("isBreakout") is True:
            return {"status": "ignored"}
        # A single lock serializes provider retries, delayed events, QR and manual close.
        room = event.fqn.partition("/")[2]
        session = (await self.db.execute(
            select(AttendanceSession).where(AttendanceSession.jitsi_room_name == room).with_for_update()
        )).scalar_one_or_none()
        if (not session or not session.opened_at
                or session.status not in (AttendanceStatus.LIVE, AttendanceStatus.COMPLETED)
                or session.jaas_session_id not in (None, event.sessionId)):
            return {"status": "ignored"}
        row = jitsi.event_row(event, session.id)
        if not row:
            return {"status": "ignored"}
        if await self.db.get(JaaSEvent, (session.id, row.event_id)):
            return {"status": "duplicate"}
        session.jaas_session_id = event.sessionId
        self.db.add(row)
        await self.db.flush()
        if row.event_type == "ROOM_DESTROYED":
            end = max(session.opened_at, row.occurred_at)
            await self._finalize(session, min(session.closed_at or end, end))
        elif session.closed_at:
            # Rebuild from event time, even if the room end was delivered first.
            await self._finalize(session, session.closed_at)
        await self.db.commit()
        return {"status": "accepted"}

    async def _finalize(self, session, end):
        records = await self.db.execute(
            select(AttendanceRecord).where(AttendanceRecord.session_id == session.id).with_for_update()
        )
        existing = {r.student_id: r for r in records.scalars()}
        if not session.closed_at:
            enrolled = await self._get_enrolled_students(session.course_id)
            session.expected_count = len(enrolled)
            for student_id in enrolled - existing.keys():
                record = AttendanceRecord(
                    session_id=session.id, course_id=session.course_id, student_id=student_id,
                    status=AttendanceRecordStatus.ABSENT, recorded_by_id=session.lecturer_id,
                    source="Virtual session" if session.jitsi_room_name else "Auto-absent",
                    recorded_at=end,
                )
                existing[student_id] = record
                self.db.add(record)

        if session.jitsi_room_name:
            events = await jitsi.events_for(self.db, session)
            _, _, _, _, qualified = jitsi.summarize(session, events, end)
            for student_id, record in existing.items():
                if record.source == "Virtual session":
                    record.status = (AttendanceRecordStatus.PRESENT if student_id in qualified
                                     else AttendanceRecordStatus.ABSENT)
        session.status = AttendanceStatus.COMPLETED
        session.closed_at = end

    async def close_session(self, session_id: uuid.UUID, user: User) -> Dict:
        session = await self._owned_session(session_id, user)
        if session.status == AttendanceStatus.COMPLETED and session.jitsi_room_name:
            return await self._session_to_dict(session)
        if session.status != AttendanceStatus.LIVE:
            raise HTTPException(409, "Only live sessions can be closed")
        await self._finalize(session, datetime.now(timezone.utc))
        await self.db.commit()
        await self.db.refresh(session)
        return await self._session_to_dict(session)

    async def create_record(self, data: Dict, user: User) -> AttendanceRecord:
        """Manual attendance record"""
        if data.get("session_id"):
            session = await self._owned_session(data["session_id"], user)
        else:
            session = await self._ensure_session(data, user)
        record = await self._manual_record(session, data, user)
        await self.db.commit()
        await self.db.refresh(record)
        return record

    async def _manual_record(self, session, data, user, enrolled=None):
        if data.get("course_id") not in (None, session.course_id) or data.get("session_id") not in (None, session.id):
            raise HTTPException(422, "Attendance record does not match session")
        record = await self.repo.get_record(session.id, data["student_id"])
        if not record:
            if enrolled is None:
                enrolled = await self._get_enrolled_students(session.course_id)
            if data["student_id"] not in enrolled:
                raise HTTPException(422, "Student not enrolled in this course")
            record = AttendanceRecord(
                session_id=session.id, course_id=session.course_id, student_id=data["student_id"]
            )
            self.db.add(record)
        record.status = AttendanceRecordStatus(data["status"])
        record.source = "Manual entry"
        record.note = data.get("note")
        record.recorded_by_id = user.id
        record.recorded_at = datetime.now(timezone.utc)
        return record

    async def bulk_create_records(self, session_id: uuid.UUID, records: List[Dict], user: User) -> Dict:
        session = await self._owned_session(session_id, user)
        if len({r["student_id"] for r in records}) != len(records):
            raise HTTPException(422, "Duplicate student in attendance list")
        enrolled = await self._get_enrolled_students(session.course_id)
        for data in records:
            await self._manual_record(session, data, user, enrolled)
        await self.db.commit()
        return {"count": len(records)}

    async def list_records(
        self,
        course_id: Optional[uuid.UUID],
        student_id: Optional[uuid.UUID],
        from_date: Optional[Date],
        to_date: Optional[Date],
        user: User,
        skip: int = 0,
        limit: int = 25,
    ) -> tuple[list, int, Dict]:
        """List attendance records. Returns (items, total, stats)."""
        return await self.repo.list_records_filtered(
            course_id=course_id,
            student_id=student_id,
            from_date=from_date,
            to_date=to_date,
            user_role=user.role,
            user_id=user.id,
            user_department_id=user.department_id,
            skip=skip,
            limit=limit,
        )

    async def _session_to_dict(self, session: AttendanceSession) -> Dict:
        """Convert session to dict"""
        # Get counts
        records = await self.repo.get_records_by_session(session.id)
        present = sum(1 for r in records if r.status == "Present")
        late = sum(1 for r in records if r.status == "Late")
        absent = sum(1 for r in records if r.status == "Absent")
        excused = sum(1 for r in records if r.status == "Excused")

        return {
            "id": str(session.id),
            "course_id": str(session.course_id),
            "schedule_item_id": str(session.schedule_item_id) if session.schedule_item_id else None,
            "lecturer_id": str(session.lecturer_id),
            "date": session.date,
            "start_time": session.start_time,
            "end_time": session.end_time,
            "venue_code": session.venue_code,
            "proximity_radius_m": session.proximity_radius_m,
            "session_type": session.session_type,
            "minimum_attendance_percent": session.minimum_attendance_percent,
            "status": session.status.value,
            "opened_at": session.opened_at.isoformat() if session.opened_at else None,
            "closed_at": session.closed_at.isoformat() if session.closed_at else None,
            "expected_count": session.expected_count,
            "present_count": present,
            "late_count": late,
            "absent_count": absent,
            "excused_count": excused,
            "rate": (present + late) / session.expected_count if session.expected_count > 0 else 0.0
        }

    async def _get_course(self, course_id: uuid.UUID) -> Optional[Course]:
        result = await self.db.execute(
            select(Course).where(Course.id == course_id)
        )
        return result.scalar_one_or_none()

    async def _get_enrolled_students(self, course_id: uuid.UUID) -> set[uuid.UUID]:
        query = active_registrations().with_only_columns(CourseRegistration.student_id).where(
            CourseRegistration.course_id == course_id
        )
        return set((await self.db.execute(query)).scalars())

    async def _ensure_session(self, data: Dict, user: User) -> AttendanceSession:
        """Ensure session exists for manual record"""
        if not data.get("course_id") or not data.get("session_date"):
            raise HTTPException(422, "Provide a session ID or both course ID and session date")
        self._authorize_course(await self._get_course(data["course_id"]), user)
        session = AttendanceSession(
            course_id=data["course_id"],
            lecturer_id=user.id,
            date=session_datetime(data["session_date"]),
            start_time="00:00",
            end_time="23:59",
            status=AttendanceStatus.COMPLETED,
            expected_count=1
        )
        self.db.add(session)
        await self.db.flush()
        return session
