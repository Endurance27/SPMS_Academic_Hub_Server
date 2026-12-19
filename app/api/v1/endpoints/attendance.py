import uuid
from pathlib import Path
from typing import Optional
from datetime import date as Date

from fastapi import APIRouter, Depends, HTTPException, Query, Request, Response, Header
from fastapi.responses import FileResponse
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.deps import get_current_user, get_db
from app.core.permissions import require_permission
from app.models.user import User, UserRole
from app.models.attendance import AttendanceRecordStatus
from app.schemas.attendance import (
    AttendanceSessionCreate,
    AttendanceSessionUpdate,
    CheckIn,
    QRToken,
    MeetingAccess,
    MeetingRoster,
    AttendanceRecordCreate,
    AttendanceSessionResponse,
    AttendanceSessionReport,
    AttendanceRecordResponse,
    AttendanceSessionListResponse
)
from app.schemas.pagination import PaginationMeta
from app.services.attendance_service import AttendanceService
from app.services.jitsi_service import verify_webhook

router = APIRouter()
SESSIONS = ["Attendance"]
QR = ["Attendance QR"]
RECORDS = ["Attendance Records"]


@router.get("/sessions", tags=SESSIONS, response_model=AttendanceSessionListResponse)
async def list_sessions(
    status: Optional[str] = Query(None),
    course_id: Optional[uuid.UUID] = Query(None),
    department_id: Optional[uuid.UUID] = Query(None),
    date: Optional[Date] = Query(None),
    page: int = Query(1, ge=1),
    page_size: int = Query(25, ge=1, le=100),
    current_user: User = Depends(require_permission("attendance.view")),
    db: AsyncSession = Depends(get_db)
):
    """List attendance sessions"""
    service = AttendanceService(db)
    skip = (page - 1) * page_size
    sessions, total, counts = await service.list_sessions(
        status=status,
        course_id=course_id,
        department_id=department_id,
        date=date,
        user=current_user,
        skip=skip,
        limit=page_size,
    )
    return AttendanceSessionListResponse(
        data=sessions,
        meta=PaginationMeta.build(page, page_size, total, counts=counts),
    )


@router.post("/sessions", tags=SESSIONS, response_model=AttendanceSessionResponse, status_code=201)
async def create_session(
    data: AttendanceSessionCreate,
    current_user: User = Depends(require_permission("attendance.record")),
    db: AsyncSession = Depends(get_db)
):
    """Create attendance session"""
    service = AttendanceService(db)
    return await service.create_session(data.model_dump(), current_user)


@router.patch("/sessions/{session_id}", tags=SESSIONS, response_model=AttendanceSessionResponse,
              summary="Edit a scheduled attendance session")
async def update_session(
    session_id: uuid.UUID,
    data: AttendanceSessionUpdate,
    current_user: User = Depends(require_permission("attendance.record")),
    db: AsyncSession = Depends(get_db),
):
    """Only the session lecturer can edit before opening. Send just the changed fields.
    Set schedule_item_id, venue_code or proximity_radius_m to null to clear them.
    """
    return await AttendanceService(db).update_session(session_id, data.model_dump(exclude_unset=True), current_user)


@router.post("/sessions/{session_id}/open", tags=SESSIONS, response_model=AttendanceSessionResponse)
async def open_session(
    session_id: uuid.UUID,
    current_user: User = Depends(require_permission("attendance.record")),
    db: AsyncSession = Depends(get_db)
):
    """Open attendance session for QR check-in or virtual participation"""
    service = AttendanceService(db)
    return await service.open_session(session_id, current_user)


@router.get("/lecture.js", include_in_schema=False)
async def lecture_component():
    return FileResponse(Path(__file__).resolve().parents[3] / "static" / "lecture.js",
                        media_type="text/javascript")


@router.post(
    "/sessions/{session_id}/meeting",
    tags=SESSIONS,
    summary="Join virtual meeting · Get JaaS credentials",
    response_model=MeetingAccess,
    responses={
        403: {"description": "User is not the lecturer or a registered student"},
        404: {"description": "No virtual or hybrid meeting for this session"},
        409: {"description": "Session is not live"},
        503: {"description": "JaaS credentials are missing or invalid"},
    },
)
async def join_meeting(
    response: Response,
    session_id: uuid.UUID,
    current_user: User = Depends(get_current_user),
    db: AsyncSession = Depends(get_db),
):
    """Enter the **session_id** returned by Create Session or Open Session. No request body.

    Use the lecturer or registered student SPMS token in Authorize. The response provides
    a five-minute JWT for the embedded JaaS client. Executing this request alone does
    not start video or record attendance.
    """
    response.headers["Cache-Control"] = "no-store"
    return await AttendanceService(db).meeting(session_id, current_user)


