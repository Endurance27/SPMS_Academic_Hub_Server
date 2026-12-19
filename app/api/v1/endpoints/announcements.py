"""Publish to a fixed set of active accounts using direct inbox notifications."""
from datetime import UTC, datetime
from typing import Literal
from uuid import UUID, uuid4

from fastapi import APIRouter, Depends, HTTPException, Query
from pydantic import BaseModel, Field
from sqlalchemy import delete, func, insert, literal, select

from app.core.deps import get_current_user, get_db
from app.models.academic import Announcement
from app.models.course import Course
from app.models.notification import (
    Notification,
    NotificationCategory,
    NotificationPriority,
)
from app.models.programme import programme_departments
from app.models.registration import CourseRegistration
from app.models.user import User, UserRole, UserStatus
from app.repositories.attendance_repository import active_registrations
from app.schemas.pagination import PaginationMeta

router = APIRouter(prefix="/announcements", tags=["Announcements"])


class Audience(BaseModel, extra="forbid"):
    group: Literal["all", "departments", "staff", "lecturers", "students"]
    department_id: UUID | None = None
    programme_id: UUID | None = None
    level: int | None = Field(None, gt=0)
    course_id: UUID | None = None


class Publish(BaseModel, extra="forbid", str_strip_whitespace=True):
    title: str = Field(min_length=1, max_length=180)
    body: str = Field(min_length=1, max_length=10000)
    audience: Audience
    priority: NotificationPriority = NotificationPriority.MEDIUM
    expected_count: int | None = Field(None, ge=1)


async def recipients(audience, user, db):
    query = select(User.id).where(User.status == UserStatus.ACTIVE)
    group = audience.group
    department_id = audience.department_id
    if user.role == UserRole.DEPARTMENT:
        if (
            not user.department_id
            or audience.department_id not in (None, user.department_id)
            or group == "departments"
        ):
            raise HTTPException(403, "Audience outside your department")
        department_id = user.department_id
        query = query.where(User.role != UserRole.SUPER)
    elif user.role == UserRole.LECTURER:
        if group != "students":
            raise HTTPException(403, "Lecturers may only address their enrolled students")
    elif user.role != UserRole.SUPER:
        raise HTTPException(403, "Publishing is restricted to staff")
    if group != "students" and (audience.course_id or audience.level or audience.programme_id):
        raise HTTPException(422, "Course, programme and level filters require the students group")
    roles = {
        "departments": [UserRole.DEPARTMENT],
        "staff": [UserRole.DEPARTMENT, UserRole.LECTURER],
        "lecturers": [UserRole.LECTURER],
        "students": [UserRole.STUDENT],
    }
    if group in roles:
        query = query.where(User.role.in_(roles[group]))
    if department_id:
        programmes = select(programme_departments.c.programme_id).where(
            programme_departments.c.department_id == department_id
        )
        query = query.where(
            (User.department_id == department_id)
            | ((User.role == UserRole.STUDENT) & User.programme_id.in_(programmes))
        )
    for column, value in [
        (User.programme_id, audience.programme_id),
        (User.level, audience.level),
    ]:
        if value is not None:
            query = query.where(column == value)
    if audience.course_id or user.role == UserRole.LECTURER:
        courses = select(Course.id)
        if user.role == UserRole.LECTURER:
            courses = courses.where(Course.lecturer_id == user.id)
        elif user.role == UserRole.DEPARTMENT:
            courses = courses.where(Course.department_id == user.department_id)
        if audience.course_id:
            courses = courses.where(Course.id == audience.course_id)
            if not await db.scalar(courses):
                raise HTTPException(403, "Course unavailable")
        enrollment = (
            active_registrations()
            .with_only_columns(CourseRegistration.student_id)
            .where(CourseRegistration.course_id.in_(courses))
        )
        query = query.where(User.id.in_(enrollment))
    return query


