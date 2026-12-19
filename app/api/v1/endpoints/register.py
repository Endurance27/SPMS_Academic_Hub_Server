"""Semester register and voluntary, ephemeral classroom presence."""
from collections import Counter
from datetime import date, timedelta
from typing import Literal
from uuid import UUID

from fastapi import APIRouter, Depends, HTTPException, Query, Response
from pydantic import BaseModel, Field
from sqlalchemy import func, or_, select

from app.core.cache import get_redis
from app.core.deps import get_current_user, get_db
from app.models.attendance import (
    AttendanceRecord as R,
)
from app.models.attendance import (
    AttendanceRecordStatus,
    AttendanceStatus,
)
from app.models.attendance import (
    AttendanceSession as S,
)
from app.models.course import Course
from app.models.registration import CourseRegistration, RegistrationStatus
from app.models.semester import Semester
from app.models.user import User, UserRole
from app.schemas.pagination import PaginationMeta
from app.services.attendance_service import AttendanceService, session_datetime

router = APIRouter(prefix="/attendance", tags=["Attendance"])
TTL = 120


@router.get("/register")
async def register(
    semester_id: UUID,
    course_title: str | None = Query(None, min_length=1, max_length=255),
    course_id: UUID | None = None,
    student_id: UUID | None = None,
    student_search: str | None = Query(None, min_length=1, max_length=100),
    status: AttendanceRecordStatus | None = None,
    session_type: Literal["virtual", "hybrid", "in-person"] | None = None,
    from_date: date | None = None,
    to_date: date | None = None,
    page: int = Query(1, ge=1),
    page_size: int = Query(20, ge=1, le=50),
    user=Depends(get_current_user),
    db=Depends(get_db),
):
    """Page by completed session. Statistics cover all matching student marks."""
    term = await db.get(Semester, semester_id)
    if not term:
        raise HTTPException(404, "Semester not found")
    if from_date and to_date and from_date > to_date:
        raise HTTPException(422, "Invalid date range")
    sessions = (
        select(
            S.id.label("session_id"),
            S.date,
            S.start_time,
            S.end_time,
            S.session_type,
            Course.id.label("course_id"),
            Course.code,
            Course.title,
        )
        .join(Course, S.course_id == Course.id)
        .where(
            S.status == AttendanceStatus.COMPLETED,
            S.date >= session_datetime(term.start_date.date()),
            S.date < session_datetime(term.end_date.date() + timedelta(days=1)),
        )
    )
    if user.role == UserRole.STUDENT:
        if student_search or student_id not in (None, user.id):
            raise HTTPException(403, "Only your own attendance is available")
        student_id = user.id
    elif user.role == UserRole.LECTURER:
        sessions = sessions.where(S.lecturer_id == user.id)
    elif user.role == UserRole.DEPARTMENT and user.department_id:
        sessions = sessions.where(Course.department_id == user.department_id)
    elif user.role != UserRole.SUPER:
        raise HTTPException(403, "No register access")
    if course_title:
        sessions = sessions.where(Course.title.icontains(course_title.strip(), autoescape=True))
    if course_id:
        sessions = sessions.where(Course.id == course_id)
    if from_date:
        sessions = sessions.where(S.date >= session_datetime(from_date))
    if to_date:
        sessions = sessions.where(S.date < session_datetime(to_date + timedelta(days=1)))
    if session_type:
        sessions = sessions.where(S.session_type == session_type)
    marks = select(
        R.session_id,
        R.id.label("record_id"),
        R.student_id,
        User.name,
        User.student_number,
        R.status,
        R.source,
        R.recorded_at,
    ).join(User, R.student_id == User.id)
    if student_id:
        marks = marks.where(R.student_id == student_id)
    if student_search:
        marks = marks.where(
            or_(
                User.name.icontains(student_search, autoescape=True),
                User.student_number.icontains(student_search, autoescape=True),
            )
        )
    if status:
        marks = marks.where(R.status == status)
    if student_id or student_search or status:
        matching = S.id.in_(marks.with_only_columns(R.session_id))
        # Show gaps in a registered student's history without inventing absences.
        if student_id and not status and not student_search:
            courses = select(CourseRegistration.course_id).where(
                CourseRegistration.student_id == student_id,
                CourseRegistration.semester_id == semester_id,
                CourseRegistration.status == RegistrationStatus.REGISTERED,
            )
            matching = or_(matching, S.course_id.in_(courses))
        sessions = sessions.where(matching)
    selected = sessions.subquery()
    total = await db.scalar(select(func.count()).select_from(selected))
    grouped = (
        marks.where(R.session_id.in_(select(selected.c.session_id)))
        .with_only_columns(R.status, func.count())
        .group_by(R.status)
    )
    counts = Counter({k.value.lower(): v for k, v in await db.execute(grouped)})
    denominator = sum(counts.values()) - counts["excused"]
    stats = {s.value.lower(): counts[s.value.lower()] for s in AttendanceRecordStatus}
    stats["rate"] = (counts["present"] + counts["late"]) / denominator if denominator else None
    rows = await db.execute(
        sessions.order_by(S.date.desc(), S.start_time, S.id)
        .offset((page - 1) * page_size)
        .limit(page_size)
    )
    data = {row.session_id: dict(row._mapping, records=[]) for row in rows}
    if data:
        for mark in await db.execute(
            marks.where(R.session_id.in_(list(data))).order_by(User.name, User.id)
        ):
            data[mark.session_id]["records"].append(dict(mark._mapping))
    return {
        "data": list(data.values()),
        "meta": PaginationMeta.build(page, page_size, total, stats=stats),
    }