@router.get(
    "/sessions/{session_id}/meeting/roster", tags=SESSIONS,
    summary="View virtual meeting roster", response_model=MeetingRoster,
)
async def meeting_roster(
    session_id: uuid.UUID,
    response: Response,
    current_user: User = Depends(require_permission("attendance.record")),
    db: AsyncSession = Depends(get_db),
):
    """Read attendance reconstructed from verified JaaS events."""
    response.headers["Cache-Control"] = "no-store"
    return await AttendanceService(db).roster(session_id, current_user)


@router.get(
    "/sessions/{session_id}/report", tags=SESSIONS,
    summary="View completed attendance and participation history",
    response_model=AttendanceSessionReport,
    responses={
        403: {"description": "Only the session lecturer may view this report"},
        404: {"description": "Session not found"},
        409: {"description": "Session has not completed"},
    },
)
async def session_report(
    session_id: uuid.UUID,
    response: Response,
    current_user: User = Depends(require_permission("attendance.view")),
    db: AsyncSession = Depends(get_db),
):
    """Read saved results, QR check-ins and timestamped virtual connections for one class.

    Use join_count > 0 to select online participants. Concurrent devices count once
    towards attendance. Missing leave events count through closure and have null left_at.
    """
    response.headers["Cache-Control"] = "no-store"
    return await AttendanceService(db).session_report(session_id, current_user)


@router.post("/webhooks/jaas", tags=["JaaS Webhooks"])
async def jaas_webhook(
    request: Request,
    signature: str = Header("", alias="X-Jaas-Signature"),
    db: AsyncSession = Depends(get_db),
):
    """Provider callback only. 8x8 signs the raw request body. Swagger cannot sign events."""
    event = verify_webhook(await request.body(), signature)
    return await AttendanceService(db).process_webhook(event)


@router.get("/sessions/{session_id}/qr", tags=QR, response_model=QRToken)
async def get_qr_token(
    response: Response,
    session_id: uuid.UUID,
    current_user: User = Depends(require_permission("attendance.record")),
    db: AsyncSession = Depends(get_db)
):
    """Get a rotating token and its Base64 PNG for in-person or hybrid attendance."""
    response.headers["Cache-Control"] = "no-store"
    service = AttendanceService(db)
    return await service.get_qr_token(session_id, current_user)


@router.post("/check-in", tags=QR)
async def check_in(
    data: Optional[CheckIn] = None,
    token: Optional[str] = Query(None, deprecated=True, description="Legacy token-only clients. Prefer the JSON body."),
    current_user: User = Depends(get_current_user),
    db: AsyncSession = Depends(get_db)
):
    """Submit the scanned token or typed code. Include device latitude and longitude for proximity sessions."""
    if data is not None and token is not None:
        raise HTTPException(422, "Supply the token only once")
    if data is None:
        if not token or not token.isascii():
            raise HTTPException(422, "Provide a check-in token")
        return await AttendanceService(db).check_in(token, current_user)
    return await AttendanceService(db).check_in(data.token, current_user, data.latitude, data.longitude)


@router.post("/sessions/{session_id}/close", tags=SESSIONS, response_model=AttendanceSessionResponse)
async def close_session(
    session_id: uuid.UUID,
    current_user: User = Depends(require_permission("attendance.record")),
    db: AsyncSession = Depends(get_db)
):
    """Close attendance session"""
    service = AttendanceService(db)
    return await service.close_session(session_id, current_user)


@router.post("/records", tags=RECORDS, response_model=AttendanceRecordResponse, status_code=201)
async def create_record(
    data: AttendanceRecordCreate,
    current_user: User = Depends(require_permission("attendance.record")),
    db: AsyncSession = Depends(get_db)
):
    """Manual attendance record"""
    service = AttendanceService(db)
    return await service.create_record(data.model_dump(), current_user)


@router.post("/records/bulk", tags=RECORDS)
async def bulk_create_records(
    session_id: uuid.UUID,
    records: list[AttendanceRecordCreate],
    current_user: User = Depends(require_permission("attendance.record")),
    db: AsyncSession = Depends(get_db)
):
    """Bulk attendance records"""
    service = AttendanceService(db)
    return await service.bulk_create_records(session_id, [r.model_dump() for r in records], current_user)


