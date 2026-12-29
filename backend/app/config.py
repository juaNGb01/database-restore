from __future__ import annotations

from functools import lru_cache
from pathlib import Path
from typing import Literal

from pydantic_settings import BaseSettings, SettingsConfigDict


class Settings(BaseSettings):
    """Configuracoes da aplicacao local, carregadas via variaveis RESTORE_API_*."""

    model_config = SettingsConfigDict(
        env_prefix="RESTORE_API_",
        env_file=".env",
        env_file_encoding="utf-8",
        extra="ignore",
    )

    env: Literal["development", "production", "test"] = "development"
    host: str = "127.0.0.1"
    port: int = 8000

    # Banco SQLite local (historico e configuracao de conexao)
    db_path: Path = Path("data/restore_local.db")

    # Defaults de conexao SSH com o servidor Ubuntu
    ssh_host: str = "srv-implantacao-dblnx-hom-01-tf"
    ssh_port: int = 22
    ssh_user: str = "ubuntu"
    ssh_key_path: str = ""

    # Caminhos no servidor Linux (Fase 1 validada)
    script_path: str = "/db2/scripts/script_restore.sh"
    db2_user: str = "db2inst1"
    uploads_dir: str = "/db2/uploads"
    databases_dir: str = "/db2/DATABASES01"
    logs_dir: str = "/db2/scripts/logs"
    protected_dbs_file: str = "/db2/scripts/protected_dbs.conf"

    # Politicas de espaco em disco
    min_free_disk_gb: float = 10.0
    restore_disk_multiplier: float = 2.0

    # CORS para desenvolvimento com Vite
    cors_origins: str = "http://localhost:5173,http://127.0.0.1:5173"

    # Pasta opcional com build estatico do frontend (para modo empacotado)
    frontend_dist_dir: Path = Path("../frontend/dist")

    # Modo simulado (permite testar upload + restore sem servidor Ubuntu/DB2)
    mock_mode: bool = False

    @property
    def cors_origins_list(self) -> list[str]:
        return [origin.strip() for origin in self.cors_origins.split(",") if origin.strip()]


@lru_cache
def get_settings() -> Settings:
    return Settings()
