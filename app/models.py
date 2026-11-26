"""Pydantic request/response models."""

from __future__ import annotations

from decimal import Decimal
from typing import List, Optional

from pydantic import BaseModel, Field, StrictInt, field_validator

from .services import DomainError, parse_decimal_interval


class RawRecordIn(BaseModel):
    sample_id: StrictInt = Field(..., description="Unique sampling number within the batch")
    temp_code: StrictInt = Field(..., description="Raw integer temperature code")


class BatchIn(BaseModel):
    batch_id: str = Field(..., min_length=1, max_length=128)
    probe_id: str = Field(..., min_length=1, max_length=128)
    records: List[RawRecordIn] = Field(..., min_length=1, max_length=200)

    @field_validator("batch_id", "probe_id")
    @classmethod
    def _non_blank(cls, value: str) -> str:
        if not value.strip():
            raise ValueError("must not be blank")
        return value.strip()


class CheckIn(BaseModel):
    sample_id: StrictInt
    low_c: Decimal
    high_c: Decimal
    seen_version: StrictInt = Field(
        ..., ge=0,
        description="Check version the inspector saw; use 0 for the first check",
    )

    @field_validator("low_c", "high_c")
    @classmethod
    def _finite(cls, value: Decimal) -> Decimal:
        if not value.is_finite():
            raise ValueError("must be a finite number")
        return value


class AvailableItem(BaseModel):
    sample_id: int
    temperature_c: float


class PendingItem(BaseModel):
    sample_id: int
    reason: str


class AddedItem(BaseModel):
    sample_id: int
    temperature_c: float


class ChangedItem(BaseModel):
    sample_id: int
    previous_temperature_c: float
    temperature_c: float


class WithdrawnItem(BaseModel):
    sample_id: int
    previous_temperature_c: float
    reason: str


class SupplyResponse(BaseModel):
    batch_id: str
    version: int
    supply_status: str  # ok | no_checks_yet | check_conflict
    passing_segments: List[List[int]]
    available: List[AvailableItem]
    pending: List[PendingItem]
    added: Optional[List[AddedItem]] = None
    changed: Optional[List[ChangedItem]] = None
    withdrawn: Optional[List[WithdrawnItem]] = None
    since_version: Optional[int] = None


class BatchMeta(BaseModel):
    batch_id: str
    probe_id: str
    created_at: str
    record_count: int
    version: int


class CheckResponse(BaseModel):
    batch_id: str
    version: int
    check_id: int
    sample_id: int
    low_c: Decimal
    high_c: Decimal


class RetestPlanRequest(BaseModel):
    seen_version: StrictInt = Field(
        ..., ge=0,
        description="Check version the foreman saw when the batch stopped.",
    )
    frozen_check_ids: List[int] = Field(
        default_factory=list,
        description="Current check ids that must not be modified.",
    )


class RetestCheckItem(BaseModel):
    check_id: int
    version: int
    sample_id: int
    low_c: Decimal
    high_c: Decimal


class RetestPlanResponse(BaseModel):
    batch_id: str
    version: int
    plan_status: str  # feasible | no_segment_passed | all_checks_frozen
    reason: Optional[str] = None
    retest_checks: List[RetestCheckItem]
    trial_segment: Optional[List[int]] = None
    passing_segments: List[List[int]]


class RetestItemIn(BaseModel):
    check_id: StrictInt = Field(
        ..., description="Current check id being re-measured (obtained from the plan).",
    )
    sample_id: StrictInt
    low_c: Decimal
    high_c: Decimal

    @field_validator("low_c", "high_c")
    @classmethod
    def _finite(cls, value: Decimal) -> Decimal:
        if not value.is_finite():
            raise ValueError("must be a finite number")
        return value


class RetestSubmitRequest(BaseModel):
    seen_version: StrictInt = Field(
        ..., ge=0,
        description="Version the foreman based the retest on; must equal current.",
    )
    items: List[RetestItemIn] = Field(..., min_length=1)


class RetestRecordedItem(BaseModel):
    check_id: int
    replaced_check_id: int
    version: int
    sample_id: int
    low_c: Decimal
    high_c: Decimal


class RetestSubmitResponse(BaseModel):
    batch_id: str
    version: int
    supply_status: str  # ok
    recorded: List[RetestRecordedItem]
    passing_segments: List[List[int]]


def validate_interval(payload: CheckIn) -> tuple[Decimal, Decimal]:
    try:
        return parse_decimal_interval(payload.low_c, payload.high_c)
    except DomainError as exc:
        raise ValueError(str(exc)) from exc
