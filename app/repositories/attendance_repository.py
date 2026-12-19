import uuid
from datetime import date as Date, datetime, timedelta, timezone
from typing import Optional, List

from sqlalchemy import select, and_, func
from sqlalchemy.ext.asyncio import AsyncSession

from app.models.attendance import AttendanceSession, AttendanceRecord, AttendanceStatus
from app.models.user import UserRole
from app.models.course import Course
from app.models.registration import CourseRegistration, RegistrationStatus
from app.models.semester import Semester
from app.repositories.base import BaseRepository


def active_registrations():
    return select(CourseRegistration).join(Semester).where(
        Semester.is_active.is_(True), CourseRegistration.status == RegistrationStatus.REGISTERED
    )


class AttendanceRepository(BaseRepository[AttendanceSession]):
    def __init__(self, db: AsyncSession):
        super().__init__(AttendanceSession, db)

    async def list_sessions_filtered(
        self,
        status: Optional[str],
        course_id: Optional[uuid.UUID],
        department_id: Optional[uuid.UUID],
        date: Optional[Date],
        user_role: UserRole,
        user_department_id: Optional[uuid.UUID],
        user_id: uuid.UUID,
        skip: int = 0,
        limit: int = 25,
    ) -> tuple[List[AttendanceSession], int]:
        query = select(AttendanceSession)

        if status:
            try:
                status_enum = AttendanceStatus(status)
                query = query.where(AttendanceSession.status == status_enum)
            except ValueError:
                pass

        if course_id:
            query = query.where(AttendanceSession.course_id == course_id)

        if date:
            start = datetime.combine(date, datetime.min.time(), tzinfo=timezone.utc)
            query = query.where(AttendanceSession.date >= start, AttendanceSession.date < start + timedelta(days=1))

        if user_role == UserRole.LECTURER:
            query = query.where(AttendanceSession.lecturer_id == user_id)
        elif user_role == UserRole.STUDENT:
            courses = active_registrations().with_only_columns(CourseRegistration.course_id).where(
                CourseRegistration.student_id == user_id
            )
            query = query.where(AttendanceSession.course_id.in_(courses))
        if user_role == UserRole.DEPARTMENT:
            query = query.where(AttendanceSession.course.has(Course.department_id == user_department_id))
        if department_id:
            query = query.where(AttendanceSession.course.has(Course.department_id == department_id))

        count_result = await self.db.execute(
            select(func.count()).select_from(query.subquery())
        )
        total = count_result.scalar() or 0

        query = query.order_by(
            AttendanceSession.date.desc(), AttendanceSession.start_time
        ).offset(skip).limit(limit)

        result = await self.db.execute(query)
        return list(result.scalars().all()), total

    async def get_session_by_id(self, session_id: uuid.UUID, *, lock=False) -> Optional[AttendanceSession]:
        query = select(AttendanceSession).where(AttendanceSession.id == session_id)
        if lock:
            query = query.with_for_update().execution_options(populate_existing=True)
        result = await self.db.execute(query)
        return result.scalar_one_or_none()

    async def get_live_sessions_for_student(self, student_id: uuid.UUID) -> List[AttendanceSession]:

        # Get student's courses
        courses_result = await self.db.execute(
            active_registrations().with_only_columns(CourseRegistration.course_id).where(
                CourseRegistration.student_id == student_id
            )
        )
        course_ids = [r[0] for r in courses_result.all()]

        if not course_ids:
            return []

        result = await self.db.execute(
            select(AttendanceSession).where(
                and_(
                    AttendanceSession.course_id.in_(course_ids),
                    AttendanceSession.status == AttendanceStatus.LIVE
                )
            )
        )
        return list(result.scalars().all())

    async def get_record(self, session_id: uuid.UUID, student_id: uuid.UUID) -> Optional[AttendanceRecord]:
        result = await self.db.execute(
            select(AttendanceRecord).where(
                and_(
                    AttendanceRecord.session_id == session_id,
                    AttendanceRecord.student_id == student_id
                )
            )
        )
        return result.scalar_one_or_none()

    async def get_records_by_session(self, session_id: uuid.UUID) -> List[AttendanceRecord]:
        result = await self.db.execute(
            select(AttendanceRecord).where(AttendanceRecord.session_id == session_id)
        )
        return list(result.scalars().all())

    async def list_records_filtered(
        self,
        course_id: Optional[uuid.UUID],
        student_id: Optional[uuid.UUID],
        from_date: Optional[Date],
        to_date: Optional[Date],
        user_role: UserRole,
        user_id: uuid.UUID,
        user_department_id: Optional[uuid.UUID],
        skip: int = 0,
        limit: int = 25,
    ) -> tuple[List[AttendanceRecord], int, dict]:
        query = select(AttendanceRecord).join(AttendanceSession)

        if course_id:
            query = query.where(AttendanceRecord.course_id == course_id)

        if student_id:
            query = query.where(AttendanceRecord.student_id == student_id)

        if from_date:
            start = datetime.combine(from_date, datetime.min.time(), tzinfo=timezone.utc)
            query = query.where(AttendanceSession.date >= start)

        if to_date:
            end = datetime.combine(to_date, datetime.min.time(), tzinfo=timezone.utc) + timedelta(days=1)
            query = query.where(AttendanceSession.date < end)

        if user_role == UserRole.LECTURER:
            query = query.where(AttendanceSession.lecturer_id == user_id)
        elif user_role == UserRole.DEPARTMENT:
            query = query.where(AttendanceSession.course.has(Course.department_id == user_department_id))
        elif user_role == UserRole.STUDENT:
            query = query.where(AttendanceRecord.student_id == user_id)

        rows = query.subquery()
        counts = await self.db.execute(
            select(rows.c.status, func.count()).group_by(rows.c.status)
        )
        stats = dict.fromkeys(("present", "late", "absent", "excused"), 0)
        stats.update({status.value.lower(): n for status, n in counts})
        total = sum(stats.values())
        stats["sessions"] = await self.db.scalar(select(func.count(func.distinct(rows.c.session_id))))
        eligible = total - stats["excused"]
        stats["rate"] = (stats["present"] + stats["late"]) / eligible if eligible else 0.0
        query = query.order_by(AttendanceSession.date.desc(), AttendanceRecord.id).offset(skip).limit(limit)
        result = await self.db.execute(query)
        return list(result.scalars().all()), total, stats
