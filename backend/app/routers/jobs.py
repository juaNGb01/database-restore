from __future__ import annotations

import asyncio
import json
import os
import queue
import threading
from typing import AsyncIterator
from urllib.parse import unquote

from fastapi import APIRouter, Header, HTTPException, Query, Request, status
from fastapi.concurrency import run_in_threadpool
from fastapi.responses import StreamingResponse

from app.schemas import JobPublic, JobStartRequest, SAFE_BACKUP_FILENAME
from app.services.job_manager import DatabaseExistsError, JobManager
from app.services.ssh_client import GIB, SSHOperationError

router = APIRouter(prefix="/api/jobs", tags=["jobs"])

_STREAM_QUEUE_MAX_CHUNKS = 16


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
async def upload_backup_stream(
    request: Request,
    x_filename: str | None = Header(default=None, alias="X-Filename"),
    content_length: int | None = Header(default=None, alias="Content-Length"),
) -> JobPublic:
    """Recebe o backup .001 em streaming bruto e grava direto no SFTP sem copia local em disco."""
    raw_name = unquote(x_filename or "").strip()
    filename = os.path.basename(raw_name)
    if not filename or not SAFE_BACKUP_FILENAME.match(filename) or ".." in filename:
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail="Header X-Filename invalido. Selecione um backup DB2 com extensao .001.",
        )

    declared_size = int(content_length or 0)
    if content_length is not None and declared_size <= 0:
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail="O arquivo de backup esta vazio.",
        )

    settings = request.app.state.settings
    store = request.app.state.connection_store
    ssh = request.app.state.ssh_backend
    profile = store.get_profile()

    # Valida espaco em /db2/uploads antes de abrir a sessao SFTP
    try:
        disk = await run_in_threadpool(ssh.get_disk_usage, profile)
    except SSHOperationError as exc:
        raise HTTPException(
            status_code=status.HTTP_502_BAD_GATEWAY,
            detail=f"Nao foi possivel consultar o servidor antes do upload: {exc}",
        ) from exc

    if disk.uploads.exists and declared_size > 0:
        required = declared_size + int(settings.min_free_disk_gb * GIB)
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
    job = manager.create_upload_job(filename=filename, total_size=declared_size)
    cancel_event = manager.register_cancel_event(job.id)

    try:
        session = await run_in_threadpool(ssh.open_upload_session, profile, job.remote_backup_path)
    except SSHOperationError as exc:
        manager.clear_cancel_event(job.id)
        manager.mark_upload_failed(job.id, str(exc), cancelled=False)
        raise HTTPException(
            status_code=status.HTTP_502_BAD_GATEWAY,
            detail=f"Falha ao abrir sessao SFTP no servidor: {exc}",
        ) from exc

    # Pipeline produtor (HTTP stream) -> fila limitada -> consumidor (thread SFTP 32 MiB)
    chunk_queue: queue.Queue[bytes | None] = queue.Queue(maxsize=_STREAM_QUEUE_MAX_CHUNKS)
    worker_error: list[BaseException] = []
    bytes_written = [0]

    def sftp_writer() -> None:
        last_persist = 0
        try:
            while True:
                if cancel_event.is_set():
                    raise SSHOperationError("Upload cancelado pelo usuario.")
                item = chunk_queue.get()
                if item is None:
                    break
                session.write(item)
                bytes_written[0] += len(item)
                if bytes_written[0] - last_persist >= 2 * 1024 * 1024:
                    last_persist = bytes_written[0]
                    manager.update_upload_progress(job.id, bytes_written[0])
            if bytes_written[0] <= 0:
                raise ValueError("Nenhum dado recebido no upload.")
            session.finish()
        except BaseException as exc:
            worker_error.append(exc)
            session.abort()

    writer_thread = threading.Thread(target=sftp_writer, daemon=True)
    writer_thread.start()

    try:
        async for chunk in request.stream():
            if not chunk:
                continue
            if cancel_event.is_set():
                raise SSHOperationError("Upload cancelado pelo usuario.")
            if worker_error:
                raise worker_error[0]

            # Coloca na fila sem bloquear o event loop (backpressure natural do SFTP)
            while True:
                if worker_error:
                    raise worker_error[0]
                if cancel_event.is_set():
                    raise SSHOperationError("Upload cancelado pelo usuario.")
                try:
                    chunk_queue.put_nowait(chunk)
                    break
                except queue.Full:
                    await asyncio.sleep(0.005)

        await run_in_threadpool(chunk_queue.put, None)
        await run_in_threadpool(writer_thread.join)

        if worker_error:
            raise worker_error[0]

        return manager.mark_upload_succeeded(job.id, bytes_written[0])
    except BaseException as exc:
        cancel_event.set()
        try:
            chunk_queue.put_nowait(None)
        except queue.Full:
            pass
        await run_in_threadpool(writer_thread.join, 5.0)
        manager.mark_upload_failed(job.id, str(exc), cancelled=cancel_event.is_set())
        if isinstance(exc, HTTPException):
            raise
        if isinstance(exc, ValueError):
            raise HTTPException(status_code=status.HTTP_400_BAD_REQUEST, detail=str(exc)) from exc
        raise HTTPException(
            status_code=status.HTTP_502_BAD_GATEWAY,
            detail=f"Falha no envio SFTP em streaming: {exc}",
        ) from exc
    finally:
        manager.clear_cancel_event(job.id)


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
            body.overwrite,
        )
    except KeyError as exc:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail=str(exc)) from exc
    except ValueError as exc:
        raise HTTPException(status_code=status.HTTP_400_BAD_REQUEST, detail=str(exc)) from exc
    except DatabaseExistsError as exc:
        raise HTTPException(
            status_code=status.HTTP_409_CONFLICT,
            detail={
                "code": "db_already_exists",
                "message": exc.check.message,
                "check": exc.check.model_dump(),
            },
        ) from exc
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
