from __future__ import annotations

import base64
import os
import re
import uuid
from pathlib import Path

from fastapi import APIRouter, Depends, Header, HTTPException, Request, Response, status

from app.config import Settings
from app.database import get_connection, record_audit
from app.deps import get_app_settings, get_client_ip, get_current_user
from app.security import AuthenticatedUser
from app.services.disk import check_upload_space

router = APIRouter(prefix="/api/uploads", tags=["uploads"])

TUS_VERSION = "1.0.0"
TUS_EXTENSIONS = "creation,termination"
SAFE_BACKUP_FILENAME = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._-]{0,180}\.001$")


def _tus_base_headers(settings: Settings) -> dict[str, str]:
    return {
        "Tus-Resumable": TUS_VERSION,
        "Tus-Version": TUS_VERSION,
        "Tus-Extension": TUS_EXTENSIONS,
        "Tus-Max-Size": str(settings.max_upload_size_bytes),
    }


def _require_tus_version(tus_resumable: str | None) -> None:
    if tus_resumable != TUS_VERSION:
        raise HTTPException(
            status_code=status.HTTP_412_PRECONDITION_FAILED,
            detail=f"Header Tus-Resumable obrigatorio com valor '{TUS_VERSION}'.",
            headers={"Tus-Version": TUS_VERSION},
        )


def _parse_tus_metadata(raw_metadata: str | None) -> dict[str, str]:
    """Decodifica Upload-Metadata conforme RFC tus 1.0.0 (chave base64(valor), ...)."""
    if not raw_metadata:
        return {}
    result: dict[str, str] = {}
    for pair in raw_metadata.split(","):
        part = pair.strip()
        if not part:
            continue
        pieces = part.split(" ", 1)
        key = pieces[0].strip()
        if len(pieces) == 1:
            result[key] = ""
            continue
        try:
            decoded = base64.b64decode(pieces[1].strip(), validate=True).decode("utf-8")
        except Exception as exc:
            raise HTTPException(
                status_code=status.HTTP_400_BAD_REQUEST,
                detail=f"Metadado tus invalido para chave '{key}'.",
            ) from exc
        result[key] = decoded
    return result


def _validate_safe_backup_path(uploads_dir: Path, job_id: str, filename: str) -> tuple[Path, Path]:
    """Valida nome de arquivo .001 e garante confinamento estrito em uploads_dir/<job_id>/."""
    if not SAFE_BACKUP_FILENAME.match(filename) or ".." in filename:
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail="Nome de arquivo invalido. Use apenas caracteres seguros com extensao .001.",
        )

    base_resolved = uploads_dir.resolve()
    job_dir = (base_resolved / job_id).resolve()
    final_path = (job_dir / filename).resolve()
    part_path = (job_dir / f"{filename}.filepart").resolve()

    if not final_path.is_relative_to(base_resolved) or not part_path.is_relative_to(base_resolved):
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail="Caminho de upload fora da area de staging permitida.",
        )
    return final_path, part_path


def _chmod_group_rw(path: Path) -> None:
    """Em Linux/POSIX garante leitura/escrita ao grupo db2restore (0660)."""
    if os.name == "posix":
        try:
            os.chmod(path, 0o660)
        except OSError:
            pass


def _authorize_job_access(job_created_by: str, current_user: AuthenticatedUser) -> None:
    if current_user.role != "admin" and job_created_by.lower() != current_user.username.lower():
        raise HTTPException(
            status_code=status.HTTP_403_FORBIDDEN,
            detail="Sem permissao para acessar o upload deste job.",
        )


@router.options("/")
@router.options("/{upload_id}")
def tus_options(
    settings: Settings = Depends(get_app_settings),
) -> Response:
    return Response(status_code=status.HTTP_204_NO_CONTENT, headers=_tus_base_headers(settings))