@router.get("/records", tags=SESSIONS)
async def list_records(
    course_id: Optional[uuid.UUID] = Query(None),
    student_id: Optional[uuid.UUID] = Query(None),
    from_date: Optional[Date] = Query(None),
    to_date: Optional[Date] = Query(None),
    page: int = Query(1, ge=1),
    page_size: int = Query(25, ge=1, le=100),
    current_user: User = Depends(require_permission("attendance.view")),
    db: AsyncSession = Depends(get_db)
):
    """List attendance records"""
    service = AttendanceService(db)
    skip = (page - 1) * page_size
    records, total, stats = await service.list_records(
        course_id, student_id, from_date, to_date, current_user,
        skip=skip, limit=page_size,
    )
    return {
        "data": records,
        "meta": PaginationMeta.build(page, page_size, total, stats=stats),
    }


@router.patch("/records/{record_id}", tags=RECORDS)
async def update_record(
    record_id: uuid.UUID,
    record_status: Optional[AttendanceRecordStatus] = None,
    note: Optional[str] = None,
    current_user: User = Depends(require_permission("attendance.manage")),
    db: AsyncSession = Depends(get_db)
):
    """Update an attendance record"""
    from sqlalchemy.future import select
    from app.models.attendance import AttendanceRecord

    result = await db.execute(select(AttendanceRecord).where(AttendanceRecord.id == record_id).with_for_update())
    record = result.scalar_one_or_none()
    if not record:
        raise HTTPException(status_code=404, detail="Attendance record not found")

    from app.models.attendance import AttendanceSession
    from app.models.course import Course
    session = await db.get(AttendanceSession, record.session_id)
    if current_user.role == UserRole.DEPARTMENT:
        course = await db.get(Course, session.course_id)
        if course.department_id != current_user.department_id:
            raise HTTPException(403, "Outside your department")
    elif current_user.role != UserRole.SUPER and session.lecturer_id != current_user.id:
        raise HTTPException(403, "Outside your sessions")

    if record_status is not None:
        record.status = record_status
        record.source = "Manual entry"
        record.recorded_by_id = current_user.id
    if note is not None:
        record.note = note

    await db.commit()
    await db.refresh(record)
    return {"data": {"id": str(record.id), "status": record.status, "note": record.note}}


@router.get("/export", tags=RECORDS)
async def export_attendance(
    scope: Optional[str] = Query("department"),
    department_id: Optional[uuid.UUID] = Query(None),
    course_id: Optional[uuid.UUID] = Query(None),
    current_user: User = Depends(require_permission("attendance.manage")),
    db: AsyncSession = Depends(get_db)
):
    """Export attendance records as CSV"""
    import io
    import csv
    from fastapi.responses import StreamingResponse
    from sqlalchemy.future import select
    from sqlalchemy.orm import selectinload
    from app.models.attendance import AttendanceRecord, AttendanceSession
    from app.models.course import Course

    query = (
        select(AttendanceRecord)
        .join(AttendanceSession, AttendanceRecord.session_id == AttendanceSession.id)
        .options(
            selectinload(AttendanceRecord.student),
            selectinload(AttendanceRecord.session).selectinload(AttendanceSession.course),
        )
    )
    if current_user.role == UserRole.LECTURER:
        query = query.where(AttendanceSession.lecturer_id == current_user.id)
    elif current_user.role == UserRole.DEPARTMENT:
        query = query.where(AttendanceSession.course.has(Course.department_id == current_user.department_id))
    elif current_user.role != UserRole.SUPER:
        raise HTTPException(403, "Staff only")
    if department_id or (scope == "department" and current_user.department_id):
        dept_id = department_id or current_user.department_id
        query = query.where(AttendanceSession.course.has(Course.department_id == dept_id))
    if course_id:
        query = query.where(AttendanceRecord.course_id == course_id)

    query = query.order_by(AttendanceRecord.recorded_at.desc())
    result = await db.execute(query)
    records = result.scalars().all()

    output = io.StringIO()
    writer = csv.writer(output)
    writer.writerow(["Course", "Student", "Date", "Status", "Source"])
    for r in records:
        course_code = r.session.course.code if r.session and r.session.course else r.course_id or ""
        student_name = r.student.name if r.student else ""
        date_str = r.session.date.strftime("%Y-%m-%d")
        writer.writerow([course_code, student_name, date_str, r.status.value if r.status else "", r.source or ""])

    output.seek(0)
    return StreamingResponse(
        output,
        media_type="text/csv",
        headers={"Content-Disposition": "attachment; filename=attendance-register.csv"}
    )
