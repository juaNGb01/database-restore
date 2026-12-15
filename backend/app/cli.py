from __future__ import annotations

import argparse
import getpass
import sqlite3
import sys

from app.config import get_settings
from app.database import get_connection, init_db, utc_now_iso
from app.security import hash_password


def cmd_create_user(args: argparse.Namespace) -> int:
    settings = get_settings()
    init_db(settings.db_path)

    password = args.password
    if not password:
        password = getpass.getpass(f"Senha para '{args.username}': ")
        confirm = getpass.getpass("Confirme a senha: ")
        if password != confirm:
            print("ERRO: As senhas nao conferem.", file=sys.stderr)
            return 1

    if len(password) < 8:
        print("ERRO: A senha deve ter no minimo 8 caracteres.", file=sys.stderr)
        return 1

    with get_connection(settings.db_path) as conn:
        try:
            conn.execute(
                """
                INSERT INTO users (username, password_hash, role, auth_provider, is_active, created_at)
                VALUES (?, ?, ?, 'local', 1, ?)
                """,
                (args.username.strip(), hash_password(password), args.role, utc_now_iso()),
            )
        except sqlite3.IntegrityError:
            print(f"ERRO: Usuario '{args.username}' ja existe.", file=sys.stderr)
            return 1

    print(f"Usuario '{args.username}' ({args.role}) criado com sucesso em {settings.db_path}.")
    return 0


def main() -> int:
    parser = argparse.ArgumentParser(description="CLI administrativa do backend Restore DB2")
    subparsers = parser.add_subparsers(dest="command", required=True)

    create_parser = subparsers.add_parser("create-user", help="Cria usuario local no SQLite")
    create_parser.add_argument("--username", required=True, help="Nome de login do usuario")
    create_parser.add_argument(
        "--role",
        choices=["admin", "operator"],
        default="admin",
        help="Papel do usuario (padrao: admin)",
    )
    create_parser.add_argument(
        "--password",
        default=None,
        help="Senha (se omitida, sera solicitada de forma interativa sem eco)",
    )
    create_parser.set_defaults(func=cmd_create_user)

    args = parser.parse_args()
    return args.func(args)


if __name__ == "__main__":
    raise SystemExit(main())
