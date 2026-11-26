"""FastAPI 应用入口。

运行：
    PYTHONPATH=. uvicorn app.main:app --reload
数据库文件由环境变量 DB_PATH 指定（默认 ./data/handover.db），
重启后所有未结差异仍在库内可继续处理。
"""
from __future__ import annotations

import os
from contextlib import asynccontextmanager

from fastapi import FastAPI, Request
from fastapi.responses import JSONResponse

from .database import Database
from .errors import AppError
from .routers import dispatch_router, station_router

DB_PATH = os.environ.get("DB_PATH", os.path.join("data", "handover.db"))


def create_app(db_path: str | None = None) -> FastAPI:
    resolved_path = db_path or DB_PATH

    @asynccontextmanager
    async def lifespan(app: FastAPI):
        app.state.db = Database(resolved_path)
        try:
            yield
        finally:
            app.state.db.close()

    app = FastAPI(
        title="周转箱交接后端",
        version="1.0.0",
        description=(
            "物流站周转箱交接、缺箱/隔离差异处理与调度更正服务。"
            "站点用 X-Station-Code 头，调度用 X-Dispatch-Token 头。"
        ),
        lifespan=lifespan,
    )

    @app.exception_handler(AppError)
    async def _app_error(_: Request, exc: AppError) -> JSONResponse:
        return JSONResponse(
            status_code=exc.status_code,
            content={"error": {"code": exc.code, "message": exc.message}},
        )

    app.include_router(station_router)
    app.include_router(dispatch_router)

    @app.get("/health", tags=["meta"])
    async def health() -> dict:
        return {"status": "ok"}

    return app


app = create_app()