@router.post("/preview")
async def preview(audience: Audience, user=Depends(get_current_user), db=Depends(get_db)):
    query = await recipients(audience, user, db)
    return {"recipient_count": await db.scalar(select(func.count()).select_from(query.subquery()))}


@router.post("", status_code=201)
async def publish(data: Publish, user=Depends(get_current_user), db=Depends(get_db)):
    targets = (await recipients(data.audience, user, db)).subquery()
    uid = uuid4()
    columns = [
        "id",
        "recipient_id",
        "entity_id",
        "entity_type",
        "category",
        "priority",
        "page",
        "title",
        "detail",
    ]
    values = [
        uid,
        "announcement",
        NotificationCategory.GENERAL,
        data.priority,
        "Announcements",
        data.title,
        "Open the announcement to read the full message.",
    ]
    delivery = select(
        func.gen_random_uuid(),
        targets.c.id,
        *[
            literal(value, type_=getattr(Notification, key).type)
            for key, value in zip(columns[2:], values)
        ],
    )
    sent = insert(Notification).from_select(columns, delivery).returning(Notification.id).cte()
    count = await db.scalar(select(func.count()).select_from(sent))
    if not count or data.expected_count not in (None, count):
        raise HTTPException(409, "Audience empty or changed. Preview again.")
    audience = data.audience.model_dump(mode="json", exclude_none=True)
    if user.role == UserRole.DEPARTMENT:
        audience["department_id"] = str(user.department_id)
    item = Announcement(
        id=uid,
        author_id=user.id,
        title=data.title,
        priority=data.priority.value,
        body=data.body,
        audience=audience,
        recipient_count=count,
    )
    db.add(item)
    await db.flush()
    return item


def inbox(user):
    return select(Announcement).where(
        Announcement.withdrawn_at.is_(None),
        Announcement.id.in_(
            select(Notification.entity_id).where(
                Notification.entity_type == "announcement", Notification.recipient_id == user.id
            )
        ),
    )


def public_item(item, name):
    return {
        "id": item.id,
        "author": name,
        "title": item.title,
        "body": item.body,
        "priority": item.priority,
        "created_at": item.created_at,
    }


@router.get("")
async def feed(
    sent: bool = False,
    page: int = Query(1, ge=1),
    page_size: int = Query(25, ge=1, le=100),
    user=Depends(get_current_user),
    db=Depends(get_db),
):
    query = select(Announcement).where(Announcement.author_id == user.id) if sent else inbox(user)
    total = await db.scalar(select(func.count()).select_from(query.subquery()))
    rows = await db.execute(
        query.add_columns(User.name)
        .join(User, Announcement.author_id == User.id)
        .order_by(Announcement.created_at.desc(), Announcement.id)
        .offset((page - 1) * page_size)
        .limit(page_size)
    )
    return {
        "data": [item if sent else public_item(item, name) for item, name in rows],
        "meta": PaginationMeta.build(page, page_size, total),
    }


@router.get("/{announcement_id}")
async def read(announcement_id: UUID, user=Depends(get_current_user), db=Depends(get_db)):
    row = (
        await db.execute(
            inbox(user)
            .add_columns(User.name)
            .join(User, Announcement.author_id == User.id)
            .where(Announcement.id == announcement_id)
        )
    ).first()
    if not row:
        raise HTTPException(404, "Announcement not found")
    return public_item(*row)


@router.delete("/{announcement_id}", status_code=204)
async def withdraw(announcement_id: UUID, user=Depends(get_current_user), db=Depends(get_db)):
    query = select(Announcement).where(Announcement.id == announcement_id)
    if user.role != UserRole.SUPER:
        query = query.where(Announcement.author_id == user.id)
    item = await db.scalar(query.with_for_update())
    if not item:
        raise HTTPException(404, "Announcement not found")
    if not item.withdrawn_at:
        item.withdrawn_at = datetime.now(UTC)
        await db.execute(
            delete(Notification).where(
                Notification.entity_type == "announcement", Notification.entity_id == item.id
            )
        )
