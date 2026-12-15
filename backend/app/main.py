from __future__ import annotations

from contextlib import asynccontextmanager
from typing import AsyncIterator

from fastapi import FastAPI
from fastapi.middleware.cors import CORSMiddleware

from app.config import Settings, get_settings
from app.database import init_db
from app.routers import auth, system, tus
from app.schemas import HealthResponse
from app.security import ensure_bootstrap_admin


def create_app(settings: Settings | None = None) -> FastAPI:
    cfg = settings or get_settings()

    @asynccontextmanager
    async def lifespan(app: FastAPI) -> AsyncIterator[None]:
        init_db(cfg.db_path)
        ensure_bootstrap_admin(cfg)
        app.state.settings = cfg
        yield

    app = FastAPI(
        title="DB2 Restore Automation API",
        version="0.2.0",
        description="Backend seguro em FastAPI para upload resumivel (tus), execucao de restore IBM DB2 e streaming de logs (SSE).",
        lifespan=lifespan,
    )

    app.state.settings = cfg

    app.add_middleware(
        CORSMiddleware,
        allow_origins=cfg.cors_origins_list,
        allow_credentials=True,
        allow_methods=["GET", "POST", "PUT", "PATCH", "DELETE", "OPTIONS", "HEAD"],
        allow_headers=[
            "Authorization",
            "Content-Type",
            "Tus-Resumable",
            "Upload-Length",
            "Upload-Offset",
            "Upload-Metadata",
        ],
        expose_headers=[
            "Location",
            "Tus-Resumable",
            "Tus-Version",
            "Tus-Extension",
            "Tus-Max-Size",
            "Upload-Offset",
            "Upload-Length",
        ],
    )

    @app.get("/api/health", response_model=HealthResponse, tags=["system"])
    def health() -> HealthResponse:
        return HealthResponse(
            status="ok",
            environment=cfg.env,
            mock_mode=cfg.mock_mode,
        )

    app.include_router(auth.router)
    app.include_router(system.router)
    app.include_router(tus.router)

    return app


app = create_app()
