from __future__ import annotations

import re
from typing import Any, Literal

from pydantic import BaseModel, Field, field_validator

DB_NAME_PATTERN = re.compile(r"^[A-Z0-9_]{1,8}$")

UserRole = Literal["admin", "operator"]
JobStatus = Literal[
    "awaiting_upload",
    "uploading",
    "uploaded",
    "queued",
    "running",
    "succeeded",
    "failed",
    "cancelled",
]


class HealthResponse(BaseModel):
    status: Literal["ok"] = "ok"
    environment: str
    mock_mode: bool


class LoginRequest(BaseModel):
    username: str = Field(..., min_length=1, max_length=64)
    password: str = Field(..., min_length=1, max_length=256)


class TokenResponse(BaseModel):
    access_token: str
    token_type: Literal["bearer"] = "bearer"
    expires_in_seconds: int
    username: str
    role: UserRole


class UserPublic(BaseModel):
    id: int
    username: str
    role: UserRole
    auth_provider: Literal["local", "ldap"]
    is_active: bool
    created_at: str


class UserCreateRequest(BaseModel):
    username: str = Field(..., min_length=3, max_length=64, pattern=r"^[a-zA-Z0-9._-]+$")
    password: str = Field(..., min_length=8, max_length=256)
    role: UserRole = "operator"


class UserUpdateRequest(BaseModel):
    role: UserRole | None = None
    is_active: bool | None = None
    password: str | None = Field(default=None, min_length=8, max_length=256)


class JobCreateRequest(BaseModel):
    db_name: str = Field(..., min_length=1, max_length=8)
    keep_backup: bool = False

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
    db_name: str
    backup_filename: str | None = None
    backup_path: str | None = None
    backup_size_bytes: int | None = None
    upload_id: str | None = None
    upload_offset: int = 0
    status: JobStatus
    current_stage: str | None = None
    exit_code: int | None = None
    log_path: str | None = None
    keep_backup: bool = False
    created_by: str
    created_at: str
    started_at: str | None = None
    finished_at: str | None = None
    error_message: str | None = None


class DiskUsageInfo(BaseModel):
    path: str
    exists: bool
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


class AuditLogPublic(BaseModel):
    id: int
    timestamp: str
    username: str
    action: str
    resource: str
    details: dict[str, Any] | None = None
    ip_address: str | None = None