@router.post("/", status_code=status.HTTP_201_CREATED)
def tus_create_upload(
    request: Request,
    tus_resumable: str | None = Header(default=None, alias="Tus-Resumable"),
    upload_length: int | None = Header(default=None, alias="Upload-Length"),
    upload_metadata: str | None = Header(default=None, alias="Upload-Metadata"),
    current_user: AuthenticatedUser = Depends(get_current_user),
    settings: Settings = Depends(get_app_settings),
) -> Response:
    _require_tus_version(tus_resumable)

    if upload_length is None or upload_length <= 0:
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail="Header Upload-Length obrigatorio e deve ser maior que zero.",
        )
    if upload_length > settings.max_upload_size_bytes:
        raise HTTPException(
            status_code=status.HTTP_413_REQUEST_ENTITY_TOO_LARGE,
            detail="Tamanho do arquivo excede o limite configurado (Tus-Max-Size).",
        )

    metadata = _parse_tus_metadata(upload_metadata)
    job_id = metadata.get("job_id", "").strip()
    filename = metadata.get("filename", "").strip()

    if not job_id or not filename:
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail="Upload-Metadata deve incluir 'job_id' e 'filename' em base64.",
        )

    # Garante que job_id tem formato UUID/seguro
    if not re.fullmatch(r"[A-Za-z0-9_-]{8,64}", job_id):
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail="Identificador job_id invalido.",
        )

    final_path, part_path = _validate_safe_backup_path(settings.uploads_dir, job_id, filename)

    ok_space, space_msg = check_upload_space(
        settings.uploads_dir,
        upload_length,
        settings.min_free_disk_gb,
    )
    if not ok_space:
        raise HTTPException(
            status_code=status.HTTP_507_INSUFFICIENT_STORAGE,
            detail=space_msg,
        )

    upload_id = uuid.uuid4().hex
    with get_connection(settings.db_path) as conn:
        job = conn.execute(
            "SELECT id, status, created_by FROM restore_jobs WHERE id = ?",
            (job_id,),
        ).fetchone()
        if job is None:
            raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Job nao encontrado.")

        _authorize_job_access(job["created_by"], current_user)

        if job["status"] != "awaiting_upload":
            raise HTTPException(
                status_code=status.HTTP_409_CONFLICT,
                detail=f"Job '{job_id}' nao aceita novo upload no estado '{job['status']}'.",
            )

        part_path.parent.mkdir(parents=True, exist_ok=True)
        part_path.touch(exist_ok=True)
        _chmod_group_rw(part_path)

        conn.execute(
            """
            UPDATE restore_jobs
            SET upload_id = ?,
                backup_filename = ?,
                backup_path = ?,
                backup_size_bytes = ?,
                upload_offset = 0,
                status = 'uploading'
            WHERE id = ?
            """,
            (upload_id, filename, str(final_path), upload_length, job_id),
        )
        record_audit(
            conn,
            username=current_user.username,
            action="upload_started",
            resource=f"job:{job_id}",
            details={"upload_id": upload_id, "filename": filename, "size_bytes": upload_length},
            ip_address=get_client_ip(request),
        )

    headers = {
        "Tus-Resumable": TUS_VERSION,
        "Location": f"/api/uploads/{upload_id}",
        "Upload-Offset": "0",
    }
    return Response(status_code=status.HTTP_201_CREATED, headers=headers)


@router.head("/{upload_id}")
def tus_head_upload(
    upload_id: str,
    tus_resumable: str | None = Header(default=None, alias="Tus-Resumable"),
    current_user: AuthenticatedUser = Depends(get_current_user),
    settings: Settings = Depends(get_app_settings),
) -> Response:
    _require_tus_version(tus_resumable)

    with get_connection(settings.db_path) as conn:
        job = conn.execute(
            """
            SELECT id, backup_path, backup_size_bytes, upload_offset, status, created_by
            FROM restore_jobs
            WHERE upload_id = ?
            """,
            (upload_id,),
        ).fetchone()

    if job is None:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Upload nao encontrado.")

    _authorize_job_access(job["created_by"], current_user)

    final_path = Path(job["backup_path"])
    part_path = Path(f"{job['backup_path']}.filepart")
    if final_path.is_file():
        disk_offset = final_path.stat().st_size
    elif part_path.is_file():
        disk_offset = part_path.stat().st_size
    else:
        disk_offset = job["upload_offset"]

    return Response(
        status_code=status.HTTP_200_OK,
        headers={
            "Tus-Resumable": TUS_VERSION,
            "Upload-Offset": str(disk_offset),
            "Upload-Length": str(job["backup_size_bytes"] or 0),
            "Cache-Control": "no-store",
        },
    )


