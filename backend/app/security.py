from __future__ import annotations

import hashlib
import hmac
import secrets
from abc import ABC, abstractmethod
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
from typing import Any

import jwt

from app.config import Settings
from app.database import get_connection, utc_now_iso

SCRYPT_N = 16384
SCRYPT_R = 8
SCRYPT_P = 1
SCRYPT_DKLEN = 32


@dataclass(frozen=True)
class AuthenticatedUser:
    username: str
    role: str
    auth_provider: str = "local"


def hash_password(password: str) -> str:
    """Gera hash seguro com scrypt (stdlib) + salt aleatorio de 16 bytes."""
    salt = secrets.token_bytes(16)
    derived = hashlib.scrypt(
        password.encode("utf-8"),
        salt=salt,
        n=SCRYPT_N,
        r=SCRYPT_R,
        p=SCRYPT_P,
        dklen=SCRYPT_DKLEN,
    )
    return f"scrypt${SCRYPT_N}${SCRYPT_R}${SCRYPT_P}${salt.hex()}${derived.hex()}"


def verify_password(password: str, stored_hash: str) -> bool:
    """Valida senha em tempo constante contra hash scrypt armazenado."""
    try:
        scheme, n_str, r_str, p_str, salt_hex, expected_hex = stored_hash.split("$", 5)
        if scheme != "scrypt":
            return False
        salt = bytes.fromhex(salt_hex)
        expected = bytes.fromhex(expected_hex)
        derived = hashlib.scrypt(
            password.encode("utf-8"),
            salt=salt,
            n=int(n_str),
            r=int(r_str),
            p=int(p_str),
            dklen=len(expected),
        )
        return hmac.compare_digest(derived, expected)
    except (ValueError, TypeError):
        return False


def create_access_token(
    *,
    username: str,
    role: str,
    settings: Settings,
) -> tuple[str, int]:
    """Emite JWT assinado (HS256) e retorna (token, expires_in_seconds)."""
    expires_seconds = settings.jwt_expire_minutes * 60
    now = datetime.now(timezone.utc)
    payload: dict[str, Any] = {
        "sub": username,
        "role": role,
        "iat": int(now.timestamp()),
        "exp": int((now + timedelta(seconds=expires_seconds)).timestamp()),
    }
    token = jwt.encode(payload, settings.jwt_secret, algorithm=settings.jwt_algorithm)
    return token, expires_seconds


def decode_access_token(token: str, settings: Settings) -> dict[str, Any]:
    """Decodifica e valida assinatura/expiracao de um JWT."""
    return jwt.decode(
        token,
        settings.jwt_secret,
        algorithms=[settings.jwt_algorithm],
    )


class AuthProvider(ABC):
    """Interface extensivel de autenticacao (local SQLite hoje, AD/LDAP futuramente)."""

    @abstractmethod
    def authenticate(self, username: str, password: str) -> AuthenticatedUser | None:
        raise NotImplementedError


class LocalAuthProvider(AuthProvider):
    def __init__(self, settings: Settings) -> None:
        self._settings = settings

    def authenticate(self, username: str, password: str) -> AuthenticatedUser | None:
        with get_connection(self._settings.db_path) as conn:
            row = conn.execute(
                """
                SELECT username, password_hash, role, auth_provider, is_active
                FROM users
                WHERE username = ?
                """,
                (username.strip(),),
            ).fetchone()

        if row is None or not row["is_active"]:
            return None
        if not verify_password(password, row["password_hash"]):
            return None

        return AuthenticatedUser(
            username=row["username"],
            role=row["role"],
            auth_provider=row["auth_provider"],
        )


class LdapAuthProvider(AuthProvider):
    """Stub preparado para integracao futura com Active Directory / LDAP."""

    def __init__(self, settings: Settings) -> None:
        self._settings = settings

    def authenticate(self, username: str, password: str) -> AuthenticatedUser | None:
        raise NotImplementedError(
            "Provedor AD/LDAP ainda nao configurado. Utilize RESTORE_API_AUTH_PROVIDER=local "
            "ou implemente o bind LDAP em LdapAuthProvider.authenticate()."
        )


def get_auth_provider(settings: Settings) -> AuthProvider:
    if settings.auth_provider == "ldap":
        return LdapAuthProvider(settings)
    return LocalAuthProvider(settings)


def ensure_bootstrap_admin(settings: Settings) -> None:
    """Cria usuario admin inicial se configurado via variaveis de ambiente e ainda nao existir."""
    if not settings.bootstrap_admin_user or not settings.bootstrap_admin_password:
        return

    username = settings.bootstrap_admin_user.strip()
    with get_connection(settings.db_path) as conn:
        existing = conn.execute(
            "SELECT id FROM users WHERE username = ?",
            (username,),
        ).fetchone()
        if existing is None:
            conn.execute(
                """
                INSERT INTO users (username, password_hash, role, auth_provider, is_active, created_at)
                VALUES (?, ?, 'admin', 'local', 1, ?)
                """,
                (username, hash_password(settings.bootstrap_admin_password), utc_now_iso()),
            )
