"""Private missing-grade reports. The course's current lecturer owns the teaching queue."""
from datetime import UTC, datetime
from typing import Literal
from uuid import UUID

from fastapi import APIRouter, Depends, HTTPException, Query
from pydantic import BaseModel, Field
from sqlalchemy import func, select
from sqlalchemy.dialects.postgresql import insert

from app.core.deps import get_current_user, get_db
from app.models.academic import GradeCase, GradeEvent
from app.models.course import Course
from app.models.notification import Notification, NotificationCategory
from app.models.registration import CourseRegistration, RegistrationStatus
from app.models.user import User, UserRole, UserStatus
from app.schemas.pagination import PaginationMeta

router = APIRouter(prefix="/grade-cases", tags=["Missing grades"])
Status = Literal[
    "submitted", "reviewing", "needs_info", "escalated", "resolved", "closed", "withdrawn"
]


class Message(BaseModel, extra="forbid", str_strip_whitespace=True):
    message: str = Field(min_length=1, max_length=4000)


class Report(Message):
    semester_id: UUID
    course_id: UUID
    component: str = Field(default="final grade", min_length=1, max_length=120)


class Update(Message):
    version: int = Field(ge=1)
    action: Literal[
        "comment",
        "review",
        "request_info",
        "reply",
        "escalate",
        "resolve",
        "confirm",
        "reopen",
        "withdraw",
    ]


def visible(user):
    query = (
        select(GradeCase, Course, User)
        .join(Course, GradeCase.course_id == Course.id)
        .join(User, GradeCase.student_id == User.id)
    )
    if user.role == UserRole.STUDENT:
        return query.where(GradeCase.student_id == user.id)
    if user.role == UserRole.LECTURER:
        return query.where(Course.lecturer_id == user.id)
    if user.role == UserRole.DEPARTMENT and user.department_id:
        return query.where(Course.department_id == user.department_id)
    if user.role == UserRole.SUPER:
        return query
    raise HTTPException(403, "No case access")


def summary(case, course, student):
    return {
        "id": case.id,
        "student_id": student.id,
        "student_name": student.name,
        "student_number": student.student_number,
        "course_id": course.id,
        "code": course.code,
        "title": course.title,
        "semester_id": case.semester_id,
        "lecturer_id": course.lecturer_id,
        "department_id": course.department_id,
        "component": case.component,
        "escalated_at": case.escalated_at,
        "status": case.status,
        "version": case.version,
        "created_at": case.created_at,
        "updated_at": case.updated_at,
    }


async def lookup(db, user, case_id, lock=False):
    query = visible(user).where(GradeCase.id == case_id)
    if lock:
        query = query.with_for_update(of=GradeCase)
    row = (await db.execute(query)).first()
    if not row:
        raise HTTPException(404, "Case not found")
    return row


async def log_event(db, case, course, user, action, message):
    db.add(
        GradeEvent(
            case_id=case.id,
            version=case.version,
            actor_id=user.id,
            action=action,
            status=case.status,
            message=message,
        )
    )
    recipients = {case.student_id}
    if course.lecturer_id and await db.scalar(
        select(User.id).where(
            User.id == course.lecturer_id,
            User.status == UserStatus.ACTIVE,
            User.role == UserRole.LECTURER,
        )
    ):
        recipients.add(course.lecturer_id)
    if len(recipients) == 1 or case.escalated_at is not None:
        department = set(
            await db.scalars(
                select(User.id).where(
                    User.role == UserRole.DEPARTMENT,
                    User.department_id == course.department_id,
                    User.status == UserStatus.ACTIVE,
                )
            )
        )
        recipients.update(
            department
            or await db.scalars(
                select(User.id).where(User.role == UserRole.SUPER, User.status == UserStatus.ACTIVE)
            )
        )
    for uid in recipients - {user.id}:
        db.add(
            Notification(
                recipient_id=uid,
                title="Missing grade update",
                detail=f"{course.code} • {case.status.replace('_',' ')}",
                category=NotificationCategory.ASSESSMENT,
                entity_type="grade_case",
                entity_id=case.id,
                page="Missing grades",
            )
        )
    await db.flush()
    await db.refresh(case)


