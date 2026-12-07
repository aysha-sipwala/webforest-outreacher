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


def break_with_bad_migration_sql(backend):
    (backend / "app" / "migrations" / "002_broken.sql").write_text("THIS IS NOT SQL;", "utf-8")


@pytest.mark.parametrize(
    ("break_it", "summary"),
    [
        (break_with_a_bug, "TypeError: first line second line"),
        (break_with_bad_migration_sql, 'OperationalError: near "THIS": syntax error'),
    ],
    ids=["code_bug", "bad_migration_sql"],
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


def test_startup_write_test_leaves_nothing_behind(tmp_path):
    _, db = migrated_backend(tmp_path)
    with closing(sqlite3.connect(db)) as conn:
        names = [row[0] for row in conn.execute("SELECT name FROM sqlite_master")]
    assert "_startup_write_test" not in names
