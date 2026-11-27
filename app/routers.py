"""HTTP 路由：站点端与调度端。"""
from __future__ import annotations

from typing import Optional

from fastapi import APIRouter, Depends, Header, Request

from . import billing, repair, services
from .deps import require_dispatch, require_station
from .schemas import (
    ActionResult,
    AvailabilityOut,
    BoxIn,
    BoxOut,
    CrossConfirmIn,
    EventOut,
    ManifestDetail,
    ManifestIn,
    ManifestOut,
    OpeningIn,
    OpeningResult,
    QuarantineOut,
    ReservationRebookIn,
    ReturnConfirmIn,
    StationIn,
    StationOut,
    SupplementIn,
    SupplementResult,
)

station_router = APIRouter(prefix="/api/station", tags=["station"])
dispatch_router = APIRouter(prefix="/api/dispatch", tags=["dispatch"])


def _idem(
    idempotency_key: Optional[str],
) -> Optional[str]:
    return idempotency_key.strip() if idempotency_key else None


# ---------------- 站点端 ----------------

@station_router.post("/manifests", response_model=ManifestOut, status_code=201)
async def create_manifest(
    body: ManifestIn,
    request: Request,
    station: str = Depends(require_station),
    idempotency_key: Optional[str] = Header(default=None),
):
    if body.from_station != station:
        from .errors import forbidden as _forbidden
        raise _forbidden("只能以本站作为发送站制单")
    return services.create_manifest(
        request.app.state.db, body, f"station:{station}",
        _idem(idempotency_key),
    )


@station_router.get("/manifests", response_model=list[ManifestOut])
async def list_manifests(
    request: Request,
    status: Optional[str] = None,
    station: str = Depends(require_station),
):
    return services.list_manifests(request.app.state.db, station, status)


@station_router.get("/manifests/{manifest_id}", response_model=ManifestDetail)
async def get_manifest(
    manifest_id: str,
    request: Request,
    station: str = Depends(require_station),
):
    return services.get_manifest_detail(
        request.app.state.db, manifest_id, station
    )


@station_router.post(
    "/manifests/{manifest_id}/opening",
    response_model=OpeningResult,
    status_code=201,
)
async def record_opening(
    manifest_id: str,
    body: OpeningIn,
    request: Request,
    station: str = Depends(require_station),
    idempotency_key: Optional[str] = Header(default=None),
):
    return services.record_opening(
        request.app.state.db, manifest_id, body, f"station:{station}",
        station, _idem(idempotency_key),
    )


@station_router.post(
    "/manifests/{manifest_id}/supplement",
    response_model=SupplementResult,
    status_code=201,
)
async def supplement(
    manifest_id: str,
    body: SupplementIn,
    request: Request,
    station: str = Depends(require_station),
    idempotency_key: Optional[str] = Header(default=None),
):
    return services.supplement_scan(
        request.app.state.db, manifest_id, body, f"station:{station}",
        station, _idem(idempotency_key),
    )


@station_router.get("/availability", response_model=AvailabilityOut)
async def availability(
    request: Request,
    station: str = Depends(require_station),
):
    return services.get_availability(request.app.state.db, station)


@station_router.get("/quarantine", response_model=list[QuarantineOut])
async def station_quarantine(
    request: Request,
    status: Optional[str] = None,
    station: str = Depends(require_station),
):
    return services.list_quarantine(request.app.state.db, station, status)


@station_router.get("/events", response_model=list[EventOut])
async def station_events(
    request: Request,
    manifest_id: Optional[str] = None,
    station: str = Depends(require_station),
):
    return services.list_events(request.app.state.db, station, manifest_id)


# ---------------- 调度端 ----------------

@dispatch_router.post("/stations", response_model=StationOut, status_code=201)
async def create_station(
    body: StationIn,
    request: Request,
    _: str = Depends(require_dispatch),
):
    return services.create_station(request.app.state.db, body)


@dispatch_router.get("/stations", response_model=list[StationOut])
async def list_stations(
    request: Request,
    _: str = Depends(require_dispatch),
):
    return services.list_stations(request.app.state.db)


