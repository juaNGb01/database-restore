from __future__ import annotations

from fastapi import APIRouter, HTTPException, Query, Request, status

from app.schemas import (
    ConnectionConfigPublic,
    ConnectionConfigUpdate,
    ConnectionTestResponse,
    DB_NAME_PATTERN,
    DbCheckResponse,
    SystemDiskResponse,
)
from app.services.ssh_client import BaseSSHBackend, ConnectionStore, SSHOperationError

router = APIRouter(tags=["connection"])


def _get_store(request: Request) -> ConnectionStore:
    return request.app.state.connection_store


def _get_ssh(request: Request) -> BaseSSHBackend:
    return request.app.state.ssh_backend


@router.get("/api/connection", response_model=ConnectionConfigPublic)
def get_connection_config(request: Request) -> ConnectionConfigPublic:
    return _get_store(request).get_public()


@router.put("/api/connection", response_model=ConnectionConfigPublic)
def update_connection_config(
    body: ConnectionConfigUpdate,
    request: Request,
) -> ConnectionConfigPublic:
    return _get_store(request).update_profile(body)


@router.post("/api/connection/test", response_model=ConnectionTestResponse)
def test_connection(request: Request) -> ConnectionTestResponse:
    store = _get_store(request)
    ssh = _get_ssh(request)
    profile = store.get_profile()
    try:
        return ssh.test_connection(profile)
    except SSHOperationError as exc:
        return ConnectionTestResponse(
            ok=False,
            message=str(exc),
            mock_mode=request.app.state.settings.mock_mode,
        )


@router.get("/api/system/disk", response_model=SystemDiskResponse)
def system_disk(request: Request) -> SystemDiskResponse:
    store = _get_store(request)
    ssh = _get_ssh(request)
    try:
        return ssh.get_disk_usage(store.get_profile())
    except SSHOperationError as exc:
        raise HTTPException(
            status_code=status.HTTP_502_BAD_GATEWAY,
            detail=str(exc),
        ) from exc


@router.get("/api/system/protected-dbs", response_model=list[str])
def list_protected_dbs(request: Request) -> list[str]:
    store = _get_store(request)
    ssh = _get_ssh(request)
    return sorted(ssh.get_protected_dbs(store.get_profile()))


@router.get("/api/system/check-db", response_model=DbCheckResponse)
def check_db_exists(
    request: Request,
    name: str = Query(..., min_length=1, max_length=8),
) -> DbCheckResponse:
    normalized = name.strip().upper()
    if not DB_NAME_PATTERN.match(normalized):
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail="Nome do banco invalido: use apenas letras A-Z, digitos 0-9 e '_' (ate 8 caracteres).",
        )
    store = _get_store(request)
    ssh = _get_ssh(request)
    try:
        return ssh.check_db_exists(store.get_profile(), normalized)
    except SSHOperationError as exc:
        raise HTTPException(
            status_code=status.HTTP_502_BAD_GATEWAY,
            detail=str(exc),
        ) from exc
