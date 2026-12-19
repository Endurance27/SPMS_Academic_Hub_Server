import uuid

from sqlalchemy import (
    CheckConstraint,
    Column,
    DateTime,
    ForeignKey,
    Index,
    Integer,
    String,
    func,
    text,
)
from sqlalchemy.dialects.postgresql import UUID, ExcludeConstraint

from app.core.database import Base


class PrintingSlot(Base):
    __tablename__ = "printing_slots"

    id = Column(UUID(as_uuid=True), primary_key=True, default=uuid.uuid4)
    starts_at = Column(DateTime(timezone=True), nullable=False)
    ends_at = Column(DateTime(timezone=True), nullable=False)
    created_by_id = Column(UUID(as_uuid=True), ForeignKey("users.id"), nullable=False)
    created_at = Column(DateTime(timezone=True), server_default=func.now(), nullable=False)
    cancelled_by_id = Column(UUID(as_uuid=True), ForeignKey("users.id"))
    cancelled_at = Column(DateTime(timezone=True))
    cancellation_reason = Column(String(500))

    __table_args__ = (
        CheckConstraint("ends_at > starts_at", name="ck_printing_duration"),
        ExcludeConstraint(
            (func.tstzrange(starts_at, ends_at), "&&"),
            where=text("cancelled_at IS NULL"),
            name="ex_printing_overlap",
        ),
        Index("ix_printing_start", "starts_at"),
    )


class PrintingRequest(Base):
    __tablename__ = "printing_requests"

    id = Column(UUID(as_uuid=True), primary_key=True, default=uuid.uuid4)
    slot_id = Column(UUID(as_uuid=True), ForeignKey("printing_slots.id"), nullable=False)
    department_id = Column(UUID(as_uuid=True), ForeignKey("departments.id"), nullable=False)
    requested_by_id = Column(UUID(as_uuid=True), ForeignKey("users.id"), nullable=False)
    requested_at = Column(DateTime(timezone=True), server_default=func.now(), nullable=False)
    paper_count = Column(Integer)
    estimated_pages = Column(Integer)
    status = Column(String(16), nullable=False)
    reviewed_by_id = Column(UUID(as_uuid=True), ForeignKey("users.id"))
    reviewed_at = Column(DateTime(timezone=True))
    review_reason = Column(String(500))
    released_by_id = Column(UUID(as_uuid=True), ForeignKey("users.id"))
    released_at = Column(DateTime(timezone=True))
    release_reason = Column(String(500))

    __table_args__ = (
        CheckConstraint(
            "status IN ('pending','approved','rejected','withdrawn','cancelled')",
            name="ck_printing_status",
        ),
        CheckConstraint(
            "status <> 'rejected' OR coalesce(length(trim(review_reason)),0)>0",
            name="ck_printing_rejection",
        ),
        Index(
            "uq_printing_hold",
            "slot_id",
            unique=True,
            postgresql_where=text("status IN ('pending','approved')"),
        ),
        Index("ix_printing_department", "department_id", "requested_at"),
    )
