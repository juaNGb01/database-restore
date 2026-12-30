from __future__ import annotations

import re
from typing import Literal

from pydantic import BaseModel, Field, field_validator

DB_NAME_PATTERN = re.compile(r"^[A-Z0-9_]{1,8}$")
SAFE_BACKUP_FILENAME = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._-]{0,180}\.001$")

JobStatus = Literal[
    "uploading",
    "uploaded",
    "running",
    "succeeded",
    "failed",
    "cancelled",
]


class HealthResponse(BaseModel):
    status: Literal["ok"] = "ok"
    environment: str
    mock_mode: bool


class ConnectionConfigPublic(BaseModel):
    host: str
    port: int = 22
    username: str = "ubuntu"
    key_path: str = ""
    has_passphrase_in_memory: bool = False


class ConnectionConfigUpdate(BaseModel):
    host: str = Field(..., min_length=1, max_length=255)
    port: int = Field(default=22, ge=1, le=65535)
    username: str = Field(default="ubuntu", min_length=1, max_length=64)
    key_path: str = Field(default="", max_length=1024)
    passphrase: str | None = Field(default=None, max_length=256)


class DiskUsageInfo(BaseModel):
    path: str
    exists: bool = True
    total_bytes: int
    used_bytes: int
    free_bytes: int
    free_gb: float
    used_percent: float


class SystemDiskResponse(BaseModel):
    uploads: DiskUsageInfo
    databases: DiskUsageInfo
    min_free_disk_gb: float
    restore_disk_multiplier: float


class ConnectionTestResponse(BaseModel):
    ok: bool
    message: str
    mock_mode: bool = False
    server_hostname: str | None = None
    sudo_ok: bool = False
    uploads_writable: bool = False
    disk: SystemDiskResponse | None = None


class DbCheckResponse(BaseModel):
    db_name: str
    protected: bool = False
    dir_exists: bool = False
    catalog_exists: bool = False
    catalog_checked: bool = False
    exists: bool = False
    message: str


class JobStartRequest(BaseModel):
    db_name: str = Field(..., min_length=1, max_length=8)
    keep_backup: bool = False
    overwrite: bool = False

    @field_validator("db_name")
    @classmethod
    def validate_db_name(cls, value: str) -> str:
        normalized = value.strip().upper()
        if not DB_NAME_PATTERN.match(normalized):
            raise ValueError(
                "Nome do banco invalido: use apenas letras A-Z, digitos 0-9 e '_' (ate 8 caracteres)."
            )
        return normalized


class JobPublic(BaseModel):
    id: str
    db_name: str | None = None
    backup_filename: str
    remote_backup_path: str
    backup_size_bytes: int = 0
    upload_bytes_sent: int = 0
    upload_percent: float = 0.0
    status: JobStatus
    current_stage: str | None = None
    exit_code: int | None = None
    remote_log_path: str | None = None
    keep_backup: bool = False
    created_at: str
    started_at: str | None = None
    finished_at: str | None = None
    error_message: str | None = None
