from __future__ import annotations

from pathlib import Path

DEFAULT_PROTECTED_DBS: frozenset[str] = frozenset(
    {"SAMPLE", "TOOLSDB", "ADMIN", "SYSIBM", "PROD"}
)


def load_protected_dbs(protected_file: Path) -> set[str]:
    """Combina a lista padrao com entradas de /db2/scripts/protected_dbs.conf."""
    protected = set(DEFAULT_PROTECTED_DBS)
    if protected_file.is_file():
        try:
            for raw_line in protected_file.read_text(encoding="utf-8").splitlines():
                cleaned = raw_line.split("#", 1)[0].strip().upper()
                if cleaned:
                    protected.add(cleaned)
        except OSError:
            pass
    return protected


def is_protected_db(db_name: str, protected_file: Path) -> bool:
    return db_name.strip().upper() in load_protected_dbs(protected_file)