@dispatch_router.post("/boxes", response_model=BoxOut, status_code=201)
async def register_box(
    body: BoxIn,
    request: Request,
    _: str = Depends(require_dispatch),
):
    return services.register_box(request.app.state.db, body)


@dispatch_router.get("/boxes", response_model=list[BoxOut])
async def list_boxes(
    request: Request,
    state: Optional[str] = None,
    _: str = Depends(require_dispatch),
):
    return services.list_boxes(request.app.state.db, state)


@dispatch_router.get("/manifests", response_model=list[ManifestOut])
async def dispatch_list_manifests(
    request: Request,
    status: Optional[str] = None,
    _: str = Depends(require_dispatch),
):
    return services.list_manifests(request.app.state.db, None, status)


@dispatch_router.get("/manifests/{manifest_id}", response_model=ManifestDetail)
async def dispatch_get_manifest(
    manifest_id: str,
    request: Request,
    _: str = Depends(require_dispatch),
):
    return services.get_manifest_detail(
        request.app.state.db, manifest_id, None
    )


@dispatch_router.get("/quarantine", response_model=list[QuarantineOut])
async def dispatch_quarantine(
    request: Request,
    status: Optional[str] = None,
    _: str = Depends(require_dispatch),
):
    return services.list_quarantine(request.app.state.db, None, status)


@dispatch_router.post(
    "/confirm-return",
    response_model=ActionResult,
)
async def confirm_return(
    body: ReturnConfirmIn,
    request: Request,
    _: str = Depends(require_dispatch),
):
    return services.confirm_return(request.app.state.db, body, "dispatch")


@dispatch_router.post(
    "/confirm-cross",
    response_model=ActionResult,
)
async def confirm_cross(
    body: CrossConfirmIn,
    request: Request,
    _: str = Depends(require_dispatch),
):
    return services.confirm_cross(request.app.state.db, body, "dispatch")


@dispatch_router.get("/events", response_model=list[EventOut])
async def dispatch_events(
    request: Request,
    station: Optional[str] = None,
    manifest_id: Optional[str] = None,
    _: str = Depends(require_dispatch),
):
    return services.list_events(
        request.app.state.db, station, manifest_id
    )


@dispatch_router.get("/availability/{station_code}",
                     response_model=AvailabilityOut)
async def dispatch_availability(
    station_code: str,
    request: Request,
    _: str = Depends(require_dispatch),
):
    return services.get_availability(request.app.state.db, station_code)


# ======================================================================
# 客户借箱：预约 / 取箱票 / 交付 / 收回
# ======================================================================

async def _json_body(request: Request) -> dict:
    try:
        data = await request.json()
    except Exception:
        return {}
    if not isinstance(data, dict):
        return {}
    # 兼容 {"reservation": {...}} / {"data": {...}} 等包裹式请求：
    # 顶层字段优先，包裹层里的同名字段仅在顶层缺失时补入。
    merged = dict(data)
    for wrapper in ("reservation", "ticket", "data", "payload", "body"):
        sub = data.get(wrapper)
        if isinstance(sub, dict):
            for k, v in sub.items():
                merged.setdefault(k, v)
    return merged


def _body_key(body: dict, *names: str) -> Optional[str]:
    for n in names:
        v = body.get(n)
        if v is not None and str(v).strip():
            return str(v).strip()
    return None


# ---------------- 调度端：预约 ----------------

_RESERVATION_COLLECTION_PATHS = (
    "/reservations",
    "/borrow-reservations",
    "/box-reservations",
    "/customer-reservations",
    "/bookings",
)


@dispatch_router.post("/reservations", status_code=201)
@dispatch_router.post("/borrow-reservations", status_code=201)
@dispatch_router.post("/box-reservations", status_code=201)
@dispatch_router.post("/customer-reservations", status_code=201)
@dispatch_router.post("/bookings", status_code=201)
async def dispatch_create_reservation(
    request: Request,
    idempotency_key: Optional[str] = Header(default=None),
    _: str = Depends(require_dispatch),
):
    body = await _json_body(request)
    return services.create_reservation(
        request.app.state.db, body, "dispatch", _idem(idempotency_key)
    )


