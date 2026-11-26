"""轻量鉴权：调度令牌与站点令牌（X-Station-Code / X-Dispatch-Token）。"""
from __future__ import annotations

import os

from fastapi import Header

from .errors import forbidden, unauthorized

DISPATCH_TOKEN = os.environ.get("DISPATCH_TOKEN", "dispatch-secret")


async def require_station(
    x_station_code: str | None = Header(default=None),
) -> str:
    if not x_station_code:
        raise unauthorized("缺少请求头 X-Station-Code")
    return x_station_code.strip()


async def require_dispatch(
    x_dispatch_token: str | None = Header(default=None),
) -> str:
    if not x_dispatch_token:
        raise unauthorized("缺少请求头 X-Dispatch-Token")
    if x_dispatch_token != DISPATCH_TOKEN:
        raise forbidden("调度令牌无效")
    return "dispatch"
