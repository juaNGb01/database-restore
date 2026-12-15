from __future__ import annotations

import json
import sqlite3

from fastapi import APIRouter, Depends, HTTPException, Query, Request, status

from app.config import Settings
from app.database import get_connection, record_audit, utc_now_iso
from app.deps import get_app_settings, get_client_ip, get_current_user, require_admin
from app.schemas import (
    AuditLogPublic,
    LoginRequest,
    TokenResponse,
    UserCreateRequest,
    UserPublic,
    UserUpdateRequest,
)
from app.security import (
    AuthenticatedUser,
    create_access_token,
    get_auth_provider,
    hash_password,
)

router = APIRouter(tags=["auth"])


def _row_to_user(row: sqlite3.Row) -> UserPublic:
    return UserPublic(
        id=row["id"],
        username=row["username"],
        role=row["role"],
        auth_provider=row["auth_provider"],
        is_active=bool(row["is_active"]),
        created_at=row["created_at"],
    )


@router.post("/api/auth/login", response_model=TokenResponse)
def login(
    body: LoginRequest,
    request: Request,
    settings: Settings = Depends(get_app_settings),
) -> TokenResponse:
    provider = get_auth_provider(settings)
    ip = get_client_ip(request)
    user = provider.authenticate(body.username, body.password)

    with get_connection(settings.db_path) as conn:
        if user is None:
            record_audit(
                conn,
                username=body.username.strip() or "anonymous",
                action="login_failed",
                resource="/api/auth/login",
                ip_address=ip,
            )
            raise HTTPException(
                status_code=status.HTTP_401_UNAUTHORIZED,
                detail="Usuario ou senha invalidos.",
            )

        record_audit(
            conn,
            username=user.username,
            action="login_success",
            resource="/api/auth/login",
            details={"role": user.role, "provider": user.auth_provider},
            ip_address=ip,
        )

    token, expires_in = create_access_token(
        username=user.username,
        role=user.role,
        settings=settings,
    )
    return TokenResponse(
        access_token=token,
        expires_in_seconds=expires_in,
        username=user.username,
        role=user.role,  # type: ignore[arg-type]
    )


@router.get("/api/auth/me", response_model=UserPublic)
def get_me(
    current_user: AuthenticatedUser = Depends(get_current_user),
    settings: Settings = Depends(get_app_settings),
) -> UserPublic:
    with get_connection(settings.db_path) as conn:
        row = conn.execute(
            "SELECT id, username, role, auth_provider, is_active, created_at FROM users WHERE username = ?",
            (current_user.username,),
        ).fetchone()
    if row is None:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Usuario nao encontrado.")
    return _row_to_user(row)


@router.get("/api/auth/users", response_model=list[UserPublic])
def list_users(
    _admin: AuthenticatedUser = Depends(require_admin),
    settings: Settings = Depends(get_app_settings),
) -> list[UserPublic]:
    with get_connection(settings.db_path) as conn:
        rows = conn.execute(
            "SELECT id, username, role, auth_provider, is_active, created_at FROM users ORDER BY username ASC"
        ).fetchall()
    return [_row_to_user(row) for row in rows]


@router.post("/api/auth/users", response_model=UserPublic, status_code=status.HTTP_201_CREATED)
def create_user(
    body: UserCreateRequest,
    request: Request,
    admin: AuthenticatedUser = Depends(require_admin),
    settings: Settings = Depends(get_app_settings),
) -> UserPublic:
    username = body.username.strip()
    with get_connection(settings.db_path) as conn:
        try:
            cursor = conn.execute(
                """
                INSERT INTO users (username, password_hash, role, auth_provider, is_active, created_at)
                VALUES (?, ?, ?, 'local', 1, ?)
                """,
                (username, hash_password(body.password), body.role, utc_now_iso()),
            )
        except sqlite3.IntegrityError as exc:
            raise HTTPException(
                status_code=status.HTTP_409_CONFLICT,
                detail=f"Usuario '{username}' ja existe.",
            ) from exc

        record_audit(
            conn,
            username=admin.username,
            action="user_created",
            resource=f"user:{username}",
            details={"role": body.role},
            ip_address=get_client_ip(request),
        )
        row = conn.execute(
            "SELECT id, username, role, auth_provider, is_active, created_at FROM users WHERE id = ?",
            (cursor.lastrowid,),
        ).fetchone()

    assert row is not None
    return _row_to_user(row)


@router.patch("/api/auth/users/{username}", response_model=UserPublic)
def update_user(
    username: str,
    body: UserUpdateRequest,
    request: Request,
    admin: AuthenticatedUser = Depends(require_admin),
    settings: Settings = Depends(get_app_settings),
) -> UserPublic:
    with get_connection(settings.db_path) as conn:
        existing = conn.execute(
            "SELECT id, username, role, auth_provider, is_active, created_at FROM users WHERE username = ?",
            (username,),
        ).fetchone()
        if existing is None:
            raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Usuario nao encontrado.")

        updates: list[str] = []
        params: list[object] = []
        changed_fields: list[str] = []

        if body.role is not None:
            updates.append("role = ?")
            params.append(body.role)
            changed_fields.append("role")
        if body.is_active is not None:
            if existing["username"].lower() == admin.username.lower() and not body.is_active:
                raise HTTPException(
                    status_code=status.HTTP_400_BAD_REQUEST,
                    detail="Nao e permitido desativar o proprio usuario administrador.",
                )
            updates.append("is_active = ?")
            params.append(1 if body.is_active else 0)
            changed_fields.append("is_active")
        if body.password is not None:
            updates.append("password_hash = ?")
            params.append(hash_password(body.password))
            changed_fields.append("password")

        if updates:
            params.append(existing["id"])
            conn.execute(
                f"UPDATE users SET {', '.join(updates)} WHERE id = ?",
                params,
            )
            record_audit(
                conn,
                username=admin.username,
                action="user_updated",
                resource=f"user:{existing['username']}",
                details={"fields": changed_fields},
                ip_address=get_client_ip(request),
            )

        updated = conn.execute(
            "SELECT id, username, role, auth_provider, is_active, created_at FROM users WHERE id = ?",
            (existing["id"],),
        ).fetchone()

    assert updated is not None
    return _row_to_user(updated)


@router.get("/api/audit", response_model=list[AuditLogPublic], tags=["audit"])
def list_audit_logs(
    limit: int = Query(default=100, ge=1, le=500),
    action: str | None = Query(default=None),
    username: str | None = Query(default=None),
    _admin: AuthenticatedUser = Depends(require_admin),
    settings: Settings = Depends(get_app_settings),
) -> list[AuditLogPublic]:
    clauses: list[str] = []
    params: list[object] = []
    if action:
        clauses.append("action = ?")
        params.append(action)
    if username:
        clauses.append("username = ?")
        params.append(username)

    where_sql = f"WHERE {' AND '.join(clauses)}" if clauses else ""
    params.append(limit)

    with get_connection(settings.db_path) as conn:
        rows = conn.execute(
            f"""
            SELECT id, timestamp, username, action, resource, details_json, ip_address
            FROM audit_logs
            {where_sql}
            ORDER BY id DESC
            LIMIT ?
            """,
            params,
        ).fetchall()

    return [
        AuditLogPublic(
            id=row["id"],
            timestamp=row["timestamp"],
            username=row["username"],
            action=row["action"],
            resource=row["resource"],
            details=json.loads(row["details_json"]) if row["details_json"] else None,
            ip_address=row["ip_address"],
        )
        for row in rows
    ]
