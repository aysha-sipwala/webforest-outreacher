"""SQLite connection and a numbered-migration runner (no ORM)."""

import re
import sqlite3
from contextlib import closing
from datetime import datetime, timezone
from pathlib import Path

from app.config import BACKEND_DIR

DATA_DIR = BACKEND_DIR / "data"
DB_PATH = DATA_DIR / "app.db"
MIGRATIONS_DIR = BACKEND_DIR / "app" / "migrations"

_MIGRATION_NAME = re.compile(r"^(\d{3})_\w+\.sql$")


def utc_now() -> str:
    """The one timestamp format used in every table."""
    return datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%S.%fZ")


def connect(db_path: Path = DB_PATH) -> sqlite3.Connection:
    """Open a connection. Use one per request or job, and close it afterwards."""
    db_path.parent.mkdir(parents=True, exist_ok=True)
    # A request may be served by more than one worker thread, one at a time.
    conn = sqlite3.connect(db_path, check_same_thread=False)
    conn.row_factory = sqlite3.Row
    conn.execute("PRAGMA foreign_keys = ON")
    return conn


def _find_migrations(migrations_dir: Path) -> list[tuple[int, Path]]:
    found = []
    for path in sorted(migrations_dir.glob("*.sql")):
        match = _MIGRATION_NAME.match(path.name)
        if not match:
            raise RuntimeError(f"Bad migration file name: {path.name}")
        found.append((int(match.group(1)), path))
    if [version for version, _ in found] != list(range(1, len(found) + 1)):
        raise RuntimeError("Migrations must be numbered 001, 002, ... with no gaps or repeats")
    return found


def run_migrations(db_path: Path = DB_PATH, migrations_dir: Path = MIGRATIONS_DIR) -> int:
    """Apply migrations newer than PRAGMA user_version. Returns the resulting version.

    Each file is applied in its own transaction, so a failing one leaves no trace.
    Migration files must not contain BEGIN or COMMIT.
    """
    migrations = _find_migrations(migrations_dir)
    with closing(connect(db_path)) as conn:
        current = conn.execute("PRAGMA user_version").fetchone()[0]
        for version, path in migrations:
            if version <= current:
                continue
            sql = path.read_text(encoding="utf-8")
            try:
                conn.executescript(
                    f"BEGIN;\n{sql}\n;\nPRAGMA user_version = {version};\nCOMMIT;"
                )
            except sqlite3.Error:
                conn.rollback()
                raise
            current = version
    return current
