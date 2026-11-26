"""HTTP 路由：站点端与调度端。"""
from __future__ import annotations

from typing import Optional

from fastapi import APIRouter, Depends, Header, Request

from . import services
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
