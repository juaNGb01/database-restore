from __future__ import annotations

import asyncio
import posixpath
import re
import sqlite3
import threading
import uuid
from typing import Any, AsyncIterator, BinaryIO

from app.config import Settings
from app.database import get_connection, utc_now_iso
from app.schemas import DbCheckResponse, JobPublic
from app.services.ssh_client import BaseSSHBackend, ConnectionStore, GIB, SSHOperationError


class DatabaseExistsError(RuntimeError):
    """Lancada quando o banco de destino ja existe e overwrite=False."""

    def __init__(self, check: DbCheckResponse) -> None:
        super().__init__(check.message)
        self.check = check

LOG_PATH_REGEX = re.compile(r"^Log da execucao:\s*(.+)$")

STAGE_RULES: tuple[tuple[str, str], ...] = (
    ("Log da execucao:", "Iniciando execucao e log"),
    ("Removendo banco", "Limpando banco anterior"),
    ("Backup origem:", "Validando imagem (db2ckbkp)"),
    ("BACKUP MODE:", "Imagem validada"),
    ("Gerando redirect", "Gerando redirect.clt"),
    ("Ajustando redirect.clt", "Ajustando redirect.clt"),
    ("Executando db2 -stvf", "Executando restore DB2"),
    ("Restauracao via redirect concluida", "Restore concluido"),
    ("Rollforward", "Executando rollforward"),
    ("Backup OFFLINE", "Backup OFFLINE (sem rollforward)"),
    ("Reduzir todo o banco", "Aplicando ajustes pos-restore"),
    ("Backup removido do staging", "Limpando staging"),
    ("Backup mantido na area de staging", "Finalizado (backup mantido)"),
)


def detect_stage(line: str) -> str | None:
    for needle, label in STAGE_RULES:
        if needle in line:
            return label
    return None


def row_to_job(row: sqlite3.Row) -> JobPublic:
    size = int(row["backup_size_bytes"] or 0)
    sent = int(row["upload_bytes_sent"] or 0)
    if row["status"] in ("uploaded", "running", "succeeded", "failed"):
        pct = 100.0
    elif size > 0:
        pct = round(min(100.0, (sent / size) * 100.0), 1)
    else:
        pct = 0.0
    return JobPublic(
        id=row["id"],
        db_name=row["db_name"],
        backup_filename=row["backup_filename"],
        remote_backup_path=row["remote_backup_path"],
        backup_size_bytes=size,
        upload_bytes_sent=sent,
        upload_percent=pct,
        status=row["status"],
        current_stage=row["current_stage"],
        exit_code=row["exit_code"],
        remote_log_path=row["remote_log_path"],
        keep_backup=bool(row["keep_backup"]),
        created_at=row["created_at"],
        started_at=row["started_at"],
        finished_at=row["finished_at"],
        error_message=row["error_message"],
    )


