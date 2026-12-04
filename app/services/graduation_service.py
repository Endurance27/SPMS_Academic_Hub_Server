import uuid
from datetime import datetime, timezone
from typing import List, Optional

from sqlalchemy import func, select
from sqlalchemy.ext.asyncio import AsyncSession

from app.models.graduation import GraduationStatus, GraduationSubmission


class GraduationService:
    def __init__(self, db: AsyncSession):
        self.db = db

    async def create_submission(
        self, *, file_content: bytes, filename: str, content_type: Optional[str],
        department_id: uuid.UUID, programme_id: Optional[uuid.UUID],
        programme_text: Optional[str], student_category: str, year_group: str, academic_year: str,
        declared_count: int, created_by_id: uuid.UUID,
    ) -> GraduationSubmission:
        if not file_content:
            raise ValueError("The uploaded file is empty.")
        submission = GraduationSubmission(
            department_id=department_id,
            programme_id=programme_id,
            programme_text=programme_text,
            student_category=student_category,
            year_group=year_group,
            academic_year=academic_year,
            declared_count=declared_count,
            filename=filename,
            content_type=content_type,
            file_size=len(file_content),
            file_content=file_content,
            status=GraduationStatus.SUBMITTED,
            created_by_id=created_by_id,
        )
        self.db.add(submission)
        await self.db.commit()
        await self.db.refresh(submission)
        return submission

    async def list_submissions(
        self, department_id: Optional[uuid.UUID] = None,
        year_group: Optional[str] = None, academic_year: Optional[str] = None,
        student_category: Optional[str] = None,
        status: Optional[str] = None, skip: int = 0, limit: int = 25,
    ) -> tuple[List[GraduationSubmission], int, dict]:
        query = select(GraduationSubmission)
        if department_id:
            query = query.where(GraduationSubmission.department_id == department_id)
        if academic_year:
            query = query.where(GraduationSubmission.academic_year == academic_year)
        if year_group:
            query = query.where(GraduationSubmission.year_group == year_group)
        if student_category:
            query = query.where(GraduationSubmission.student_category == student_category)
        if status:
            query = query.where(GraduationSubmission.status == status)
        total = await self.db.scalar(select(func.count()).select_from(query.subquery())) or 0
        rows = await self.db.execute(query.order_by(GraduationSubmission.created_at.desc()).offset(skip).limit(limit))
        submissions = list(rows.scalars().all())
        count_query = select(GraduationSubmission.status, func.count(GraduationSubmission.id))
        if department_id:
            count_query = count_query.where(GraduationSubmission.department_id == department_id)
        counts_result = await self.db.execute(count_query.group_by(GraduationSubmission.status))
        counts = {s.value: n for s, n in counts_result.all()}
        for value in GraduationStatus:
            counts.setdefault(value.value, 0)
        return submissions, total, counts

    async def get_submission(self, submission_id: uuid.UUID) -> Optional[GraduationSubmission]:
        return await self.db.get(GraduationSubmission, submission_id)

    async def validate_submission(self, submission_id: uuid.UUID, reviewer_id: uuid.UUID) -> GraduationSubmission:
        submission = await self.get_submission(submission_id)
        if not submission:
            raise ValueError("Submission not found.")
        if submission.status != GraduationStatus.SUBMITTED:
            raise ValueError("Only submitted entries can be validated.")
        submission.status = GraduationStatus.VALIDATED
        submission.reviewed_by_id = reviewer_id
        submission.reviewed_at = datetime.now(timezone.utc)
        await self.db.commit()
        await self.db.refresh(submission)
        return submission

    async def return_submission(self, submission_id: uuid.UUID, reviewer_id: uuid.UUID, comment: str) -> GraduationSubmission:
        submission = await self.get_submission(submission_id)
        if not submission:
            raise ValueError("Submission not found.")
        if submission.status != GraduationStatus.SUBMITTED:
            raise ValueError("Only submitted entries can be returned.")
        submission.status = GraduationStatus.RETURNED
        submission.review_comment = comment
        submission.reviewed_by_id = reviewer_id
        submission.reviewed_at = datetime.now(timezone.utc)
        await self.db.commit()
        await self.db.refresh(submission)
        return submission
