from __future__ import annotations

from contextlib import asynccontextmanager
from pathlib import Path
from typing import AsyncIterator

from fastapi import FastAPI
from fastapi.middleware.cors import CORSMiddleware
from fastapi.responses import FileResponse
from fastapi.staticfiles import StaticFiles

from app.config import Settings, get_settings
from app.database import init_db
from app.routers import connection, jobs
from app.schemas import HealthResponse
from app.services.job_manager import JobManager
from app.services.ssh_client import (
    BaseSSHBackend,
    ConnectionStore,
    MockSSHBackend,
    ParamikoSSHBackend,
)


def create_app(settings: Settings | None = None) -> FastAPI:
    cfg = settings or get_settings()

    ssh_backend: BaseSSHBackend = (
        MockSSHBackend(cfg) if cfg.mock_mode else ParamikoSSHBackend(cfg)
    )
    connection_store = ConnectionStore(cfg)
    job_manager = JobManager(cfg, connection_store, ssh_backend)

    @asynccontextmanager
    async def lifespan(app: FastAPI) -> AsyncIterator[None]:
        init_db(cfg.db_path)
        app.state.settings = cfg
        app.state.ssh_backend = ssh_backend
        app.state.connection_store = connection_store
        app.state.job_manager = job_manager
        yield

    app = FastAPI(
        title="DB2 Restore Local API",
        version="0.3.0",
        description=(
            "Backend local em FastAPI para upload SFTP de backups IBM DB2 (.001) "
            "e execucao remota do script_restore.sh via SSH com streaming de logs (SSE)."
        ),
        lifespan=lifespan,
    )

    app.state.settings = cfg
    app.state.ssh_backend = ssh_backend
    app.state.connection_store = connection_store
    app.state.job_manager = job_manager

    app.add_middleware(
        CORSMiddleware,
        allow_origins=cfg.cors_origins_list,
        allow_credentials=True,
        allow_methods=["GET", "POST", "PUT", "DELETE", "OPTIONS"],
        allow_headers=["Content-Type", "X-Filename"],
    )

    @app.get("/api/health", response_model=HealthResponse, tags=["system"])
    def health() -> HealthResponse:
        return HealthResponse(
            status="ok",
            environment=cfg.env,
            mock_mode=cfg.mock_mode,
        )

    app.include_router(connection.router)
    app.include_router(jobs.router)

    # Modo empacotado: se existir build estatico do frontend (frontend/dist), serve na raiz
    dist_dir = Path(cfg.frontend_dist_dir)
    if not dist_dir.is_absolute():
        dist_dir = (Path(__file__).resolve().parent.parent / dist_dir).resolve()

    index_html = dist_dir / "index.html"
    if index_html.is_file():
        assets_dir = dist_dir / "assets"
        if assets_dir.is_dir():
            app.mount("/assets", StaticFiles(directory=assets_dir), name="assets")

        @app.get("/{full_path:path}", include_in_schema=False)
        def serve_spa(full_path: str) -> FileResponse:
            candidate = (dist_dir / full_path).resolve()
            if full_path and candidate.is_file() and candidate.is_relative_to(dist_dir):
                return FileResponse(candidate)
            return FileResponse(index_html)

    return app


app = create_app()