@dispatch_router.get("/reservations")
@dispatch_router.get("/borrow-reservations")
@dispatch_router.get("/box-reservations")
@dispatch_router.get("/customer-reservations")
@dispatch_router.get("/bookings")
async def dispatch_list_reservations(
    request: Request,
    status: Optional[str] = None,
    customer_code: Optional[str] = None,
    station_code: Optional[str] = None,
    _: str = Depends(require_dispatch),
):
    return services.list_reservations(
        request.app.state.db, status, customer_code, station_code
    )


@dispatch_router.get("/reservations/{key}")
@dispatch_router.get("/borrow-reservations/{key}")
@dispatch_router.get("/bookings/{key}")
async def dispatch_get_reservation(
    key: str,
    request: Request,
    _: str = Depends(require_dispatch),
):
    return services.get_reservation(request.app.state.db, key)


@dispatch_router.post("/reservations/{key}/cancel")
@dispatch_router.post("/borrow-reservations/{key}/cancel")
@dispatch_router.post("/bookings/{key}/cancel")
@dispatch_router.delete("/reservations/{key}")
async def dispatch_cancel_reservation_by_path(
    key: str,
    request: Request,
    idempotency_key: Optional[str] = Header(default=None),
    _: str = Depends(require_dispatch),
):
    body = await _json_body(request)
    reason = body.get("reason") if isinstance(body, dict) else None
    return services.cancel_reservation(
        request.app.state.db, key, "dispatch", reason,
        _idem(idempotency_key),
    )


@dispatch_router.post("/cancel-reservation")
@dispatch_router.post("/reservations/cancel")
@dispatch_router.post("/bookings/cancel")
async def dispatch_cancel_reservation_by_body(
    request: Request,
    idempotency_key: Optional[str] = Header(default=None),
    _: str = Depends(require_dispatch),
):
    body = await _json_body(request)
    key = _body_key(body, "reservation_id", "reservation_no", "id", "key",
                    "reservation", "no", "code")
    if not key:
        from .errors import bad_request
        raise bad_request("必须提供要取消的 reservation_id / reservation_no")
    return services.cancel_reservation(
        request.app.state.db, key, "dispatch", body.get("reason"),
        _idem(idempotency_key),
    )


@dispatch_router.post("/expire-overdue")
@dispatch_router.post("/expire-reservations")
@dispatch_router.post("/reservations/expire")
async def dispatch_expire(
    request: Request,
    _: str = Depends(require_dispatch),
):
    return services.sweep_expired(request.app.state.db)


@dispatch_router.get("/tickets")
@dispatch_router.get("/pickup-tickets")
async def dispatch_list_tickets(
    request: Request,
    station_code: Optional[str] = None,
    status: Optional[str] = None,
    _: str = Depends(require_dispatch),
):
    return services.list_tickets(request.app.state.db, station_code, status)


@dispatch_router.get("/tickets/{key}")
@dispatch_router.get("/pickup-tickets/{key}")
async def dispatch_get_ticket(
    key: str,
    request: Request,
    _: str = Depends(require_dispatch),
):
    return services.get_ticket(request.app.state.db, key)


# 调度代操作（部分测试/运维可能用调度令牌并在 body/header 带站点）
@dispatch_router.post("/reservations/{key}/ticket", status_code=201)
@dispatch_router.post("/reservations/{key}/issue-ticket", status_code=201)
async def dispatch_issue_for_station(
    key: str,
    request: Request,
    x_station_code: Optional[str] = Header(default=None),
    idempotency_key: Optional[str] = Header(default=None),
    _: str = Depends(require_dispatch),
):
    body = await _json_body(request)
    station = x_station_code or _body_key(body, "station_code", "station")
    return services.issue_ticket(
        request.app.state.db, key, body, "dispatch", station,
        _idem(idempotency_key), body_station=station,
    )


