"""The parts of the startup pre-flight that test_b0_tester.py doesn't assert."""

import shutil
import sqlite3
import subprocess
from contextlib import closing
from pathlib import Path

import pytest
from test_b0_tester import (
    GOOD_ENV,
    SECRET,
    STARTUP_CASES,
    make_backend,
    migrated_backend,
    run_once,
)

from app import preflight
from app.config import ConfigError


def assert_one_line(server):
    assert not server.started and server.process.returncode != 0, server.log
    lines = server.log.strip().splitlines()
    assert len(lines) == 1, server.log
    assert lines[0].startswith("Startup failed: ")
    assert SECRET not in lines[0]
    return lines[0]


@pytest.mark.parametrize("case", STARTUP_CASES)
def test_config_failure_prints_exactly_one_line(tmp_path, case):
    setup, _ = STARTUP_CASES[case]
    backend = make_backend(tmp_path, env=setup.get("env", GOOD_ENV))
    if "change" in setup:
        setup["change"](backend)
    assert_one_line(run_once(backend))
    assert not (backend / "data" / "logs").exists()  # known problems need no traceback


def break_with_a_bug(backend):
    """Make the pre-flight hit an error nothing expects."""
    path = backend / "app" / "preflight.py"
    code = path.read_text(encoding="utf-8")
    line = "free_email_domains = load_email_providers()"
    assert line in code
    path.write_text(code.replace(line, 'raise TypeError("first line\\nsecond line.")'), "utf-8")


def add_migration(backend, sql):
    migrations = backend / "app" / "migrations"
    number = len(list(migrations.glob("*.sql"))) + 1  # after the real ones
    (migrations / f"{number:03d}_broken.sql").write_text(sql, "utf-8")


def break_with_bad_migration_sql(backend):
    add_migration(backend, "THIS IS NOT SQL;")


def break_with_duplicate_column(backend):
    # "blocked" contains "locked": matching on words called this a locked database.
    add_migration(backend, "ALTER TABLE pages ADD COLUMN blocked INTEGER;")


def break_with_malformed_json(backend):
    # "malformed" is also what SQLite says about a corrupt file.
    add_migration(backend, "SELECT json('{not json');")


@pytest.mark.parametrize(
    ("break_it", "summary"),
    [
        (break_with_a_bug, "TypeError: first line second line"),
        (break_with_bad_migration_sql, 'OperationalError: near "THIS": syntax error'),
        (break_with_duplicate_column, "OperationalError: duplicate column name: blocked"),
        (break_with_malformed_json, "OperationalError: malformed JSON"),
    ],
    ids=["code_bug", "bad_migration_sql", "duplicate_column", "malformed_json"],
)
def test_unexpected_error_prints_one_line_and_logs_the_traceback(tmp_path, break_it, summary):
    backend = make_backend(tmp_path)
    break_it(backend)

    server = run_once(backend)

    assert not server.started and server.process.returncode != 0
    assert server.log.strip().splitlines() == [
        f"Unexpected startup error: {summary}. "
        "Full details in backend/data/logs/startup.log"
    ]
    log = (backend / "data" / "logs" / "startup.log").read_text(encoding="utf-8")
    assert "Traceback (most recent call last)" in log
    assert summary.split(":")[0] in log
    assert SECRET not in log

    run_once(backend)  # a second failure is added, not written over the first
    log = (backend / "data" / "logs" / "startup.log").read_text(encoding="utf-8")
    assert log.count("Traceback (most recent call last)") == 2


def test_unwritable_startup_log_still_gives_one_line(tmp_path):
    backend = make_backend(tmp_path)
    break_with_a_bug(backend)
    (backend / "data").mkdir()
    (backend / "data" / "logs").write_text("a file where the folder should be", "utf-8")

    server = run_once(backend)

    [line] = server.log.strip().splitlines()
    assert line.startswith("Unexpected startup error: TypeError")
    assert "Could not write backend/data/logs/startup.log" in line


@pytest.mark.skipif(not shutil.which("git"), reason="git is not installed")
def test_startup_log_is_gitignored():
    repo = Path(__file__).resolve().parents[2]
    command = ["git", "check-ignore", "-q", "backend/data/logs/startup.log"]
    assert subprocess.run(command, cwd=repo).returncode == 0


@pytest.mark.parametrize("encoding", ["utf-16", "utf-16-le"], ids=["with_bom", "without_bom"])
def test_utf16_env_file_says_how_to_fix_it(tmp_path, encoding):
    line = assert_one_line(run_once(make_backend(tmp_path, env=GOOD_ENV.encode(encoding))))
    assert "backend/.env" in line and "save it as UTF-8" in line