class JobManager:
    """Coordena uploads SFTP, execucao de restores via SSH e streaming SSE de logs."""

    def __init__(
        self,
        settings: Settings,
        conn_store: ConnectionStore,
        ssh_backend: BaseSSHBackend,
    ) -> None:
        self._settings = settings
        self._conn_store = conn_store
        self._ssh = ssh_backend
        self._lock = threading.Lock()
        self._cancel_events: dict[str, threading.Event] = {}
        self._subscribers: dict[str, list[tuple[asyncio.AbstractEventLoop, asyncio.Queue[dict[str, Any]]]]] = {}

    def list_jobs(self, limit: int = 50) -> list[JobPublic]:
        with get_connection(self._settings.db_path) as conn:
            rows = conn.execute(
                "SELECT * FROM restore_jobs ORDER BY created_at DESC LIMIT ?",
                (limit,),
            ).fetchall()
        return [row_to_job(r) for r in rows]

    def get_job(self, job_id: str) -> JobPublic | None:
        with get_connection(self._settings.db_path) as conn:
            row = conn.execute(
                "SELECT * FROM restore_jobs WHERE id = ?",
                (job_id,),
            ).fetchone()
        return row_to_job(row) if row is not None else None

    def get_job_log_text(self, job_id: str) -> str | None:
        with get_connection(self._settings.db_path) as conn:
            row = conn.execute(
                "SELECT log_text FROM restore_jobs WHERE id = ?",
                (job_id,),
            ).fetchone()
        return str(row["log_text"]) if row is not None else None

    def create_upload_job(self, filename: str, total_size: int) -> JobPublic:
        job_id = uuid.uuid4().hex[:12]
        remote_path = posixpath.join(self._settings.uploads_dir, filename)
        now = utc_now_iso()

        with get_connection(self._settings.db_path) as conn:
            conn.execute(
                """
                INSERT INTO restore_jobs (
                    id, db_name, backup_filename, remote_backup_path,
                    backup_size_bytes, upload_bytes_sent, status,
                    current_stage, created_at
                )
                VALUES (?, NULL, ?, ?, ?, 0, 'uploading', 'Enviando backup via SFTP', ?)
                """,
                (job_id, filename, remote_path, total_size, now),
            )
            row = conn.execute("SELECT * FROM restore_jobs WHERE id = ?", (job_id,)).fetchone()
        return row_to_job(row)

    def register_cancel_event(self, job_id: str) -> threading.Event:
        ev = threading.Event()
        with self._lock:
            self._cancel_events[job_id] = ev
        return ev

    def clear_cancel_event(self, job_id: str) -> None:
        with self._lock:
            self._cancel_events.pop(job_id, None)

    def update_upload_progress(self, job_id: str, sent_bytes: int) -> None:
        with get_connection(self._settings.db_path) as conn:
            conn.execute(
                "UPDATE restore_jobs SET upload_bytes_sent = ? WHERE id = ?",
                (sent_bytes, job_id),
            )

    def mark_upload_succeeded(self, job_id: str, total_sent: int) -> JobPublic:
        with get_connection(self._settings.db_path) as conn:
            conn.execute(
                """
                UPDATE restore_jobs
                SET backup_size_bytes = CASE WHEN backup_size_bytes > 0 THEN backup_size_bytes ELSE ? END,
                    upload_bytes_sent = ?,
                    status = 'uploaded',
                    current_stage = 'Upload concluido — pronto para restaurar',
                    error_message = NULL
                WHERE id = ?
                """,
                (total_sent, total_sent, job_id),
            )
            row = conn.execute("SELECT * FROM restore_jobs WHERE id = ?", (job_id,)).fetchone()
        return row_to_job(row)

    def mark_upload_failed(self, job_id: str, error_message: str, cancelled: bool = False) -> None:
        status = "cancelled" if cancelled else "failed"
        with get_connection(self._settings.db_path) as conn:
            conn.execute(
                """
                UPDATE restore_jobs
                SET status = ?,
                    current_stage = ?,
                    finished_at = ?,
                    error_message = ?
                WHERE id = ?
                """,
                (
                    status,
                    "Upload cancelado" if cancelled else "Erro no upload",
                    utc_now_iso(),
                    error_message,
                    job_id,
                ),
            )

    def perform_upload_sync(
        self,
        job_id: str,
        stream: BinaryIO,
        remote_path: str,
    ) -> JobPublic:
        profile = self._conn_store.get_profile()
        cancel_event = self.register_cancel_event(job_id)

        last_persist = 0

        def on_progress(sent_bytes: int) -> None:
            nonlocal last_persist
            if sent_bytes - last_persist >= 512 * 1024 or sent_bytes == 0:
                last_persist = sent_bytes
                self.update_upload_progress(job_id, sent_bytes)

        try:
            total_sent = self._ssh.upload_backup(
                profile=profile,
                stream=stream,
                remote_final_path=remote_path,
                on_progress=on_progress,
                cancel_event=cancel_event,
            )
            return self.mark_upload_succeeded(job_id, total_sent)
        except Exception as exc:
            self.mark_upload_failed(job_id, str(exc), cancelled=cancel_event.is_set())
            raise
        finally:
            self.clear_cancel_event(job_id)

    def start_restore(
        self,
        job_id: str,
        db_name: str,
        keep_backup: bool,
        overwrite: bool = False,
    ) -> JobPublic:
        profile = self._conn_store.get_profile()

        db_check = self._ssh.check_db_exists(profile, db_name)
        if db_check.protected:
            raise ValueError(db_check.message)
        if db_check.exists and not overwrite:
            raise DatabaseExistsError(db_check)

        with get_connection(self._settings.db_path) as conn:
            row = conn.execute("SELECT * FROM restore_jobs WHERE id = ?", (job_id,)).fetchone()
            if row is None:
                raise KeyError("Job nao encontrado.")
            if row["status"] != "uploaded":
                raise RuntimeError(
                    f"Restore so pode ser iniciado apos o upload concluir (estado atual: '{row['status']}')."
                )

            running = conn.execute(
                "SELECT id FROM restore_jobs WHERE db_name = ? AND status = 'running'",
                (db_name,),
            ).fetchone()
            if running is not None:
                raise RuntimeError(
                    f"Ja existe um restore em andamento para o banco '{db_name}' (job {running['id']})."
                )

            backup_size = int(row["backup_size_bytes"] or 0)
            remote_backup_path = str(row["remote_backup_path"])

        # Valida espaco estimado em /db2/DATABASES01 antes de disparar o restore
        disk = self._ssh.get_disk_usage(profile)
        if disk.databases.exists and backup_size > 0:
            required = int(backup_size * self._settings.restore_disk_multiplier) + int(
                self._settings.min_free_disk_gb * GIB
            )
            if disk.databases.free_bytes < required:
                req_gb = round(required / GIB, 2)
                raise RuntimeError(
                    f"Espaco insuficiente em {disk.databases.path}: livre={disk.databases.free_gb:.2f} GiB, "
                    f"estimado={req_gb:.2f} GiB."
                )

        now = utc_now_iso()
        with get_connection(self._settings.db_path) as conn:
            conn.execute(
                """
                UPDATE restore_jobs
                SET db_name = ?,
                    keep_backup = ?,
                    status = 'running',
                    current_stage = 'Conectando ao servidor DB2',
                    started_at = ?,
                    finished_at = NULL,
                    exit_code = NULL,
                    error_message = NULL,
                    log_text = ''
                WHERE id = ?
                """,
                (db_name, 1 if keep_backup else 0, now, job_id),
            )
            updated = conn.execute("SELECT * FROM restore_jobs WHERE id = ?", (job_id,)).fetchone()

        cancel_event = threading.Event()
        with self._lock:
            self._cancel_events[job_id] = cancel_event

        worker = threading.Thread(
            target=self._run_restore_worker,
            args=(job_id, profile, db_name, remote_backup_path, keep_backup, cancel_event),
            daemon=True,
        )
        worker.start()
        return row_to_job(updated)

    def _broadcast(self, job_id: str, event: dict[str, Any]) -> None:
        with self._lock:
            subs = list(self._subscribers.get(job_id, []))
        for loop, queue in subs:
            try:
                loop.call_soon_threadsafe(queue.put_nowait, event)
            except RuntimeError:
                pass

    def _run_restore_worker(
        self,
        job_id: str,
        profile: Any,
        db_name: str,
        remote_backup_path: str,
        keep_backup: bool,
        cancel_event: threading.Event,
    ) -> None:
        collected: list[str] = []
        current_stage = "Executando script de restore"
        remote_log_path: str | None = None

        def on_line(line: str) -> None:
            nonlocal current_stage, remote_log_path
            collected.append(line)
            match = LOG_PATH_REGEX.match(line.strip())
            if match:
                remote_log_path = match.group(1).strip()
            detected = detect_stage(line)
            if detected and detected != current_stage:
                current_stage = detected
                with get_connection(self._settings.db_path) as conn:
                    conn.execute(
                        "UPDATE restore_jobs SET current_stage = ?, remote_log_path = COALESCE(?, remote_log_path) WHERE id = ?",
                        (current_stage, remote_log_path, job_id),
                    )
                self._broadcast(job_id, {"type": "stage", "stage": current_stage})
            self._broadcast(job_id, {"type": "log", "line": line})

        try:
            exit_code = self._ssh.run_restore(
                profile=profile,
                db_name=db_name,
                remote_backup_path=remote_backup_path,
                keep_backup=keep_backup,
                on_line=on_line,
                cancel_event=cancel_event,
            )
            if cancel_event.is_set():
                final_status = "cancelled"
                final_stage = "Cancelado pelo usuario"
                err_msg = "Execucao cancelada pelo usuario."
            elif exit_code < 4:
                final_status = "succeeded"
                final_stage = "Concluido com sucesso"
                err_msg = None
            else:
                final_status = "failed"
                final_stage = f"Falhou (RC={exit_code})"
                err_msg = f"Script encerrou com codigo de saida {exit_code}."
        except SSHOperationError as exc:
            exit_code = -1
            final_status = "failed"
            final_stage = "Erro de comunicacao SSH"
            err_msg = str(exc)
            on_line(f"[ERRO] {exc}")
        except Exception as exc:
            exit_code = -1
            final_status = "failed"
            final_stage = "Erro inesperado"
            err_msg = str(exc)
            on_line(f"[ERRO] {exc}")
        finally:
            with self._lock:
                self._cancel_events.pop(job_id, None)

        log_text = "\n".join(collected)
        with get_connection(self._settings.db_path) as conn:
            conn.execute(
                """
                UPDATE restore_jobs
                SET status = ?,
                    current_stage = ?,
                    exit_code = ?,
                    remote_log_path = COALESCE(?, remote_log_path),
                    finished_at = ?,
                    error_message = ?,
                    log_text = ?
                WHERE id = ?
                """,
                (
                    final_status,
                    final_stage,
                    exit_code,
                    remote_log_path,
                    utc_now_iso(),
                    err_msg,
                    log_text,
                    job_id,
                ),
            )

        self._broadcast(
            job_id,
            {
                "type": "done",
                "status": final_status,
                "exit_code": exit_code,
                "stage": final_stage,
                "error_message": err_msg,
            },
        )

    def cancel_job(self, job_id: str) -> bool:
        with self._lock:
            ev = self._cancel_events.get(job_id)
        if ev is not None:
            ev.set()
            return True
        return False

    def delete_job(self, job_id: str) -> None:
        with get_connection(self._settings.db_path) as conn:
            row = conn.execute("SELECT status FROM restore_jobs WHERE id = ?", (job_id,)).fetchone()
            if row is None:
                raise KeyError("Job nao encontrado.")
            if row["status"] in ("uploading", "running"):
                raise RuntimeError("Nao e possivel remover um job em andamento.")
            conn.execute("DELETE FROM restore_jobs WHERE id = ?", (job_id,))

    async def subscribe_logs(self, job_id: str) -> AsyncIterator[dict[str, Any]]:
        job = self.get_job(job_id)
        if job is None:
            raise KeyError("Job nao encontrado.")

        loop = asyncio.get_running_loop()
        queue: asyncio.Queue[dict[str, Any]] = asyncio.Queue()

        with self._lock:
            self._subscribers.setdefault(job_id, []).append((loop, queue))

        try:
            existing_log = self.get_job_log_text(job_id) or ""
            if existing_log:
                for line in existing_log.splitlines():
                    yield {"type": "log", "line": line}

            if job.current_stage:
                yield {"type": "stage", "stage": job.current_stage}

            if job.status in ("succeeded", "failed", "cancelled"):
                yield {
                    "type": "done",
                    "status": job.status,
                    "exit_code": job.exit_code,
                    "stage": job.current_stage,
                    "error_message": job.error_message,
                }
                return

            while True:
                try:
                    event = await asyncio.wait_for(queue.get(), timeout=15.0)
                    yield event
                    if event.get("type") == "done":
                        break
                except asyncio.TimeoutError:
                    yield {"type": "heartbeat"}
        finally:
            with self._lock:
                subs = self._subscribers.get(job_id, [])
                self._subscribers[job_id] = [(lp, q) for lp, q in subs if q is not queue]
                if not self._subscribers[job_id]:
                    self._subscribers.pop(job_id, None)