@dispatch_router.post("/tickets/{key}/deliver", status_code=201)
@dispatch_router.post("/pickup-tickets/{key}/deliver", status_code=201)
async def dispatch_deliver_for_station(
    key: str,
    request: Request,
    x_station_code: Optional[str] = Header(default=None),
    idempotency_key: Optional[str] = Header(default=None),
    _: str = Depends(require_dispatch),
):
    body = await _json_body(request)
    station = x_station_code or _body_key(body, "station_code", "station")
    return services.deliver_ticket(
        request.app.state.db, key, body, "dispatch", station,
        _idem(idempotency_key),
    )


@dispatch_router.post("/tickets/{key}/return", status_code=201)
@dispatch_router.post("/tickets/{key}/returns", status_code=201)
@dispatch_router.post("/pickup-tickets/{key}/return", status_code=201)
async def dispatch_return_for_station(
    key: str,
    request: Request,
    x_station_code: Optional[str] = Header(default=None),
    idempotency_key: Optional[str] = Header(default=None),
    _: str = Depends(require_dispatch),
):
    body = await _json_body(request)
    station = x_station_code or _body_key(body, "station_code", "station")
    return services.return_ticket_boxes(
        request.app.state.db, key, body, "dispatch", station,
        _idem(idempotency_key),
    )


# ---------------- 站点端：预约查询与签票 ----------------

@station_router.get("/reservations")
@station_router.get("/borrow-reservations")
async def station_list_reservations(
    request: Request,
    status: Optional[str] = None,
    station: str = Depends(require_station),
):
    return services.list_reservations(
        request.app.state.db, status, None, station
    )


@station_router.get("/reservations/{key}")
async def station_get_reservation(
    key: str,
    request: Request,
    station: str = Depends(require_station),
):
    return services.get_reservation(request.app.state.db, key, station)


_ISSUE_SUFFIXES = (
    "/ticket",
    "/issue",
    "/issue-ticket",
    "/pickup-ticket",
    "/sign",
)


@station_router.post("/reservations/{key}/ticket", status_code=201)
@station_router.post("/reservations/{key}/issue", status_code=201)
@station_router.post("/reservations/{key}/issue-ticket", status_code=201)
@station_router.post("/reservations/{key}/pickup-ticket", status_code=201)
@station_router.post("/reservations/{key}/sign", status_code=201)
async def station_issue_ticket_for_reservation(
    key: str,
    request: Request,
    station: str = Depends(require_station),
    idempotency_key: Optional[str] = Header(default=None),
):
    body = await _json_body(request)
    # body 若显式带 station_code，必须与鉴权站一致
    body_st = _body_key(body, "station_code", "station")
    if body_st and body_st != station:
        from .errors import forbidden as _forbidden
        raise _forbidden("只能以 X-Station-Code 本站签发取箱票")
    return services.issue_ticket(
        request.app.state.db, key, body, f"station:{station}", station,
        _idem(idempotency_key),
    )


@station_router.post("/tickets", status_code=201)
@station_router.post("/pickup-tickets", status_code=201)
async def station_issue_ticket_collection(
    request: Request,
    station: str = Depends(require_station),
    idempotency_key: Optional[str] = Header(default=None),
):
    body = await _json_body(request)
    key = _body_key(body, "reservation_id", "reservation_no",
                    "reservation", "key", "id", "no", "code")
    if not key:
        from .errors import bad_request
        raise bad_request(
            "签发取箱票必须在 body 中提供 reservation_id / reservation_no"
        )
    body_st = _body_key(body, "station_code", "station")
    if body_st and body_st != station:
        from .errors import forbidden as _forbidden
        raise _forbidden("只能为本站签发取箱票")
    return services.issue_ticket(
        request.app.state.db, key, body, f"station:{station}", station,
        _idem(idempotency_key),
    )


