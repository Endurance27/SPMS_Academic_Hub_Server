import enum
import uuid


from sqlalchemy import Column, DateTime, String, ForeignKey, Integer, Text, Enum, LargeBinary, func
from sqlalchemy.dialects.postgresql import UUID
from sqlalchemy.orm import relationship

from app.core.database import Base


class GraduationStatus(str, enum.Enum):
    SUBMITTED = "Submitted"
    VALIDATED = "Validated"
    RETURNED = "Returned"


class GraduationSubmission(Base):
    __tablename__ = "graduation_submissions"

    id = Column(
        UUID(as_uuid=True), primary_key=True, default=uuid.uuid4, unique=True, nullable=False
    )
    department_id = Column(UUID(as_uuid=True), ForeignKey("departments.id"), nullable=False)
    programme_id = Column(UUID(as_uuid=True), ForeignKey("programmes.id"))
    programme_text = Column(String(255))
    student_category = Column(String(50), nullable=False)
    year_group = Column(String(50), nullable=False)
    academic_year = Column(String(20), nullable=False)
    declared_count = Column(Integer, nullable=False)
    filename = Column(String(255), nullable=False)
    file_content = Column(LargeBinary, nullable=True)
    content_type = Column(String(255))
    file_size = Column(Integer, nullable=True)
    status = Column(Enum(GraduationStatus), default=GraduationStatus.SUBMITTED)
    review_comment = Column(Text)
    reviewed_by_id = Column(UUID(as_uuid=True), ForeignKey("users.id"))
    reviewed_at = Column(DateTime(timezone=True))
    created_by_id = Column(UUID(as_uuid=True), ForeignKey("users.id"), nullable=False)

    created_at = Column(DateTime(timezone=True), server_default=func.now())
    updated_at = Column(DateTime(timezone=True), onupdate=func.now(), server_default=func.now())

    # Relationships
    department = relationship("Department")
    programme = relationship("Programme")
    reviewed_by = relationship("User", foreign_keys=[reviewed_by_id])
    created_by = relationship("User", foreign_keys=[created_by_id])
