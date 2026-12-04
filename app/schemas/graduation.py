import uuid
from datetime import datetime
from typing import List, Optional

from pydantic import BaseModel

from app.models.graduation import GraduationStatus


class GraduationSubmissionResponse(BaseModel):
    id: uuid.UUID
    department_id: uuid.UUID
    department_name: Optional[str] = None
    programme_id: Optional[uuid.UUID] = None
    programme_text: Optional[str] = None
    student_category: str
    year_group: str
    academic_year: str
    declared_count: int
    filename: str
    content_type: Optional[str] = None
    file_size: int
    status: GraduationStatus
    review_comment: Optional[str] = None
    reviewed_by_id: Optional[uuid.UUID] = None
    reviewed_at: Optional[datetime] = None
    created_by_id: uuid.UUID
    created_at: datetime

    class Config:
        from_attributes = True


class GraduationListResponse(BaseModel):
    data: List[GraduationSubmissionResponse]
    meta: Optional[dict] = None
