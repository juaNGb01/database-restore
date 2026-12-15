from __future__ import annotations

from fastapi import APIRouter, Depends

from app.config import Settings
from app.deps import get_app_settings, get_current_user
from app.schemas import SystemDiskResponse
from app.security import AuthenticatedUser
from app.services.disk import get_disk_usage
from app.services.protected_dbs import load_protected_dbs

router = APIRouter(prefix="/api/system", tags=["system"])


@router.get("/disk", response_model=SystemDiskResponse)
def system_disk(
    _user: AuthenticatedUser = Depends(get_current_user),
    settings: Settings = Depends(get_app_settings),
) -> SystemDiskResponse:
    return SystemDiskResponse(
        uploads=get_disk_usage(settings.uploads_dir),
        databases=get_disk_usage(settings.databases_dir),
        min_free_disk_gb=settings.min_free_disk_gb,
        restore_disk_multiplier=settings.restore_disk_multiplier,
    )


@router.get("/protected-dbs", response_model=list[str])
def list_protected_dbs(
    _user: AuthenticatedUser = Depends(get_current_user),
    settings: Settings = Depends(get_app_settings),
) -> list[str]:
    return sorted(load_protected_dbs(settings.protected_dbs_file))