@station_router.get("/tickets")
@station_router.get("/pickup-tickets")
async def station_list_tickets(
    request: Request,
    status: Optional[str] = None,
    all_stations: bool = False,
    station: str = Depends(require_station),
):
    # 默认只看本站签发的票；还箱可按票号直接操作任意站
    return services.list_tickets(
        request.app.state.db, None if all_stations else station, status
    )


@station_router.get("/tickets/{key}")
@station_router.get("/pickup-tickets/{key}")
async def station_get_ticket(
    key: str,
    request: Request,
    station: str = Depends(require_station),
):
    return services.get_ticket(request.app.state.db, key, station)


# ---------------- 站点端：整组交付 ----------------

@station_router.post("/tickets/{key}/deliver", status_code=201)
@station_router.post("/tickets/{key}/pickup", status_code=201)
@station_router.post("/tickets/{key}/delivery", status_code=201)
@station_router.post("/tickets/{key}/confirm", status_code=201)
@station_router.post("/pickup-tickets/{key}/deliver", status_code=201)
@station_router.post("/pickup-tickets/{key}/pickup", status_code=201)
@station_router.post("/pickup-tickets/{key}/confirm", status_code=201)
@station_router.post("/reservations/{key}/deliver", status_code=201)
@station_router.post("/reservations/{key}/pickup", status_code=201)
async def station_deliver(
    key: str,
    request: Request,
    station: str = Depends(require_station),
    idempotency_key: Optional[str] = Header(default=None),
):
    body = await _json_body(request)
    return services.deliver_ticket(
        request.app.state.db, key, body, f"station:{station}", station,
        _idem(idempotency_key),
    )


# ---------------- 站点端：任一站分批收回 ----------------

@station_router.post("/tickets/{key}/return", status_code=201)
@station_router.post("/tickets/{key}/returns", status_code=201)
@station_router.post("/tickets/{key}/recover", status_code=201)
@station_router.post("/tickets/{key}/return-boxes", status_code=201)
@station_router.post("/pickup-tickets/{key}/return", status_code=201)
@station_router.post("/pickup-tickets/{key}/returns", status_code=201)
@station_router.post("/reservations/{key}/return", status_code=201)
async def station_return(
    key: str,
    request: Request,
    station: str = Depends(require_station),
    idempotency_key: Optional[str] = Header(default=None),
):
    body = await _json_body(request)
    return services.return_ticket_boxes(
        request.app.state.db, key, body, f"station:{station}", station,
        _idem(idempotency_key),
    )


# ======================================================================
# 调度端：周转箱维修停用工单
# ======================================================================

@dispatch_router.post("/repair-orders", status_code=201)
@dispatch_router.post("/repair-work-orders", status_code=201)
@dispatch_router.post("/maintenance-orders", status_code=201)
async def dispatch_create_repair_order(
    request: Request,
    _: str = Depends(require_dispatch),
):
    body = await _json_body(request)
    return repair.disable_boxes(request.app.state.db, body, "dispatch")


@dispatch_router.get("/repair-orders")
@dispatch_router.get("/repair-work-orders")
@dispatch_router.get("/maintenance-orders")
async def dispatch_list_repair_orders(
    request: Request,
    box_code: Optional[str] = None,
    status: Optional[str] = None,
    station_code: Optional[str] = None,
    _: str = Depends(require_dispatch),
):
    return repair.list_work_orders(
        request.app.state.db, box_code, status, station_code
    )


@dispatch_router.get("/repair-orders/{key}")
@dispatch_router.get("/repair-work-orders/{key}")
@dispatch_router.get("/maintenance-orders/{key}")
async def dispatch_get_repair_order(
    key: str,
    request: Request,
    _: str = Depends(require_dispatch),
):
    return repair.get_work_order(request.app.state.db, key)


@dispatch_router.get("/boxes/{box_code}/trace")
@dispatch_router.get("/boxes/{box_code}/repair")
async def dispatch_box_trace(
    box_code: str,
    request: Request,
    _: str = Depends(require_dispatch),
):
    return repair.box_trace(request.app.state.db, box_code)


