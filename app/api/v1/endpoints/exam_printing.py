from datetime import date
from typing import Annotated
from uuid import UUID

from fastapi import APIRouter, Depends, Query, Response
from pydantic import BaseModel
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.deps import get_current_user, get_db
from app.models.user import User
from app.schemas.exam_printing import (
    Booking,
    PublishSlots,
    Release,
    RequestStatus,
    RequestView,
    Review,
    SlotStatus,
    SlotView,
)
from app.schemas.pagination import PaginationMeta
from app.services.exam_printing_service import PrintingService

router = APIRouter(prefix="/exam-printing", tags=["Exam printing"])


class Calendar(BaseModel):
    data: list[SlotView]
    meta: PaginationMeta


class History(BaseModel):
    data: list[RequestView]
    meta: PaginationMeta


def printing_service(
    response: Response,
    db: Annotated[AsyncSession, Depends(get_db)],
    user: Annotated[User, Depends(get_current_user)],
) -> PrintingService:
    response.headers["Cache-Control"] = "private, no-store"
    return PrintingService(db, user)


Service = Annotated[PrintingService, Depends(printing_service)]
Page = Annotated[int, Query(ge=1)]
Size = Annotated[int, Query(ge=1, le=100)]


@router.post("/slots", response_model=list[SlotView], status_code=201)
async def publish_slots(data: PublishSlots, service: Service):
    """Admin publishes a batch of dated slots in Accra time. The entire batch succeeds or fails."""
    return await service.publish(data)


@router.get("/slots", response_model=Calendar)
async def list_slots(
    service: Service,
    from_date: date | None = None,
    to_date: date | None = None,
    status: SlotStatus | None = None,
    page: Page = 1,
    page_size: Size = 25,
):
    """Departments see only open future slots. Admins can filter the whole calendar."""
    return await service.calendar(from_date, to_date, status, page, page_size)


@router.post("/slots/{slot_id}/cancel", status_code=204)
async def cancel_slot(slot_id: UUID, data: Release, service: Service):
    """Admin closes the slot and cancels any active booking, notifying the department."""
    await service.cancel_slot(slot_id, data)


@router.post("/requests", response_model=RequestView, status_code=201)
async def request_printing(data: Booking, service: Service):
    """Hold a slot for the authenticated department. Never submit exam content."""
    return await service.book(data)


@router.get("/requests", response_model=History)
async def list_printing_requests(
    service: Service,
    from_date: date | None = None,
    to_date: date | None = None,
    status: RequestStatus | None = None,
    department_id: UUID | None = None,
    slot_id: UUID | None = None,
    page: Page = 1,
    page_size: Size = 25,
):
    """Filter by appointment date and status. Pending requests are ordered by earliest slot."""
    return await service.history(
        from_date, to_date, status, department_id, slot_id, page, page_size
    )


@router.get("/requests/{request_id}", response_model=RequestView)
async def printing_request(request_id: UUID, service: Service):
    return await service.detail(request_id)


@router.post("/requests/{request_id}/review", response_model=RequestView)
async def review_printing_request(request_id: UUID, data: Review, service: Service):
    """Admin approves or rejects a pending request. Rejection requires a reason."""
    return await service.review(request_id, data)


@router.post("/requests/{request_id}/release", response_model=RequestView)
async def release_printing_request(request_id: UUID, data: Release, service: Service):
    """Department withdraws or admin cancels a booking. The slot becomes available again."""
    return await service.release(request_id, data)