class Location(BaseModel, extra="forbid"):
    latitude: float = Field(ge=-90, le=90, allow_inf_nan=False)
    longitude: float = Field(ge=-180, le=180, allow_inf_nan=False)
    accuracy_m: float = Field(gt=0, allow_inf_nan=False)


async def live_session(service, session_id):
    session = await service.repo.get_session_by_id(session_id)
    if (
        not session
        or session.status != AttendanceStatus.LIVE
        or not session.proximity_radius_m
        or session.session_type == "virtual"
    ):
        raise HTTPException(409, "A live classroom session with proximity enabled is required")
    return session


def key(session_id, student_id):
    return f"attendance:nearby:{session_id}:{student_id}"


@router.put("/sessions/{session_id}/nearby")
async def share(
    session_id: UUID,
    location: Location,
    user=Depends(get_current_user),
    db=Depends(get_db),
    redis=Depends(get_redis),
):
    """Opt in for two minutes. This does not record attendance."""
    service = AttendanceService(db)
    session = await live_session(service, session_id)
    if user.role != UserRole.STUDENT or user.id not in await service._get_enrolled_students(
        session.course_id
    ):
        raise HTTPException(403, "Enrollment required")
    marker = key(session_id, user.id)
    await redis.delete(marker)
    if location.accuracy_m > session.proximity_radius_m:
        raise HTTPException(422, "Location too imprecise. Retry or ask for manual attendance.")
    service._check_proximity(session, location.latitude, location.longitude)
    await redis.setex(marker, TTL, "1")
    return {"expires_in": TTL}


@router.delete("/sessions/{session_id}/nearby", status_code=204)
async def withdraw(session_id: UUID, user=Depends(get_current_user), redis=Depends(get_redis)):
    await redis.delete(key(session_id, user.id))


@router.get("/sessions/{session_id}/nearby")
async def nearby(
    session_id: UUID,
    response: Response,
    user=Depends(get_current_user),
    db=Depends(get_db),
    redis=Depends(get_redis),
):
    response.headers["Cache-Control"] = "no-store"
    service = AttendanceService(db)
    session = await live_session(service, session_id)
    if user.id != session.lecturer_id:
        raise HTTPException(403, "Session lecturer only")
    enrolled = list(await service._get_enrolled_students(session.course_id))
    flags = await redis.mget([key(session_id, i) for i in enrolled]) if enrolled else []
    ids = [i for i, flag in zip(enrolled, flags) if flag]
    rows = await db.execute(
        select(User.id, User.name, User.student_number)
        .where(User.id.in_(ids))
        .order_by(User.name, User.id)
    )
    return {
        "enrolled": len(enrolled),
        "shared_within_seconds": TTL,
        "students": [dict(r._mapping) for r in rows],
    }
