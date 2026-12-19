import itertools
from datetime import UTC, date, datetime, time
from typing import Annotated, Literal
from uuid import UUID

from pydantic import AfterValidator, BaseModel, ConfigDict, Field, model_validator

RequestStatus = Literal["pending", "approved", "rejected", "withdrawn", "cancelled", "expired"]
SlotStatus = Literal["available", "pending", "approved", "cancelled", "started"]


class Payload(BaseModel):
    model_config = ConfigDict(extra="forbid", str_strip_whitespace=True)


def normalize_time(value: str) -> str:
    if value[-1].isdigit():
        return value
    hour, minute = value[:-2].strip().split(":")
    hour24 = int(hour) % 12 + (12 if value[-2:].upper() == "PM" else 0)
    return f"{hour24:02d}:{minute}"


CampusTime = Annotated[
    str,
    Field(
        pattern=r"^(([01][0-9]|2[0-3]):[0-5][0-9]|(0?[1-9]|1[0-2]):[0-5][0-9] ?[AaPp][Mm])$",
        description="Accra time (UTC). Use 24-hour HH:MM or include AM/PM. 04:30 means 4:30 AM.",
    ),
    AfterValidator(normalize_time),
]


class Window(Payload):
    day: date
    start: CampusTime = Field(examples=["16:30", "4:30 PM"])
    end: CampusTime = Field(examples=["17:30", "5:30 PM"])

    @model_validator(mode="after")
    def valid_interval(self):
        if self.start >= self.end:
            raise ValueError("End must be later than start on the same day")
        return self

    def bounds(self):
        # The Accra campus uses UTC year round.
        return tuple(
            datetime.combine(self.day, time.fromisoformat(t), UTC) for t in (self.start, self.end)
        )


class PublishSlots(Payload):
    slots: list[Window] = Field(min_length=1, max_length=100)

    @model_validator(mode="after")
    def disjoint(self):
        windows = sorted(w.bounds() for w in self.slots)
        if any(left[1] > right[0] for left, right in itertools.pairwise(windows)):
            raise ValueError("Slots in the same batch cannot overlap")
        return self


class Booking(Payload):
    slot_id: UUID
    paper_count: int | None = Field(
        None, strict=True, ge=1, le=2147483647, description="Number of distinct exam papers"
    )
    estimated_pages: int | None = Field(
        None, strict=True, ge=1, le=2147483647, description="Total pages across all copies"
    )


class Review(Payload):
    decision: Literal["approve", "reject"]
    reason: str | None = Field(None, min_length=1, max_length=500)

    @model_validator(mode="after")
    def rejection_reason(self):
        if self.decision == "reject" and not self.reason:
            raise ValueError("A rejection requires a reason")
        return self


class Release(Payload):
    reason: str = Field(min_length=1, max_length=500)


class SlotView(BaseModel):
    id: UUID
    starts_at: datetime
    ends_at: datetime
    status: SlotStatus


class RequestView(BaseModel):
    id: UUID
    slot_id: UUID
    starts_at: datetime
    ends_at: datetime
    department_id: UUID
    department_name: str
    requested_by_id: UUID
    requested_at: datetime
    paper_count: int | None
    estimated_pages: int | None
    status: RequestStatus
    reviewed_by_id: UUID | None
    reviewed_at: datetime | None
    review_reason: str | None
    released_by_id: UUID | None
    released_at: datetime | None
    release_reason: str | None
