"""请求/响应模型。"""
from __future__ import annotations

from typing import Any, Literal, Optional

from pydantic import BaseModel, Field, field_validator

BoxState = Literal[
    "AVAILABLE", "IN_TRANSIT", "MISSING", "RETURNING", "LOCKED", "LENT",
    "DISABLED"
]
ManifestStatus = Literal["IN_TRANSIT", "OPENED", "CLOSED"]
LineStatus = Literal[
    "IN_TRANSIT", "RECEIVED", "MISSING", "RESOLVED_MISSING", "CROSS_RESOLVED"
]
QuarantineStatus = Literal["QUARANTINED", "RELEASED"]


def _nonempty(v: str) -> str:
    if v is None or not v.strip():
        raise ValueError("must not be empty")
    return v.strip()


# ---------------- 宽容入参提取（兼容多种命名） ----------------

def pick(d: dict[str, Any], *names: str, default: Any = None) -> Any:
    """从原始 JSON dict 里按候选字段名取第一个非 None 值。"""
    for name in names:
        if name in d and d[name] is not None:
            return d[name]
    return default


def normalize_str_list(value: Any) -> list[str]:
    """把 list / 逗号分隔字符串规整成去空白字符串列表（不去重）。"""
    if value is None:
        return []
    if isinstance(value, str):
        return [part.strip() for part in value.split(",") if part.strip()]
    if isinstance(value, (list, tuple)):
        out: list[str] = []
        for item in value:
            if isinstance(item, str):
                if item.strip():
                    out.append(item.strip())
            elif isinstance(item, dict):
                code = pick(item, "station_code", "box_code", "code",
                            "no", "id")
                if code is not None and str(code).strip():
                    out.append(str(code).strip())
            else:
                out.append(str(item))
        return out
    return [str(value)]


def extract_box_codes(payload: dict[str, Any]) -> list[str]:
    """从各种可能的扫描/箱号字段中提取箱号列表。"""
    value = pick(
        payload,
        "scans",
        "box_codes",
        "boxes",
        "codes",
        "box_list",
        "items",
        "selected_boxes",
        "selected_box_codes",
        "box_numbers",
        "ticket_boxes",
        "lock_boxes",
        "returns",
        "returned_boxes",
        "return_boxes",
        default=[],
    )
    return normalize_str_list(value)


def extract_station_codes(payload: dict[str, Any]) -> list[str]:
    value = pick(
        payload,
        "allowed_stations",
        "allowed_station_codes",
        "allow_stations",
        "available_stations",
        "station_list",
        "station_codes",
        "stations",
        "pickup_stations",
        "pickup_station_codes",
        "eligible_stations",
        "allowed_pickup_stations",
        default=[],
    )
    return normalize_str_list(value)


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


# ---------------- 维修停用工单 ----------------

class RepairDisableIn(BaseModel):
    work_order_no: str = Field(..., description="维修工单号（业务唯一）")
    box_codes: list[str] = Field(
        min_length=1, description="本次登记停用的箱号"
    )
    reason: str = Field(..., min_length=1, description="停用原因，必填")

    _v_no = field_validator("work_order_no")(_nonempty)
    _v_reason = field_validator("reason")(_nonempty)


class RepairAcceptIn(BaseModel):
    work_order_no: str
    box_code: str
    station_code: Optional[str] = Field(
        default=None, description="验收确认在站的站点；站点端以鉴权头为准"
    )
    note: Optional[str] = None

    _v_no = field_validator("work_order_no")(_nonempty)
    _v_box = field_validator("box_code")(_nonempty)


class ReservationRebookIn(BaseModel):
    reason: Optional[str] = None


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
    available_count: int = Field(
        description="在库且未被签票锁定的可用箱数（AVAILABLE）"
    )
    boxes: list[str]
    available_boxes: list[str] = Field(default_factory=list)
    # —— 借箱预约扩展（均有默认值，保持旧客户端兼容） ——
    locked_count: int = 0
    locked_boxes: list[str] = Field(default_factory=list)
    reserved_count: int = 0
    reserved_boxes: list[str] = Field(default_factory=list)
    free_boxes: list[str] = Field(default_factory=list)
    stock_count: int = 0
    total_in_stock: int = 0
    in_stock_count: int = Field(
        default=0, description="实际仍在本站的箱：可用 + 签票锁定"
    )
    max_shippable_count: int = Field(
        default=0,
        description="保证所有有效预约仍可兑现时，一次普通发运最多可移出的箱数",
    )
    shippable_boxes: list[str] = Field(default_factory=list)
    disabled_count: int = Field(
        default=0, description="维修停用、不计入可用量的箱数"
    )
    disabled_boxes: list[str] = Field(default_factory=list)
    # 同值别名，兼容不同命名
    free_count: int = 0
    shippable_count: int = 0
    max_shippable: int = 0
    max_manifest_boxes: int = 0
    ordinary_shippable_count: int = 0
    max_ordinary_shipping: int = 0
    ship_available_count: int = 0
    max_shippable_boxes: int = 0
    shippable_box_count: int = 0
    shippable_quantity: int = 0
    available_to_ship: int = 0
    manifest_capacity: int = 0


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
    reservation_id: Optional[str] = None
    ticket_id: Optional[str] = None
    work_order_id: Optional[str] = None


class ActionResult(BaseModel):
    ok: bool = True
    message: str


ManifestDetail.model_rebuild()
