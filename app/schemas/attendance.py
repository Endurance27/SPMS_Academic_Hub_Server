from uuid import UUID
from typing import Optional, Literal, Annotated
from pydantic import BaseModel, Field, model_validator
from datetime import datetime, date as Date


class JaaSWebhook(BaseModel):
    appId: str
    sessionId: str = Field(min_length=1, max_length=128)
    idempotencyKey: str = Field(min_length=1, max_length=128)
    eventType: str
    fqn: str
    timestamp: int = Field(strict=True, ge=1_000_000_000_000, le=9_999_999_999_999)
    data: dict = Field(default_factory=dict)


class MeetingAccess(BaseModel):
    app_id: str
    domain: str
    room_name: str
    jwt: str
    is_host: bool


class RosterStudent(BaseModel):
    student_id: UUID
    name: str
    student_number: Optional[str]
    online: bool
    first_join: Optional[datetime]
    late: bool
    seconds: int
    qualified: bool


class MeetingRoster(BaseModel):
    students: list[RosterStudent]
    minimum_attendance_percent: int
    status: str
    receiving_events: bool


SessionType = Literal["in-person", "virtual", "hybrid"]


ClockTime = Annotated[str, Field(pattern=r"^(?:[01][0-9]|2[0-3]):[0-5][0-9]$", examples=["09:00"])]
Radius = Annotated[int, Field(gt=0, description="Maximum metres from the venue for QR check-in. Null disables proximity checks.")]
VenueCode = Annotated[str, Field(max_length=50)]


class AttendanceSessionCreate(BaseModel):
    course_id: UUID
    schedule_item_id: Optional[UUID] = Field(
        None, description="Optional. Use the matching id from GET /api/schedule or omit for a standalone lecture."
    )
    date: datetime | Date
    start_time: ClockTime
    end_time: ClockTime
    venue_code: Optional[VenueCode] = None
    proximity_radius_m: Optional[Radius] = None
    session_type: SessionType = "in-person"
    minimum_attendance_percent: int = Field(75, ge=1, le=100)


class AttendanceSessionUpdate(BaseModel, extra="forbid"):
    model_config = {"json_schema_extra": {"examples": [{"start_time": "10:00", "end_time": "11:00"}]}}

    schedule_item_id: Optional[UUID] = None
    date: datetime | Date | None = None
    start_time: Optional[ClockTime] = None
    end_time: Optional[ClockTime] = None
    venue_code: Optional[VenueCode] = None
    proximity_radius_m: Optional[Radius] = None
    session_type: Optional[SessionType] = None
    minimum_attendance_percent: Optional[int] = Field(None, ge=1, le=100)

    @model_validator(mode="after")
    def validate_changes(self):
        if not self.model_fields_set:
            raise ValueError("Provide at least one session field")
        for key in self.model_fields_set - {"schedule_item_id", "venue_code", "proximity_radius_m"}:
            if getattr(self, key) is None:
                raise ValueError(f"{key} cannot be null")
        return self


class CheckIn(BaseModel, extra="forbid"):
    model_config = {"json_schema_extra": {"examples": [{"token": "1234abcd", "latitude": 5.6504, "longitude": -0.19}]}}

    token: str = Field(pattern="^[a-fA-F0-9]{8}$", examples=["1234abcd"])
    latitude: Optional[float] = Field(None, ge=-90, le=90, allow_inf_nan=False)
    longitude: Optional[float] = Field(None, ge=-180, le=180, allow_inf_nan=False)


class QRToken(BaseModel):
    token: str
    expires_at: int
    qr_png_base64: str
    proximity_radius_m: Optional[int]


class AttendanceRecordCreate(BaseModel):
    session_id: Optional[UUID] = None
    course_id: Optional[UUID] = None
    session_date: Optional[datetime | Date] = None
    student_id: UUID
    status: Literal["Present", "Late", "Absent", "Excused"] = "Present"
    note: Optional[str] = None


class AttendanceSessionResponse(BaseModel):
    id: UUID
    course_id: UUID
    schedule_item_id: Optional[UUID]
    lecturer_id: UUID
    session_type: SessionType
    minimum_attendance_percent: int
    date: datetime | Date
    start_time: str
    end_time: str
    venue_code: Optional[str]
    proximity_radius_m: Optional[int]
    status: str
    opened_at: Optional[datetime]
    closed_at: Optional[datetime]
    expected_count: int
    present_count: int = 0
    late_count: int = 0
    absent_count: int = 0
    excused_count: int = 0
    rate: float = 0.0

    class Config:
        from_attributes = True


class AttendanceRecordResponse(BaseModel):
    id: UUID
    session_id: UUID
    course_id: UUID
    student_id: UUID
    status: str
    source: str
    recorded_at: datetime
    note: Optional[str]

    class Config:
        from_attributes = True


class AttendanceSessionListResponse(BaseModel):
    data: list[AttendanceSessionResponse]
    meta: dict


class ParticipationInterval(BaseModel):
    joined_at: datetime
    left_at: Optional[datetime] = Field(description="Verified leave time, null if counted to session close.")
    duration_seconds: float


class StudentAttendanceReport(BaseModel):
    student_id: UUID
    name: str
    student_number: Optional[str]
    record_id: Optional[UUID]
    attendance_status: Optional[Literal["Present", "Late", "Absent", "Excused"]]
    source: Optional[str]
    recorded_at: Optional[datetime]
    note: Optional[str]
    qr_check_in_at: Optional[datetime]
    first_join: Optional[datetime]
    last_leave: Optional[datetime]
    join_count: int
    total_duration_seconds: float = Field(description="Online seconds with overlapping connections counted once.")
    attendance_percentage: Optional[float]
    qualified: Optional[bool] = Field(description="Virtual threshold result, independent of the saved status.")
    participation_history: list[ParticipationInterval]


class AttendanceSessionReport(BaseModel):
    session_id: UUID
    course_id: UUID
    session_type: SessionType
    status: Literal["completed"]
    opened_at: Optional[datetime]
    started_at: Optional[datetime]
    closed_at: Optional[datetime]
    minimum_attendance_percent: int
    total_duration_seconds: Optional[float]
    receiving_events: bool
    expected_count: int
    present_count: int
    late_count: int
    absent_count: int
    excused_count: int
    students: list[StudentAttendanceReport]
