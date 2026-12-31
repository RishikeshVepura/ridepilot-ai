"""Validated browser actions for pickup and drop-off state."""

from __future__ import annotations

import uuid
from datetime import datetime
from typing import Annotated, Literal

from pydantic import BaseModel, ConfigDict, Field, field_validator

Role = Literal["pickup", "dropoff"]


class _Action(BaseModel):
    model_config = ConfigDict(extra="forbid")


class SelectCandidate(_Action):
    type: Literal["select_candidate"]
    role: Role
    candidate_id: uuid.UUID


class SelectReplacementCandidate(_Action):
    type: Literal["select_replacement_candidate"]
    role: Role
    search_id: uuid.UUID
    candidate_id: uuid.UUID


class PinAction(_Action):
    type: Literal["place_pin", "move_pin"]
    role: Role
    lat: float = Field(ge=-90, le=90, allow_inf_nan=False)
    lng: float = Field(ge=-180, le=180, allow_inf_nan=False)


class SubmitGPS(_Action):
    type: Literal["submit_gps"]
    role: Literal["pickup"]
    lat: float = Field(ge=-90, le=90, allow_inf_nan=False)
    lng: float = Field(ge=-180, le=180, allow_inf_nan=False)
    accuracy_m: float = Field(ge=0, allow_inf_nan=False)
    captured_at: datetime

    @field_validator("captured_at")
    @classmethod
    def captured_time_has_timezone(cls, value: datetime) -> datetime:
        if value.tzinfo is None or value.utcoffset() is None:
            raise ValueError("captured_at must include a timezone")
        return value


class GPSFailed(_Action):
    type: Literal["gps_failed"]
    role: Literal["pickup"]
    reason: Literal["PERMISSION_DENIED", "POSITION_UNAVAILABLE", "TIMEOUT"]


class ChangePoint(_Action):
    type: Literal["change_point"]
    role: Role


class ConfirmPoints(_Action):
    type: Literal["confirm_pickup_dropoff"]


TripLocationActionBody = Annotated[
    SelectCandidate | SelectReplacementCandidate | PinAction | SubmitGPS | GPSFailed
    | ChangePoint | ConfirmPoints,
    Field(discriminator="type"),
]


class TripLocationActionRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")

    user_id: str = Field(min_length=1)
    action_id: uuid.UUID
    expected_version: int = Field(ge=0)
    action: TripLocationActionBody

    @field_validator("user_id")
    @classmethod
    def normalize_user_id(cls, value: str) -> str:
        value = value.strip()
        if not value:
            raise ValueError("user_id must not be blank")
        return value


class CreateChatSessionRequest(BaseModel):
    user_id: str = Field(min_length=1)

    @field_validator("user_id")
    @classmethod
    def normalize_user_id(cls, value: str) -> str:
        value = value.strip()
        if not value:
            raise ValueError("user_id must not be blank")
        return value