@router.patch("/{upload_id}")
async def tus_patch_upload(
    upload_id: str,
    request: Request,
    tus_resumable: str | None = Header(default=None, alias="Tus-Resumable"),
    upload_offset: int | None = Header(default=None, alias="Upload-Offset"),
    content_type: str | None = Header(default=None, alias="Content-Type"),
    current_user: AuthenticatedUser = Depends(get_current_user),
    settings: Settings = Depends(get_app_settings),
) -> Response:
    _require_tus_version(tus_resumable)

    if not content_type or content_type.split(";")[0].strip().lower() != "application/offset+octet-stream":
        raise HTTPException(
            status_code=status.HTTP_415_UNSUPPORTED_MEDIA_TYPE,
            detail="Content-Type deve ser application/offset+octet-stream.",
        )
    if upload_offset is None or upload_offset < 0:
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail="Header Upload-Offset obrigatorio.",
        )

    with get_connection(settings.db_path) as conn:
        job = conn.execute(
            """
            SELECT id, backup_filename, backup_path, backup_size_bytes, upload_offset, status, created_by
            FROM restore_jobs
            WHERE upload_id = ?
            """,
            (upload_id,),
        ).fetchone()

    if job is None:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Upload nao encontrado.")

    _authorize_job_access(job["created_by"], current_user)

    if job["status"] != "uploading":
        raise HTTPException(
            status_code=status.HTTP_409_CONFLICT,
            detail=f"Upload nao esta em andamento (estado atual: {job['status']}).",
        )

    final_path = Path(job["backup_path"])
    part_path = Path(f"{job['backup_path']}.filepart")
    expected_length = int(job["backup_size_bytes"])

    current_size = part_path.stat().st_size if part_path.is_file() else 0
    if upload_offset != current_size:
        raise HTTPException(
            status_code=status.HTTP_409_CONFLICT,
            detail=f"Upload-Offset divergente: esperado={current_size}, recebido={upload_offset}.",
            headers={"Tus-Resumable": TUS_VERSION, "Upload-Offset": str(current_size)},
        )

    written = 0
    with part_path.open("r+b" if part_path.exists() else "wb") as fh:
        fh.seek(current_size)
        async for chunk in request.stream():
            if not chunk:
                continue
            if current_size + written + len(chunk) > expected_length:
                raise HTTPException(
                    status_code=status.HTTP_413_REQUEST_ENTITY_TOO_LARGE,
                    detail="Dados enviados ultrapassam Upload-Length declarado.",
                )
            fh.write(chunk)
            written += len(chunk)

    new_offset = current_size + written
    completed = new_offset == expected_length

    if completed:
        os.replace(part_path, final_path)
        _chmod_group_rw(final_path)

    with get_connection(settings.db_path) as conn:
        if completed:
            conn.execute(
                "UPDATE restore_jobs SET upload_offset = ?, status = 'uploaded' WHERE id = ?",
                (new_offset, job["id"]),
            )
            record_audit(
                conn,
                username=current_user.username,
                action="upload_completed",
                resource=f"job:{job['id']}",
                details={
                    "upload_id": upload_id,
                    "filename": job["backup_filename"],
                    "size_bytes": new_offset,
                },
                ip_address=get_client_ip(request),
            )
        else:
            conn.execute(
                "UPDATE restore_jobs SET upload_offset = ? WHERE id = ?",
                (new_offset, job["id"]),
            )

    return Response(
        status_code=status.HTTP_204_NO_CONTENT,
        headers={
            "Tus-Resumable": TUS_VERSION,
            "Upload-Offset": str(new_offset),
        },
    )


@router.delete("/{upload_id}", status_code=status.HTTP_204_NO_CONTENT)
def tus_delete_upload(
    upload_id: str,
    request: Request,
    tus_resumable: str | None = Header(default=None, alias="Tus-Resumable"),
    current_user: AuthenticatedUser = Depends(get_current_user),
    settings: Settings = Depends(get_app_settings),
) -> Response:
    _require_tus_version(tus_resumable)

    with get_connection(settings.db_path) as conn:
        job = conn.execute(
            "SELECT id, backup_path, status, created_by FROM restore_jobs WHERE upload_id = ?",
            (upload_id,),
        ).fetchone()
        if job is None:
            raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Upload nao encontrado.")

        _authorize_job_access(job["created_by"], current_user)

        if job["status"] not in ("uploading", "uploaded"):
            raise HTTPException(
                status_code=status.HTTP_409_CONFLICT,
                detail=f"Nao e possivel remover upload no estado '{job['status']}'.",
            )

        if job["backup_path"]:
            final_path = Path(job["backup_path"])
            part_path = Path(f"{job['backup_path']}.filepart")
            for p in (part_path, final_path):
                if p.is_file():
                    try:
                        p.unlink()
                    except OSError:
                        pass

        conn.execute(
            """
            UPDATE restore_jobs
            SET upload_id = NULL,
                backup_filename = NULL,
                backup_path = NULL,
                backup_size_bytes = NULL,
                upload_offset = 0,
                status = 'awaiting_upload'
            WHERE id = ?
            """,
            (job["id"],),
        )
        record_audit(
            conn,
            username=current_user.username,
            action="upload_deleted",
            resource=f"job:{job['id']}",
            details={"upload_id": upload_id},
            ip_address=get_client_ip(request),
        )

    return Response(
        status_code=status.HTTP_204_NO_CONTENT,
        headers={"Tus-Resumable": TUS_VERSION},
    )
