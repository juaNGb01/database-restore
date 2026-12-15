from __future__ import annotations

from functools import lru_cache
from pathlib import Path
from typing import Literal

from pydantic import Field
from pydantic_settings import BaseSettings, SettingsConfigDict


class Settings(BaseSettings):
    """Configuracoes centralizadas da API, carregadas via variaveis RESTORE_API_*."""

    model_config = SettingsConfigDict(
        env_prefix="RESTORE_API_",
        env_file=".env",
        env_file_encoding="utf-8",
        extra="ignore",
    )

    env: Literal["development", "production", "test"] = "development"
    host: str = "127.0.0.1"
    port: int = 8000

    # Autenticacao / JWT
    jwt_secret: str = Field(
        default="dev-insecure-secret-change-in-production-32chars",
        min_length=16,
    )
    jwt_algorithm: str = "HS256"
    jwt_expire_minutes: int = 480
    auth_provider: Literal["local", "ldap"] = "local"

    # Bootstrap opcional do primeiro admin (util em dev/testes)
    bootstrap_admin_user: str | None = None
    bootstrap_admin_password: str | None = None

    # Caminhos do host Linux (alinhados com a Fase 1)
    db_path: Path = Path("/var/lib/restore-api/restore_api.db")
    script_path: Path = Path("/db2/scripts/script_restore.sh")
    db2_user: str = "db2inst1"
    uploads_dir: Path = Path("/db2/uploads")
    databases_dir: Path = Path("/db2/DATABASES01")
    logs_dir: Path = Path("/db2/scripts/logs")
    protected_dbs_file: Path = Path("/db2/scripts/protected_dbs.conf")

    # Limites de upload e disco
    max_upload_size_bytes: int = 100 * 1024 * 1024 * 1024  # 100 GiB
    min_free_disk_gb: float = 10.0
    restore_disk_multiplier: float = 2.0

    # CORS (lista separada por virgula)
    cors_origins: str = "http://localhost:5173"

    # Modo simulado (permite testar fluxo completo sem IBM DB2)
    mock_mode: bool = False

    @property
    def cors_origins_list(self) -> list[str]:
        return [origin.strip() for origin in self.cors_origins.split(",") if origin.strip()]


@lru_cache
def get_settings() -> Settings:
    return Settings()
