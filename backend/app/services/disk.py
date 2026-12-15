from __future__ import annotations

import shutil
from pathlib import Path

from app.schemas import DiskUsageInfo

GIB = 1024 ** 3


def _resolve_existing_path(target: Path) -> tuple[Path, bool]:
    """Retorna o proprio caminho se existir, ou o ancestral existente mais proximo."""
    if target.exists():
        return target, True
    for parent in target.parents:
        if parent.exists():
            return parent, False
    return Path("."), False


def get_disk_usage(path: Path) -> DiskUsageInfo:
    """Equivalente seguro ao df para checagem de espaco em disco."""
    probe_path, exists = _resolve_existing_path(path)
    usage = shutil.disk_usage(probe_path)
    used_percent = round((usage.used / usage.total) * 100.0, 2) if usage.total > 0 else 0.0
    return DiskUsageInfo(
        path=str(path),
        exists=exists,
        total_bytes=usage.total,
        used_bytes=usage.used,
        free_bytes=usage.free,
        free_gb=round(usage.free / GIB, 2),
        used_percent=used_percent,
    )


def check_upload_space(
    uploads_dir: Path,
    upload_size_bytes: int,
    min_free_gb: float,
) -> tuple[bool, str]:
    """Valida se ha espaco suficiente em uploads_dir para receber o arquivo + margem minima."""
    info = get_disk_usage(uploads_dir)
    min_free_bytes = int(min_free_gb * GIB)
    required_bytes = upload_size_bytes + min_free_bytes
    if info.free_bytes < required_bytes:
        req_gb = round(required_bytes / GIB, 2)
        return (
            False,
            f"Espaco insuficiente em {uploads_dir}: livre={info.free_gb:.2f} GiB, "
            f"necessario={req_gb:.2f} GiB (upload + reserva de {min_free_gb:.1f} GiB).",
        )
    return True, "ok"


def check_restore_space(
    databases_dir: Path,
    backup_size_bytes: int,
    multiplier: float,
    min_free_gb: float,
) -> tuple[bool, str]:
    """Valida se ha espaco estimado suficiente em databases_dir para restaurar o backup."""
    info = get_disk_usage(databases_dir)
    min_free_bytes = int(min_free_gb * GIB)
    required_bytes = int(backup_size_bytes * multiplier) + min_free_bytes
    if info.free_bytes < required_bytes:
        req_gb = round(required_bytes / GIB, 2)
        return (
            False,
            f"Espaco insuficiente em {databases_dir} para restauracao: livre={info.free_gb:.2f} GiB, "
            f"estimado={req_gb:.2f} GiB (backup x {multiplier:.1f} + reserva de {min_free_gb:.1f} GiB).",
        )
    return True, "ok"