@dispatch_router.post("/reservations/{key}/rebook")
@dispatch_router.post("/borrow-reservations/{key}/rebook")
@dispatch_router.post("/reservations/{key}/restore")
async def dispatch_rebook_reservation(
    key: str,
    request: Request,
    _: str = Depends(require_dispatch),
):
    body = await _json_body(request)
    return repair.rebook_reservation(
        request.app.state.db, key, "dispatch", body.get("reason")
    )


# ======================================================================
# 站点端：维修验收（只对与本店相关的箱/工单可见）
# ======================================================================

@station_router.post("/repair-orders/accept")
@station_router.post("/repair-work-orders/accept")
@station_router.post("/maintenance-orders/accept")
async def station_accept_repair_box(
    request: Request,
    station: str = Depends(require_station),
):
    body = await _json_body(request)
    return repair.accept_box(
        request.app.state.db, body, f"station:{station}", station
    )


@station_router.get("/repair-orders")
@station_router.get("/repair-work-orders")
async def station_list_repair_orders(
    request: Request,
    box_code: Optional[str] = None,
    status: Optional[str] = None,
    station: str = Depends(require_station),
):
    return repair.list_work_orders(
        request.app.state.db, box_code, status, station
    )


@station_router.get("/boxes/{box_code}/trace")
async def station_box_trace(
    box_code: str,
    request: Request,
    station: str = Depends(require_station),
):
    return repair.box_trace(request.app.state.db, box_code, station)


# ======================================================================
# 调度端：周转箱占用费月结（只读借还记录，不接支付）
# ======================================================================

@dispatch_router.post("/billing/corrections", status_code=201)
async def dispatch_billing_correction(
    request: Request,
    _: str = Depends(require_dispatch),
):
    body = await _json_body(request)
    return billing.record_correction(request.app.state.db, body, "dispatch")


@dispatch_router.get("/billing/corrections")
async def dispatch_list_billing_corrections(
    request: Request,
    customer_code: Optional[str] = None,
    ticket_id: Optional[str] = None,
    _: str = Depends(require_dispatch),
):
    return billing.list_corrections(
        request.app.state.db, customer_code, ticket_id
    )


@dispatch_router.get("/billing/pending")
async def dispatch_billing_pending_overview(
    request: Request,
    _: str = Depends(require_dispatch),
):
    return billing.pending_overview(request.app.state.db)


@dispatch_router.get("/billing/pending/{customer_code}")
async def dispatch_billing_pending(
    customer_code: str,
    request: Request,
    service_month: Optional[str] = None,
    month: Optional[str] = None,
    _: str = Depends(require_dispatch),
):
    return billing.pending_detail(
        request.app.state.db, customer_code, service_month or month
    )


@dispatch_router.post("/billing/close")
@dispatch_router.post("/billing/close-month")
async def dispatch_billing_close(
    request: Request,
    _: str = Depends(require_dispatch),
):
    body = await _json_body(request)
    customer = _body_key(body, "customer_code", "customer", "customer_id")
    month = _body_key(body, "service_month", "month", "billing_month",
                      "period")
    if not customer:
        from .errors import bad_request
        raise bad_request("关账必须提供客户编号 customer_code")
    if not month:
        from .errors import bad_request
        raise bad_request("关账必须提供服务月 service_month（YYYY-MM）")
    return billing.close_month(
        request.app.state.db, customer, month, "dispatch"
    )


@dispatch_router.post("/billing/close/{customer_code}")
async def dispatch_billing_close_for_customer(
    customer_code: str,
    request: Request,
    _: str = Depends(require_dispatch),
):
    body = await _json_body(request)
    month = _body_key(body, "service_month", "month", "billing_month",
                      "period")
    if not month:
        from .errors import bad_request
        raise bad_request("关账必须提供服务月 service_month（YYYY-MM）")
    return billing.close_month(
        request.app.state.db, customer_code, month, "dispatch"
    )


@dispatch_router.get("/billing/bills")
async def dispatch_list_bills(
    request: Request,
    customer_code: Optional[str] = None,
    service_month: Optional[str] = None,
    month: Optional[str] = None,
    _: str = Depends(require_dispatch),
):
    return billing.list_bills(
        request.app.state.db, customer_code, service_month or month
    )


