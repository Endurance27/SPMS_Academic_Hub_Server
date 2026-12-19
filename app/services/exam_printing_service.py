from datetime import UTC, datetime, time
from uuid import uuid4

from fastapi import HTTPException
from sqlalchemy import and_, case, func, select
from sqlalchemy.exc import IntegrityError
from sqlalchemy.ext.asyncio import AsyncSession

from app.models.audit import AuditCategory, AuditLog
from app.models.department import Department
from app.models.exam_printing import PrintingRequest as Booking
from app.models.exam_printing import PrintingSlot as Slot
from app.models.notification import Notification, NotificationCategory
from app.models.user import User, UserRole, UserStatus
from app.schemas.pagination import PaginationMeta

HELD = ("pending", "approved")


def date_range(query, first, last):
    if first and last and first > last:
        raise HTTPException(422, "Invalid date range")
    if first:
        query = query.where(Slot.starts_at >= datetime.combine(first, time.min, UTC))
    if last:
        query = query.where(Slot.starts_at <= datetime.combine(last, time.max, UTC))
    return query


class PrintingService:
    def __init__(self, db: AsyncSession, user: User):
        self.db = db
        self.user = user
        self.admin = user.role == UserRole.SUPER
        if not self.admin and not (user.role == UserRole.DEPARTMENT and user.department_id):
            raise HTTPException(403, "Printing is restricted to administrators and departments")

    def audit(self, entity, action):
        booking = isinstance(entity, Booking)
        self.db.add(
            AuditLog(
                user_id=self.user.id,
                actor_name=self.user.name,
                actor_role=self.user.role.value,
                action=f"printing.{action}",
                category=AuditCategory.APPROVALS if booking else AuditCategory.SCHEDULING,
                entity_type="printing_request" if booking else "printing_slot",
                entity_id=entity.id,
                department_id=entity.department_id if booking else None,
                summary=f"Exam printing {'request' if booking else 'slot'} {action}",
            )
        )

    async def notify(self, booking, slot):
        # The notification only identifies the appointment. Reasons stay in the private request.
        recipients = select(User.id).where(
            User.status == UserStatus.ACTIVE, User.id != self.user.id
        )
        if self.admin:
            recipients = recipients.where(
                User.role == UserRole.DEPARTMENT, User.department_id == booking.department_id
            )
        else:
            recipients = recipients.where(User.role == UserRole.SUPER)
        for uid in await self.db.scalars(recipients):
            self.db.add(
                Notification(
                    recipient_id=uid,
                    category=NotificationCategory.SCHEDULE,
                    title=f"Exam printing request {booking.status}",
                    detail=f"{slot.starts_at.astimezone(UTC):%d %b %Y, %H:%M} UTC. Open the request for details.",
                    page="Exam printing",
                    entity_type="printing_request",
                    entity_id=booking.id,
                )
            )

    async def publish(self, data):
        if not self.admin:
            raise HTTPException(403, "Administrator required")
        windows = sorted(w.bounds() for w in data.slots)
        if windows[0][0] <= datetime.now(UTC):
            raise HTTPException(
                422,
                f"Slot start {windows[0][0]:%Y-%m-%d %I:%M %p} in Accra (UTC) must be in the future. "
                "Use 16:30 or 4:30 PM for an afternoon start.",
            )
        slots = [
            Slot(id=uuid4(), starts_at=start, ends_at=end, created_by_id=self.user.id)
            for start, end in windows
        ]
        try:
            async with self.db.begin_nested():
                # Stable ordering also prevents competing batches taking locks in opposite order.
                for slot in slots:
                    self.db.add(slot)
                    await self.db.flush()
                    self.audit(slot, "published")
        except IntegrityError as exc:
            if getattr(exc.orig, "sqlstate", None) == "23P01":
                raise HTTPException(
                    409, "An existing slot overlaps this batch. No slots published."
                ) from exc
            raise
        return [
            {"id": s.id, "starts_at": s.starts_at, "ends_at": s.ends_at, "status": "available"}
            for s in slots
        ]

    async def page(self, query, page, page_size):
        total = await self.db.scalar(
            select(func.count()).select_from(query.order_by(None).subquery())
        )
        rows = await self.db.execute(query.offset((page - 1) * page_size).limit(page_size))
        return {"data": rows.mappings().all(), "meta": PaginationMeta.build(page, page_size, total)}

    async def calendar(self, first, last, status, page, page_size):
        state = case(
            (Slot.cancelled_at.is_not(None), "cancelled"),
            (Slot.starts_at <= datetime.now(UTC), "started"),
            else_=func.coalesce(Booking.status, "available"),
        )
        query = select(Slot.id, Slot.starts_at, Slot.ends_at, state.label("status")).outerjoin(
            Booking, and_(Booking.slot_id == Slot.id, Booking.status.in_(HELD))
        )
        if not self.admin:
            if status and status != "available":
                raise HTTPException(403, "Departments can only browse available slots")
            status = "available"
        if status:
            query = query.where(state == status)
        return await self.page(
            date_range(query, first, last).order_by(Slot.starts_at, Slot.id), page, page_size
        )

    def requests(self, status=None, department_id=None):
        state = case(
            (and_(Booking.status == "pending", Slot.starts_at <= datetime.now(UTC)), "expired"),
            else_=Booking.status,
        )
        query = (
            select(
                *[c for c in Booking.__table__.columns if c.name != "status"],
                state.label("status"),
                Slot.starts_at,
                Slot.ends_at,
                Department.name.label("department_name"),
            )
            .select_from(Booking)
            .join(Slot, Slot.id == Booking.slot_id)
            .join(Department, Department.id == Booking.department_id)
        )
        if not self.admin:
            if department_id and department_id != self.user.department_id:
                raise HTTPException(403, "Outside your department")
            department_id = self.user.department_id
        if department_id:
            query = query.where(Booking.department_id == department_id)
        if status:
            query = query.where(state == status)
        return query

    async def history(self, first, last, status, department_id, slot_id, page, page_size):
        query = date_range(self.requests(status, department_id), first, last)
        if slot_id:
            query = query.where(Booking.slot_id == slot_id)
        order = Slot.starts_at.asc() if status == "pending" else Booking.requested_at.desc()
        return await self.page(query.order_by(order, Booking.id), page, page_size)

    async def detail(self, request_id):
        result = await self.db.execute(self.requests().where(Booking.id == request_id))
        row = result.mappings().first()
        if not row:
            raise HTTPException(404, "Printing request not found")
        return row

    async def lock_slot(self, slot_id):
        # All booking mutations lock the slot first, then re-read its current hold.
        slot = await self.db.scalar(
            select(Slot)
            .where(Slot.id == slot_id)
            .with_for_update()
            .execution_options(populate_existing=True)
        )
        if not slot:
            raise HTTPException(404, "Printing slot not found")
        if slot.cancelled_at or slot.starts_at <= datetime.now(UTC):
            raise HTTPException(409, "Slot cancelled or already started")
        hold = await self.db.scalar(
            select(Booking)
            .where(Booking.slot_id == slot.id, Booking.status.in_(HELD))
            .execution_options(populate_existing=True)
        )
        return slot, hold

    async def save(self, booking, slot):
        self.audit(booking, booking.status)
        await self.notify(booking, slot)
        await self.db.flush()
        return await self.detail(booking.id)

    async def book(self, data):
        if self.admin:
            raise HTTPException(403, "Only departments can request slots")
        slot, hold = await self.lock_slot(data.slot_id)
        if hold:
            raise HTTPException(409, "Printing slot no longer available")
        booking = Booking(
            id=uuid4(),
            **data.model_dump(),
            department_id=self.user.department_id,
            requested_by_id=self.user.id,
            status="pending",
        )
        self.db.add(booking)
        return await self.save(booking, slot)

    async def active_request(self, request_id):
        row = await self.detail(request_id)
        slot, booking = await self.lock_slot(row.slot_id)
        if not booking or booking.id != request_id:
            raise HTTPException(409, "This request is no longer active")
        return slot, booking

    async def review(self, request_id, data):
        if not self.admin:
            raise HTTPException(403, "Administrator required")
        slot, booking = await self.active_request(request_id)
        if booking.status != "pending":
            raise HTTPException(409, "Only pending requests can be reviewed")
        if booking.requested_by_id == self.user.id:
            raise HTTPException(403, "Cannot review your own request")
        booking.status = "approved" if data.decision == "approve" else "rejected"
        booking.reviewed_by_id = self.user.id
        booking.reviewed_at = datetime.now(UTC)
        booking.review_reason = data.reason
        return await self.save(booking, slot)

    async def release(self, request_id, data):
        slot, booking = await self.active_request(request_id)
        booking.status = "cancelled" if self.admin else "withdrawn"
        booking.released_by_id = self.user.id
        booking.released_at = datetime.now(UTC)
        booking.release_reason = data.reason
        return await self.save(booking, slot)

    async def cancel_slot(self, slot_id, data):
        if not self.admin:
            raise HTTPException(403, "Administrator required")
        slot, booking = await self.lock_slot(slot_id)
        slot.cancelled_at = datetime.now(UTC)
        slot.cancelled_by_id = self.user.id
        slot.cancellation_reason = data.reason
        self.audit(slot, "cancelled")
        if booking:
            booking.status = "cancelled"
            booking.released_at = slot.cancelled_at
            booking.released_by_id = self.user.id
            booking.release_reason = data.reason
            await self.save(booking, slot)
        await self.db.flush()