def test_unquoted_no_region_code_is_explained(tmp_path):
    backend = make_backend(tmp_path)
    path = backend / "app" / "config_files" / "regions.yaml"
    path.write_text(path.read_text(encoding="utf-8").replace("  other:\n", "  no:\n"), "utf-8")
    line = assert_one_line(run_once(backend))
    assert "read as False" in line and 'quote the code, e.g. "no":' in line


def test_damaged_page_inside_a_valid_database_is_refused(tmp_path):
    """The file header is intact, so only an integrity check notices."""
    backend, db = migrated_backend(tmp_path)
    with closing(sqlite3.connect(db)) as conn:
        page_size = conn.execute("PRAGMA page_size").fetchone()[0]
        root = conn.execute("SELECT rootpage FROM sqlite_master WHERE name = 'drafts'").fetchone()[0]
    data = bytearray(db.read_bytes())
    data[(root - 1) * page_size : root * page_size] = b"\xff" * page_size
    db.write_bytes(bytes(data))

    line = assert_one_line(run_once(backend))
    assert "database" in line and "Don't delete it" in line


def test_damaged_index_is_refused(tmp_path):
    """An index that no longer matches its table, which quick_check does not notice."""
    backend, db = migrated_backend(tmp_path)
    with closing(sqlite3.connect(db)) as conn:
        conn.execute(
            "INSERT INTO suppression VALUES ('1', 'a@example.com', 'email', 'manual', 'now')"
        )
        conn.commit()
        # Redefine the index over another column without rebuilding its contents.
        conn.execute("PRAGMA writable_schema = ON")
        conn.execute(
            "UPDATE sqlite_master SET sql = 'CREATE INDEX idx_suppression_value "
            "ON suppression (reason)' WHERE name = 'idx_suppression_value'"
        )
        conn.commit()
    with closing(sqlite3.connect(db)) as conn:
        assert conn.execute("PRAGMA quick_check").fetchone()[0] == "ok"

    line = assert_one_line(run_once(backend))
    assert "integrity check failed" in line and "idx_suppression_value" in line
    assert "Restore a backup" in line


def sqlite_error(name, message="some message"):
    error = sqlite3.OperationalError(message)
    if name:
        error.sqlite_errorname = name
    return error


def fail_database_check_with(monkeypatch, error):
    def fail(db_path):
        raise error

    monkeypatch.setattr(preflight, "check_database", fail)


@pytest.mark.parametrize(
    ("name", "fix"),
    [
        ("SQLITE_BUSY", "Close the other copy"),
        ("SQLITE_BUSY_RECOVERY", "Close the other copy"),
        ("SQLITE_LOCKED", "Close the other copy"),
        ("SQLITE_READONLY", "Remove the read-only setting"),
        ("SQLITE_READONLY_DBMOVED", "Remove the read-only setting"),
        ("SQLITE_CORRUPT", "Restore a backup"),
        ("SQLITE_CORRUPT_INDEX", "Restore a backup"),
        ("SQLITE_NOTADB", "Restore a backup"),
        ("SQLITE_CANTOPEN_ISDIR", "can be read and written"),
        ("SQLITE_FULL", "Free some disk space"),
        ("SQLITE_IOERR_SHORT_READ", "Check the disk"),
    ],
)
def test_sqlite_errors_are_classified_by_name(monkeypatch, tmp_path, name, fix):
    fail_database_check_with(monkeypatch, sqlite_error(name))
    with pytest.raises(ConfigError, match=fix):
        preflight._check_database(tmp_path / "app.db")


@pytest.mark.parametrize("name", ["SQLITE_ERROR", "SQLITE_CONSTRAINT_CHECK", None])
def test_the_words_in_the_message_do_not_classify(monkeypatch, tmp_path, name):
    error = sqlite_error(name, "database is locked, readonly and malformed")
    fail_database_check_with(monkeypatch, error)
    with pytest.raises(sqlite3.OperationalError) as raised:
        preflight._check_database(tmp_path / "app.db")
    assert raised.value is error


def test_startup_write_test_leaves_nothing_behind(tmp_path):
    _, db = migrated_backend(tmp_path)
    with closing(sqlite3.connect(db)) as conn:
        names = [row[0] for row in conn.execute("SELECT name FROM sqlite_master")]
    assert "_startup_write_test" not in names