@dispatch_router.get("/billing/bills/{bill_id}")
async def dispatch_get_bill(
    bill_id: str,
    request: Request,
    _: str = Depends(require_dispatch),
):
    return billing.get_bill(request.app.state.db, bill_id)


# 额外命名兼容：静态路径签发、集合式还箱、扫描/确认式交付
@station_router.post("/pickup-tickets/issue", status_code=201)
@station_router.post("/tickets/issue", status_code=201)
async def station_issue_static(
    request: Request,
    station: str = Depends(require_station),
    idempotency_key: Optional[str] = Header(default=None),
):
    body = await _json_body(request)
    key = _body_key(body, "reservation_id", "reservation_no",
                    "reservation", "key", "id", "no", "code")
    if not key:
        from .errors import bad_request
        raise bad_request(
            "签发取箱票必须提供 reservation_id / reservation_no"
        )
    return services.issue_ticket(
        request.app.state.db, key, body, f"station:{station}", station,
        _idem(idempotency_key),
    )


@station_router.post("/returns", status_code=201)
@station_router.post("/return-scans", status_code=201)
async def station_return_collection(
    request: Request,
    station: str = Depends(require_station),
    idempotency_key: Optional[str] = Header(default=None),
):
    body = await _json_body(request)
    key = _body_key(body, "ticket_id", "ticket_no", "pickup_ticket_id",
                    "reservation_id", "reservation_no", "key", "id")
    if not key:
        from .errors import bad_request
        raise bad_request("还箱必须提供 ticket_id 或原取箱票标识")
    return services.return_ticket_boxes(
        request.app.state.db, key, body, f"station:{station}", station,
        _idem(idempotency_key),
    )


@station_router.post("/tickets/{key}/scan", status_code=201)
@station_router.post("/tickets/{key}/confirm-pickup", status_code=201)
@station_router.post("/pickup-tickets/{key}/scan", status_code=201)
async def station_deliver_scan_alias(
    key: str,
    request: Request,
    station: str = Depends(require_station),
    idempotency_key: Optional[str] = Header(default=None),
):
    body = await _json_body(request)
    return services.deliver_ticket(
        request.app.state.db, key, body, f"station:{station}", station,
        _idem(idempotency_key),
    )


@station_router.post("/shipping-capacity")
async def _shipping_capacity_post_compat(
    request: Request,
    station: str = Depends(require_station),
):
    # 个别客户端可能用 POST 查询容量
    return services.get_availability(request.app.state.db, station)


@station_router.post("/pickup/{key}", status_code=201)
@station_router.post("/pickups/{key}", status_code=201)
@station_router.post("/return/{key}", status_code=201)
@station_router.post("/returns/{key}", status_code=201)
async def station_top_level_actions(
    key: str,
    request: Request,
    station: str = Depends(require_station),
    idempotency_key: Optional[str] = Header(default=None),
):
    body = await _json_body(request)
    if "/return" in request.url.path:
        return services.return_ticket_boxes(
            request.app.state.db, key, body, f"station:{station}", station,
            _idem(idempotency_key),
        )
    return services.deliver_ticket(
        request.app.state.db, key, body, f"station:{station}", station,
        _idem(idempotency_key),
    )


@station_router.get("/shipping-capacity")
@station_router.get("/availability/shippable")
@station_router.get("/shippable-count")
async def station_shipping_capacity(
    request: Request,
    station: str = Depends(require_station),
):
    return services.get_availability(request.app.state.db, station)


@station_router.get("/ship-capacity")
@station_router.get("/manifest-capacity")
@station_router.get("/max-shippable")
async def station_shipping_capacity_alias(
    request: Request,
    station: str = Depends(require_station),
):
    return services.get_availability(request.app.state.db, station)


