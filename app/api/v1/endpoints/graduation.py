from typing import Optional
from uuid import UUID
from urllib.parse import quote

from fastapi import APIRouter, Depends, File, Form, HTTPException, Query, UploadFile, status
from fastapi.responses import Response
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.deps import get_db
from app.core.permissions import require_permission
from app.models.user import User, UserRole
from app.schemas.graduation import GraduationListResponse, GraduationSubmissionResponse
from app.schemas.pagination import PaginationMeta
from app.services.graduation_service import GraduationService

router = APIRouter()


@router.post("/submissions", response_model=GraduationSubmissionResponse, status_code=status.HTTP_201_CREATED)
async def create_submission(
    file: UploadFile = File(...),
    year_group: str = Form(...),
    academic_year: str = Form(...),
    student_category: str = Form(...),
    declared_count: int = Form(..., ge=1),
    department_id: Optional[UUID] = Form(None),
    programme_id: Optional[UUID] = Form(None),
    programme_text: Optional[str] = Form(None),
    current_user: User = Depends(require_permission("graduation.submit")),
    db: AsyncSession = Depends(get_db),
):
    selected_department = current_user.department_id if current_user.role == UserRole.DEPARTMENT else (department_id or current_user.department_id)
    if not selected_department:
        raise HTTPException(status_code=400, detail="Specify a department for this graduation file.")
    if current_user.role == UserRole.DEPARTMENT and department_id and department_id != current_user.department_id:
        raise HTTPException(status_code=403, detail="You can only upload files for your department.")
    if not file.filename:
        raise HTTPException(status_code=400, detail="The uploaded file must have a filename.")
    try:
        result = await GraduationService(db).create_submission(
            file_content=await file.read(), filename=file.filename,
            content_type=file.content_type, department_id=selected_department,
            programme_id=programme_id, programme_text=programme_text,
            student_category=student_category, year_group=year_group,
            academic_year=academic_year,
            declared_count=declared_count, created_by_id=current_user.id,
        )
        return GraduationSubmissionResponse.model_validate(result)
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc))


@router.get("/submissions", response_model=GraduationListResponse)
async def list_submissions(
    status_filter: Optional[str] = Query(None, alias="status"),
    department_id: Optional[UUID] = Query(None),
    academic_year: Optional[str] = Query(None),
    year_group: Optional[str] = Query(None),
    student_category: Optional[str] = Query(None),
    page: int = Query(1, ge=1), page_size: int = Query(25, ge=1, le=100),
    current_user: User = Depends(require_permission("graduation.view")),
    db: AsyncSession = Depends(get_db),
):
    if current_user.role == UserRole.DEPARTMENT:
        department_id = current_user.department_id
    submissions, total, counts = await GraduationService(db).list_submissions(
        department_id=department_id, academic_year=academic_year, year_group=year_group,
        student_category=student_category, status=status_filter,
        skip=(page - 1) * page_size, limit=page_size,
    )
    return GraduationListResponse(
        data=[GraduationSubmissionResponse.model_validate(s) for s in submissions],
        meta=PaginationMeta.build(page, page_size, total, counts=counts),
    )


async def _visible_submission(service: GraduationService, submission_id: UUID, user: User):
    submission = await service.get_submission(submission_id)
    if not submission:
        raise HTTPException(status_code=404, detail="Graduation file not found.")
    if user.role == UserRole.DEPARTMENT and submission.department_id != user.department_id:
        raise HTTPException(status_code=404, detail="Graduation file not found.")
    return submission


@router.get("/submissions/{submission_id}", response_model=GraduationSubmissionResponse)
async def get_submission(submission_id: UUID, current_user: User = Depends(require_permission("graduation.view")), db: AsyncSession = Depends(get_db)):
    submission = await _visible_submission(GraduationService(db), submission_id, current_user)
    return GraduationSubmissionResponse.model_validate(submission)


@router.get("/submissions/{submission_id}/file")
async def download_submission_file(submission_id: UUID, current_user: User = Depends(require_permission("graduation.view")), db: AsyncSession = Depends(get_db)):
    submission = await _visible_submission(GraduationService(db), submission_id, current_user)
    if not submission.file_content:
        raise HTTPException(status_code=404, detail="This legacy submission has no stored file.")
    filename = submission.filename.replace("\r", "").replace("\n", "")
    return Response(
        content=submission.file_content,
        media_type=submission.content_type or "application/octet-stream",
        headers={"Content-Disposition": f"attachment; filename*=UTF-8''{quote(filename)}"},
    )


@router.post("/submissions/{submission_id}/validate", response_model=GraduationSubmissionResponse)
async def validate_submission(submission_id: UUID, current_user: User = Depends(require_permission("graduation.review")), db: AsyncSession = Depends(get_db)):
    try:
        submission = await GraduationService(db).validate_submission(submission_id, current_user.id)
        return GraduationSubmissionResponse.model_validate(submission)
    except ValueError as exc:
        raise HTTPException(status_code=409, detail=str(exc))


@router.post("/submissions/{submission_id}/return", response_model=GraduationSubmissionResponse)
async def return_submission(submission_id: UUID, comment: str = Form(...), current_user: User = Depends(require_permission("graduation.review")), db: AsyncSession = Depends(get_db)):
    if not comment.strip():
        raise HTTPException(status_code=400, detail="Add a review comment before returning this file.")
    try:
        submission = await GraduationService(db).return_submission(submission_id, current_user.id, comment.strip())
        return GraduationSubmissionResponse.model_validate(submission)
    except ValueError as exc:
        raise HTTPException(status_code=409, detail=str(exc))
