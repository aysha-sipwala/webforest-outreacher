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


class MigrationError(RuntimeError):
    """The migration files and the database don't fit together."""


class DamagedDatabaseError(RuntimeError):
    """PRAGMA integrity_check found problems."""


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
            raise MigrationError(f"Bad migration file name: {path.name}")
        found.append((int(match.group(1)), path))
    if [version for version, _ in found] != list(range(1, len(found) + 1)):
        raise MigrationError("Migrations must be numbered 001, 002, ... with no gaps or repeats")
    return found


def _check_foreign_keys(conn: sqlite3.Connection, migration: str) -> None:
    tables = [
        row["name"]
        for row in conn.execute("SELECT name FROM sqlite_master WHERE type = 'table'").fetchall()
    ]
    known = {name.lower() for name in tables}
    # foreign_key_check misses a reference to a dropped table while the child is empty.
    problems = [
        f"{table} references missing table {key['table']}"
        for table in tables
        for key in conn.execute(f'PRAGMA foreign_key_list("{table}")').fetchall()
        if key["table"].lower() not in known
    ]
    problems += [
        f"{row['table']} row {row['rowid']} has no matching row in {row['parent']}"
        for row in conn.execute("PRAGMA foreign_key_check").fetchall()
    ]
    if problems:
        raise MigrationError(
            f"Migration {migration} breaks foreign keys and was rolled back: "
            + "; ".join(problems[:5])
        )


def run_migrations(db_path: Path = DB_PATH, migrations_dir: Path = MIGRATIONS_DIR) -> int:
    """Apply migrations newer than PRAGMA user_version. Returns the resulting version.

    Each file is applied in its own transaction, so a failing one leaves no trace.
    Migration files must not contain BEGIN or COMMIT.

    Foreign keys are off while migrating, as SQLite requires for rebuilding a table:
    with them on, dropping a parent table silently deletes its child rows. They are
    checked before each commit instead. ON DELETE rules don't fire in a migration.
    """
    migrations = _find_migrations(migrations_dir)
    with closing(connect(db_path)) as conn:
        # Must be set outside a transaction, or SQLite ignores it.
        conn.execute("PRAGMA foreign_keys = OFF")
        current = conn.execute("PRAGMA user_version").fetchone()[0]
        latest = len(migrations)
        if current > latest:
            raise MigrationError(
                f"Its schema version is {current}, newer than this code's latest migration "
                f"({latest}). Update the code (git pull). Don't delete the database."
            )
        for version, path in migrations:
            if version <= current:
                continue
            sql = path.read_text(encoding="utf-8")
            try:
                conn.executescript(f"BEGIN;\n{sql}\n;")  # leaves the transaction open
                _check_foreign_keys(conn, path.name)
                conn.execute(f"PRAGMA user_version = {version}")
                conn.commit()
            except Exception:
                conn.rollback()
                raise
            current = version
    return current


def check_database(db_path: Path = DB_PATH) -> int:
    """Migrate, and prove the database is sound and writable. Returns the schema version."""
    with closing(connect(db_path)) as conn:
        # Before migrating: don't alter a damaged file.
        # Not quick_check: that skips whether indexes match their tables, and a stale
        # suppression index would let a suppressed address through.
        result = conn.execute("PRAGMA integrity_check").fetchone()[0]
        if result != "ok":
            raise DamagedDatabaseError(f"integrity check failed ({result})")
    version = run_migrations(db_path)
    with closing(connect(db_path)) as conn:
        try:
            # A real write, then undone. A read-only or locked file fails here.
            conn.execute("BEGIN IMMEDIATE")
            conn.execute("CREATE TABLE _startup_write_test (x)")
        finally:
            conn.rollback()
    return version
