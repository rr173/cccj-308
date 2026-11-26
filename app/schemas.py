"""请求/响应模型。"""
from __future__ import annotations

from typing import Literal, Optional

from pydantic import BaseModel, Field, field_validator

BoxState = Literal["AVAILABLE", "IN_TRANSIT", "MISSING", "RETURNING"]
ManifestStatus = Literal["IN_TRANSIT", "OPENED", "CLOSED"]
LineStatus = Literal[
    "IN_TRANSIT", "RECEIVED", "MISSING", "RESOLVED_MISSING", "CROSS_RESOLVED"
]
QuarantineStatus = Literal["QUARANTINED", "RELEASED"]


def _nonempty(v: str) -> str:
    if v is None or not v.strip():
        raise ValueError("must not be empty")
    return v.strip()


# ---------------- 管理端 ----------------

class StationIn(BaseModel):
    code: str
    name: str

    _v_code = field_validator("code")(_nonempty)
    _v_name = field_validator("name")(_nonempty)


class BoxIn(BaseModel):
    code: str
    station_code: str = Field(..., description="初始入站（变为该站可用箱）")

    _v_code = field_validator("code")(_nonempty)


# ---------------- 交接 ----------------

class BoxLineIn(BaseModel):
    box_code: str
    seal_no: str

    _v_box = field_validator("box_code")(_nonempty)
    _v_seal = field_validator("seal_no")(_nonempty)


class ManifestIn(BaseModel):
    from_station: str
    to_station: str
    boxes: list[BoxLineIn] = Field(min_length=1)

    _v_from = field_validator("from_station")(_nonempty)
    _v_to = field_validator("to_station")(_nonempty)


class ScanIn(BaseModel):
    box_code: str
    seal_no: Optional[str] = None


class OpeningIn(BaseModel):
    scans: list[ScanIn] = Field(default_factory=list)
    note: Optional[str] = None


class SupplementIn(BaseModel):
    scans: list[ScanIn] = Field(min_length=1)
    note: Optional[str] = None


class ReturnConfirmIn(BaseModel):
    manifest_id: str
    box_code: str
    reason: str = Field(..., min_length=1, description="调度更正理由，必填")


class CrossConfirmIn(BaseModel):
    quarantine_id: int
    source_manifest_id: str = Field(
        ..., description="隔离箱实际来处：另一张在途箱单（须含该缺箱）"
    )
    reason: str = Field(..., min_length=1, description="调度更正理由，必填")


# ---------------- 响应 ----------------

class StationOut(BaseModel):
    code: str
    name: str
    created_at: str


class BoxOut(BaseModel):
    code: str
    state: BoxState
    station_code: Optional[str]
    created_at: str


class LineOut(BaseModel):
    box_code: str
    seal_no: str
    status: LineStatus
    resolved_at: Optional[str] = None


class ManifestOut(BaseModel):
    id: str
    from_station: str
    to_station: str
    status: ManifestStatus
    created_at: str
    opened_at: Optional[str] = None


class ManifestDetail(ManifestOut):
    lines: list[LineOut]
    quarantined: list["QuarantineOut"] = Field(default_factory=list)


class OpeningResult(BaseModel):
    manifest_id: str
    received: list[str]
    missing: list[str]
    extra_quarantined: list[str]
    already_available_rejected: list[str] = Field(
        description="扫描时账面仍在别处可用、按实物隔离但不冲账的箱"
    )
    note: Optional[str] = None


class SupplementResult(BaseModel):
    manifest_id: str
    received: list[str]
    manifest_status: ManifestStatus


class QuarantineOut(BaseModel):
    id: int
    box_code: str
    found_station: str
    manifest_id: str
    status: QuarantineStatus
    note: Optional[str]
    created_at: str
    released_at: Optional[str] = None
    release_reason: Optional[str] = None


class AvailabilityOut(BaseModel):
    station_code: str
    available_count: int
    boxes: list[str]


class EventOut(BaseModel):
    id: int
    event_type: str
    box_code: Optional[str]
    manifest_id: Optional[str]
    station_code: Optional[str]
    actor: str
    reason: Optional[str]
    detail: str
    created_at: str


class ActionResult(BaseModel):
    ok: bool = True
    message: str


ManifestDetail.model_rebuild()