@router.post("", status_code=201)
async def report(data: Report, user=Depends(get_current_user), db=Depends(get_db)):
    if user.role != UserRole.STUDENT:
        raise HTTPException(403, "Students only")
    course = await db.scalar(
        select(Course)
        .join(CourseRegistration)
        .where(
            Course.id == data.course_id,
            CourseRegistration.student_id == user.id,
            CourseRegistration.semester_id == data.semester_id,
            CourseRegistration.status == RegistrationStatus.REGISTERED,
        )
    )
    if not course:
        raise HTTPException(403, "Registration required for the selected semester")
    component = " ".join(data.component.lower().split())
    if len(component) > 120:
        raise HTTPException(422, "Component name too long")
    fields = {
        "student_id": user.id,
        "course_id": course.id,
        "semester_id": data.semester_id,
        "component": component,
    }
    case = await db.scalar(
        insert(GradeCase)
        .values(**fields, status="submitted", version=1)
        .on_conflict_do_nothing(constraint="uq_grade_component")
        .returning(GradeCase)
    )
    if not case:
        existing = await db.scalar(select(GradeCase.id).filter_by(**fields))
        raise HTTPException(409, {"message": "Use the existing report", "case_id": str(existing)})
    await log_event(db, case, course, user, "submit", data.message)
    return summary(case, course, user)


@router.get("")
async def cases(
    status: Status | None = None,
    course_id: UUID | None = None,
    semester_id: UUID | None = None,
    student_id: UUID | None = None,
    page: int = Query(1, ge=1),
    page_size: int = Query(25, ge=1, le=100),
    user=Depends(get_current_user),
    db=Depends(get_db),
):
    query = visible(user)
    for column, value in [
        (GradeCase.status, status),
        (GradeCase.course_id, course_id),
        (GradeCase.semester_id, semester_id),
        (GradeCase.student_id, student_id),
    ]:
        if value is not None:
            query = query.where(column == value)
    total = await db.scalar(select(func.count()).select_from(query.subquery()))
    rows = await db.execute(
        query.order_by(GradeCase.updated_at.desc(), GradeCase.id)
        .offset((page - 1) * page_size)
        .limit(page_size)
    )
    return {
        "data": [summary(*row) for row in rows],
        "meta": PaginationMeta.build(page, page_size, total),
    }


@router.get("/{case_id}")
async def detail(case_id: UUID, user=Depends(get_current_user), db=Depends(get_db)):
    row = await lookup(db, user, case_id)
    events = await db.scalars(
        select(GradeEvent).where(GradeEvent.case_id == case_id).order_by(GradeEvent.version)
    )
    return {**summary(*row), "history": list(events)}


def transition(status, action, student):
    active = status in ("submitted", "reviewing", "needs_info", "escalated")
    if active and action == "comment":
        return status
    if student:
        if active and action == "withdraw":
            return "withdrawn"
        if action == "reply" and status == "needs_info":
            return "reviewing"
        if action == "confirm" and status == "resolved":
            return "closed"
        if action == "reopen" and status in ("resolved", "closed", "withdrawn"):
            return "escalated"
    elif active:
        if action == "review" and status == "submitted":
            return "reviewing"
        if action == "request_info" and status != "needs_info":
            return "needs_info"
        if action == "resolve":
            return "resolved"
    if active and action == "escalate" and status != "escalated":
        return "escalated"
    raise HTTPException(409, "Action unavailable for this role or case status")


@router.post("/{case_id}/events")
async def update(case_id: UUID, data: Update, user=Depends(get_current_user), db=Depends(get_db)):
    case, course, student = await lookup(db, user, case_id, lock=True)
    if case.version != data.version:
        raise HTTPException(409, "Case changed. Refresh before replying.")
    case.status = transition(case.status, data.action, user.role == UserRole.STUDENT)
    if data.action in ("reopen", "escalate"):
        case.escalated_at = datetime.now(UTC)
    elif data.action == "reply" and case.escalated_at:
        case.status = "escalated"
    case.version += 1
    await log_event(db, case, course, user, data.action, data.message)
    return summary(case, course, student)