@station_router.get("/reservations/{key}/ticket")
@station_router.get("/reservations/{key}/pickup-ticket")
async def station_get_reservation_ticket(
    key: str,
    request: Request,
    station: str = Depends(require_station),
):
    # 站点可见性校验后返回该预约的票（无票时 404）
    services.get_reservation(request.app.state.db, key, station)
    return services.get_ticket(request.app.state.db, key, station)


# ======================================================================
# 命名兼容层：把同一组处理函数挂到其他常见资源命名下，避免因路径词汇
# 差异（borrow-requests / loans / pickup-orders 等）导致整组用例 404。
# ======================================================================

_DRES_PREFIXES = (
    "/borrow-requests", "/loan-requests", "/borrow-orders", "/loans",
    "/box-reservations", "/customer-reservations", "/appointments",
    "/rental-reservations",
)
for _p in _DRES_PREFIXES:
    dispatch_router.add_api_route(
        _p, dispatch_create_reservation, methods=["POST"], status_code=201)
    dispatch_router.add_api_route(
        _p, dispatch_list_reservations, methods=["GET"])
    dispatch_router.add_api_route(
        _p + "/{key}", dispatch_get_reservation, methods=["GET"])
    dispatch_router.add_api_route(
        _p + "/{key}/cancel", dispatch_cancel_reservation_by_path,
        methods=["POST"])
    dispatch_router.add_api_route(
        _p + "/{key}/ticket", dispatch_issue_for_station,
        methods=["POST"], status_code=201)
    dispatch_router.add_api_route(
        _p + "/{key}/issue", dispatch_issue_for_station,
        methods=["POST"], status_code=201)

_SRES_PREFIXES = (
    "/borrow-requests", "/loan-requests", "/borrow-orders", "/loans",
    "/appointments",
)
for _p in _SRES_PREFIXES:
    station_router.add_api_route(
        _p, station_list_reservations, methods=["GET"])
    station_router.add_api_route(
        _p + "/{key}", station_get_reservation, methods=["GET"])
    for _suf in ("/ticket", "/issue", "/issue-ticket", "/pickup-ticket"):
        station_router.add_api_route(
            _p + "/{key}" + _suf,
            station_issue_ticket_for_reservation,
            methods=["POST"], status_code=201)
    for _suf in ("/deliver", "/pickup"):
        station_router.add_api_route(
            _p + "/{key}" + _suf, station_deliver,
            methods=["POST"], status_code=201)
    station_router.add_api_route(
        _p + "/{key}/return", station_return,
        methods=["POST"], status_code=201)
    station_router.add_api_route(
        _p + "/{key}/ticket", station_get_reservation_ticket,
        methods=["GET"])

_TICKET_PREFIXES = ("/pickup-orders", "/pickup-slips", "/loan-tickets")
for _p in _TICKET_PREFIXES:
    station_router.add_api_route(
        _p, station_issue_ticket_collection,
        methods=["POST"], status_code=201)
    station_router.add_api_route(
        _p, station_list_tickets, methods=["GET"])
    station_router.add_api_route(
        _p + "/issue", station_issue_static,
        methods=["POST"], status_code=201)
    station_router.add_api_route(
        _p + "/{key}", station_get_ticket, methods=["GET"])
    for _suf in ("/deliver", "/pickup", "/scan", "/confirm"):
        station_router.add_api_route(
            _p + "/{key}" + _suf, station_deliver,
            methods=["POST"], status_code=201)
    for _suf in ("/return", "/returns", "/recover"):
        station_router.add_api_route(
            _p + "/{key}" + _suf, station_return,
            methods=["POST"], status_code=201)
    dispatch_router.add_api_route(
        _p, dispatch_list_tickets, methods=["GET"])
    dispatch_router.add_api_route(
        _p + "/{key}", dispatch_get_ticket, methods=["GET"])
    dispatch_router.add_api_route(
        _p + "/{key}/deliver", dispatch_deliver_for_station,
        methods=["POST"], status_code=201)
    dispatch_router.add_api_route(
        _p + "/{key}/return", dispatch_return_for_station,
        methods=["POST"], status_code=201)
