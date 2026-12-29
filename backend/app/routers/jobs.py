from __future__ import annotations

import json
import os
from typing import AsyncIterator

from fastapi import APIRouter, File, HTTPException, Query, Request, UploadFile, status
from fastapi.concurrency import run_in_threadpool
from fastapi.responses import StreamingResponse

from app.schemas import JobPublic, JobStartRequest, SAFE_BACKUP_FILENAME
from app.services.job_manager import JobManager
from app.services.ssh_client import GIB, SSHOperationError

router = APIRouter(prefix="/api/jobs", tags=["jobs"])


def _get_manager(request: Request) -> JobManager:
    return request.app.state.job_manager


@router.get("", response_model=list[JobPublic])
def list_jobs(
    request: Request,
    limit: int = Query(default=50, ge=1, le=200),
) -> list[JobPublic]:
    return _get_manager(request).list_jobs(limit=limit)


@router.get("/{job_id}", response_model=JobPublic)
def get_job(job_id: str, request: Request) -> JobPublic:
    job = _get_manager(request).get_job(job_id)
    if job is None:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Job nao encontrado.")
    return job


@router.post("/upload", response_model=JobPublic, status_code=status.HTTP_201_CREATED)
async def upload_backup(
    request: Request,
    file: UploadFile = File(...),
) -> JobPublic:
    filename = os.path.basename((file.filename or "").strip())
    if not filename or not SAFE_BACKUP_FILENAME.match(filename) or ".." in filename:
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail="Nome de arquivo invalido. Selecione um backup DB2 valido com extensao .001.",
        )

    # Calcula o tamanho do arquivo recebido no spool temporario
    file.file.seek(0, os.SEEK_END)
    file_size = file.file.tell()
    file.file.seek(0)
    if file_size <= 0:
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail="O arquivo de backup esta vazio.",
        )

    settings = request.app.state.settings
    store = request.app.state.connection_store
    ssh = request.app.state.ssh_backend

    # Valida espaco em /db2/uploads antes de iniciar o envio SFTP
    try:
        disk = await run_in_threadpool(ssh.get_disk_usage, store.get_profile())
    except SSHOperationError as exc:
        raise HTTPException(
            status_code=status.HTTP_502_BAD_GATEWAY,
            detail=f"Nao foi possivel consultar o servidor antes do upload: {exc}",
        ) from exc

    if disk.uploads.exists:
        required = file_size + int(settings.min_free_disk_gb * GIB)
        if disk.uploads.free_bytes < required:
            req_gb = round(required / GIB, 2)
            raise HTTPException(
                status_code=status.HTTP_507_INSUFFICIENT_STORAGE,
                detail=(
                    f"Espaco insuficiente em {disk.uploads.path}: "
                    f"livre={disk.uploads.free_gb:.2f} GiB, necessario={req_gb:.2f} GiB."
                ),
            )

    manager = _get_manager(request)
    job = manager.create_upload_job(filename=filename, total_size=file_size)

    try:
        completed = await run_in_threadpool(
            manager.perform_upload_sync,
            job.id,
            file.file,
            job.remote_backup_path,
        )
        return completed
    except SSHOperationError as exc:
        raise HTTPException(
            status_code=status.HTTP_502_BAD_GATEWAY,
            detail=f"Falha no envio SFTP para o servidor: {exc}",
        ) from exc
    finally:
        await file.close()


@router.post("/{job_id}/start", response_model=JobPublic)
async def start_restore(
    job_id: str,
    body: JobStartRequest,
    request: Request,
) -> JobPublic:
    manager = _get_manager(request)
    try:
        return await run_in_threadpool(
            manager.start_restore,
            job_id,
            body.db_name,
            body.keep_backup,
        )
    except KeyError as exc:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail=str(exc)) from exc
    except ValueError as exc:
        raise HTTPException(status_code=status.HTTP_400_BAD_REQUEST, detail=str(exc)) from exc
    except RuntimeError as exc:
        raise HTTPException(status_code=status.HTTP_409_CONFLICT, detail=str(exc)) from exc
    except SSHOperationError as exc:
        raise HTTPException(status_code=status.HTTP_502_BAD_GATEWAY, detail=str(exc)) from exc


@router.get("/{job_id}/logs")
async def stream_job_logs(job_id: str, request: Request) -> StreamingResponse:
    manager = _get_manager(request)
    if manager.get_job(job_id) is None:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Job nao encontrado.")

    async def event_stream() -> AsyncIterator[str]:
        async for event in manager.subscribe_logs(job_id):
            event_type = event.get("type", "message")
            payload = json.dumps(event, ensure_ascii=False)
            yield f"event: {event_type}\ndata: {payload}\n\n"

    return StreamingResponse(
        event_stream(),
        media_type="text/event-stream",
        headers={
            "Cache-Control": "no-cache",
            "Connection": "keep-alive",
            "X-Accel-Buffering": "no",
        },
    )


@router.post("/{job_id}/cancel", status_code=status.HTTP_200_OK)
def cancel_job(job_id: str, request: Request) -> dict[str, bool]:
    manager = _get_manager(request)
    if manager.get_job(job_id) is None:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Job nao encontrado.")
    cancelled = manager.cancel_job(job_id)
    return {"cancelled": cancelled}


@router.delete("/{job_id}", status_code=status.HTTP_204_NO_CONTENT)
def delete_job(job_id: str, request: Request) -> None:
    manager = _get_manager(request)
    try:
        manager.delete_job(job_id)
    except KeyError as exc:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail=str(exc)) from exc
    except RuntimeError as exc:
        raise HTTPException(status_code=status.HTTP_409_CONFLICT, detail=str(exc)) from exc
