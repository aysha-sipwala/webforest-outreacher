"""Tester pass for ticket B0: gaps not covered by the rest of the suite.

Startup and database cases run a real `uvicorn app.main:app` process from a throwaway
copy of the app, so backend/.env and backend/data are never read or written by them.
Only loopback connections are made.
"""

import http.client
import json
import os
import shutil
import socket
import sqlite3
import stat
import subprocess
import sys
import time
import uuid
from contextlib import closing
from pathlib import Path

import pytest

from app.config import Settings

APP_SOURCE = Path(__file__).resolve().parent.parent / "app"
LATEST = len(list((APP_SOURCE / "migrations").glob("*.sql")))
FRONTEND = "http://localhost:3000"
SECRET = "SECRET-MARKER-7f3a"
GOOD_ENV = (
    f'SENDER_NAME="Test Sender"\nAPP_NAME=TestApp\n'
    f"TINYFISH_API_KEY={SECRET}\nPAGESPEED_API_KEY={SECRET}\n"
)
TABLES = (
    "audits pages findings contacts email_candidates templates drafts suppression "
    "event_log prior_contacts replies app_state"
).split()


# --- helpers ---------------------------------------------------------------


def make_backend(root, env=GOOD_ENV):
    backend = root / "backend"
    shutil.copytree(APP_SOURCE, backend / "app", ignore=shutil.ignore_patterns("__pycache__"))
    if env is not None:
        (backend / ".env").write_bytes(env if isinstance(env, bytes) else env.encode())
    return backend


def free_port():
    with socket.socket() as sock:
        sock.bind(("127.0.0.1", 0))
        return sock.getsockname()[1]


class Server:
    def __init__(self, backend, target="app.main:app"):
        self.port = free_port()
        self.log_path = backend / "server.log"
        env = {k: v for k, v in os.environ.items() if k.lower() not in Settings.model_fields}
        env |= {"PYTHONDONTWRITEBYTECODE": "1", "PYTHONIOENCODING": "utf-8"}
        with open(self.log_path, "wb") as log:
            self.process = subprocess.Popen(
                [sys.executable, "-m", "uvicorn", target, "--host", "127.0.0.1",
                 "--port", str(self.port)],
                cwd=backend, env=env, stdout=log, stderr=subprocess.STDOUT,
            )
        deadline = time.monotonic() + 30
        self.started = False
        while time.monotonic() < deadline:
            if "Uvicorn running on" in self.log:
                self.started = True
                break
            if self.process.poll() is not None:
                break
            time.sleep(0.05)

    @property
    def log(self):
        return self.log_path.read_text(encoding="utf-8", errors="replace")

    def request(self, method, path, headers=None):
        """Send exactly these headers: Host is not added unless given."""
        conn = http.client.HTTPConnection("127.0.0.1", self.port, timeout=10)
        try:
            conn.putrequest(method, path, skip_host=True, skip_accept_encoding=True)
            headers = [("Host", f"127.0.0.1:{self.port}")] if headers is None else headers
            for name, value in headers:
                conn.putheader(name, value)
            conn.endheaders()
            response = conn.getresponse()
            return response.status, dict((k.lower(), v) for k, v in response.getheaders()), (
                response.read().decode("utf-8", errors="replace")
            )
        finally:
            conn.close()

    def stop(self):
        if self.process.poll() is None:
            self.process.kill()
        self.process.wait(10)


# --- startup failures ------------------------------------------------------


def edit(backend, name, old, new):
    path = backend / "app" / "config_files" / name
    text = path.read_text(encoding="utf-8")
    assert old in text, f"test is out of date: {old!r} not in {name}"
    path.write_text(text.replace(old, new, 1), encoding="utf-8")


def regions(old, new):
    return {"change": lambda b: edit(b, "regions.yaml", old, new)}


# case -> (setup, text the message must contain)
STARTUP_CASES = {
    "missing_env_file": ({"env": None}, "SENDER_NAME is missing or empty"),
    "missing_sender_name": ({"env": "APP_NAME=x\n"}, "SENDER_NAME is missing or empty"),
    "missing_app_name": ({"env": 'SENDER_NAME="Test Sender"\n'}, "APP_NAME is missing"),
    "empty_app_name": ({"env": 'SENDER_NAME="Test Sender"\nAPP_NAME=\n'}, "APP_NAME is missing"),
    "placeholder_app_name": (
        {"env": 'SENDER_NAME="Test Sender"\nAPP_NAME=[APP_NAME]\n'}, "still [APP_NAME]"
    ),
    "yaml_bad_syntax": (regions("regions:\n", "regions: [\n"), "regions.yaml"),
    "yaml_missing_field": (regions("    require_extra_confirm: false\n", ""), "require_extra_confirm"),
    "yaml_wrong_type": (regions("workweek: [mon, tue, wed, thu, fri]", "workweek: 5"), "workweek"),
    "yaml_unquoted_end_time": (regions('end: "17:00"', "end: 17:00"), "send_window"),
    "yaml_unquoted_no_code": (regions("  other:\n", "  no:\n"), "regions.yaml"),
    "yaml_impossible_date": (regions("name: UAE", "name: 2026-02-30"), "regions.yaml"),
    "yaml_folder_as_timezone": (regions("timezone: Asia/Dubai", "timezone: Europe"), "time zone"),
    "unknown_default_region": ({"env": GOOD_ENV + "DEFAULT_REGION=zz\n"}, "DEFAULT_REGION"),
    "default_region_removed": (regions("  uae:\n", "  uae2:\n"), "DEFAULT_REGION"),
    "missing_regions_yaml": (
        {"change": lambda b: (b / "app" / "config_files" / "regions.yaml").unlink()},
        "regions.yaml",
    ),
    "missing_email_providers_yaml": (
        {"change": lambda b: (b / "app" / "config_files" / "email_providers.yaml").unlink()},
        "email_providers.yaml",
    ),
    "missing_finding_texts_yaml": (
        {"change": lambda b: (b / "app" / "config_files" / "finding_texts.yaml").unlink()},
        "finding_texts.yaml",
    ),
    "finding_texts_bad_syntax": (
        {"change": lambda b: edit(b, "finding_texts.yaml", "findings:\n", "findings: [\n")},
        "finding_texts.yaml",
    ),
    "finding_texts_label_too_long": (
        {"change": lambda b: edit(
            b, "finding_texts.yaml", "'Missing page title'", "'one two three four five six seven'"
        )},
        "label must be 2-6 words",
    ),
    "finding_texts_detail_too_long": (
        {"change": lambda b: edit(
            b, "finding_texts.yaml", "'No sitemap file was found; one helps Google discover every page.'",
            "'" + " ".join(["word"] * 16) + "'",
        )},
        "detail must be 1-15 words",
    ),
    "finding_texts_unknown_key": (
        {"change": lambda b: edit(
            b, "finding_texts.yaml", "    email_label: 'No sitemap found'\n",
            "    email_label: 'No sitemap found'\n    colour: red\n",
        )},
        "finding_texts.yaml",
    ),
    "finding_texts_code_missing": (
        {"change": lambda b: edit(
            b, "finding_texts.yaml",
            "  SEO_NO_ROBOTS:\n    email_label: 'No robots.txt file'\n"
            "    email_detail: 'No robots.txt was found; adding one guides search engine crawlers.'\n",
            "",
        )},
        "SEO_NO_ROBOTS",
    ),
    "finding_texts_unsupported_placeholder": (
        {"change": lambda b: edit(
            b, "finding_texts.yaml", "'Homepage has no H1 heading;", "'Homepage has {count} H1 headings;"
        )},
        "SEO_NO_H1 email_detail uses {count}, which SEO_NO_H1 does not provide",
    ),
    "finding_texts_misspelt_placeholder": (
        {"change": lambda b: edit(b, "finding_texts.yaml", "{percent}%", "{persent}%")},
        "SEO_MISSING_ALT email_detail uses {persent}",
    ),
    "finding_texts_stray_brace": (
        {"change": lambda b: edit(b, "finding_texts.yaml", "{percent}%", "{percent%")},
        "SEO_MISSING_ALT email_detail has a stray brace",
    ),
    "finding_texts_design_code_missing": (
        {"change": lambda b: edit(
            b, "finding_texts.yaml",
            "  DESIGN_NO_HTTPS:" + chr(10) + "    email_label: 'No secure HTTPS'" + chr(10)
            + "    email_detail: 'The site opens over insecure http; HTTPS builds visitor trust.'" + chr(10),
            "",
        )},
        "DESIGN_NO_HTTPS",
    ),
    "finding_texts_design_unsupported_placeholder": (
        {"change": lambda b: edit(
            b, "finding_texts.yaml", "'The site opens over insecure http;", "'{count} pages open over insecure http;"
        )},
        "DESIGN_NO_HTTPS email_detail uses {count}, which DESIGN_NO_HTTPS does not provide",
    ),
    "finding_texts_design_misspelt_placeholder": (
        {"change": lambda b: edit(b, "finding_texts.yaml", "{limit_kb} KB", "{limit} KB")},
        "DESIGN_HEAVY_IMAGES email_detail uses {limit}",
    ),
    "env_bad_number": ({"env": GOOD_ENV + "DAILY_SEND_CAP=forty\n"}, "daily_send_cap"),
    # Windows PowerShell 5.1's `>` and Out-File can write UTF-16.
    "env_saved_as_utf16": ({"env": GOOD_ENV.encode("utf-16")}, ".env"),
}


@pytest.fixture(scope="module")
def startup(tmp_path_factory):
    results = {}

    def run(case):
        if case not in results:
            setup, _ = STARTUP_CASES[case]
            backend = make_backend(tmp_path_factory.mktemp(case), env=setup.get("env", GOOD_ENV))
            if "change" in setup:
                setup["change"](backend)
            server = Server(backend)
            server.stop()
            results[case] = (server.started, server.process.returncode, server.log, backend)
        return results[case]

    return run


def error_message(log):
    """The error text alone, without traceback frames or the source lines they quote."""
    noise = ("INFO", "ERROR:    Traceback", "Traceback", "During", "The above",
             "ERROR:    Application")
    return "\n".join(l for l in log.splitlines() if l[:1].strip() and not l.startswith(noise))


@pytest.mark.parametrize("case", STARTUP_CASES)
def test_startup_refuses_and_names_the_problem(startup, case):
    started, code, log, _ = startup(case)
    assert not started and code != 0, log
    assert SECRET not in log
    message = error_message(log)
    assert STARTUP_CASES[case][1] in message, message


@pytest.mark.parametrize("case", STARTUP_CASES)
def test_startup_failure_shows_no_stack_trace(startup, case):
    _, _, log, _ = startup(case)
    assert "Traceback (most recent call last)" not in log, f"{len(log.splitlines())} log lines"


# --- database --------------------------------------------------------------


def seed(db_path):
    """One row in every table, written with plain sqlite3."""
    with closing(sqlite3.connect(db_path)) as conn:
        for table in TABLES:
            add_row(conn, table)
        conn.commit()


def dump(db_path):
    with closing(sqlite3.connect(db_path)) as conn:
        return {t: conn.execute(f"SELECT * FROM {t} ORDER BY 1").fetchall() for t in TABLES}


def run_once(backend):
    server = Server(backend)
    server.stop()
    return server


def migrated_backend(tmp_path):
    backend = make_backend(tmp_path)
    server = run_once(backend)
    assert server.started, server.log
    return backend, backend / "data" / "app.db"


def test_fresh_start_creates_data_folder_and_all_tables(tmp_path):
    _, db = migrated_backend(tmp_path)
    with closing(sqlite3.connect(db)) as conn:
        names = {r[0] for r in conn.execute("SELECT name FROM sqlite_master WHERE type='table'")}
        assert conn.execute("PRAGMA user_version").fetchone()[0] == LATEST
    assert names == set(TABLES)


def test_restarts_keep_every_row_in_every_table(tmp_path):
    backend, db = migrated_backend(tmp_path)
    seed(db)
    before = dump(db)
    assert all(before.values())
    for _ in range(2):
        assert run_once(backend).started  # stop() is a hard kill, like closing the window
    assert dump(db) == before


def assert_clear_database_error(server):
    log = server.log
    assert not server.started, "server started and reported nothing"
    assert "Traceback (most recent call last)" not in log, log[-600:]
    assert "database" in log.lower()


@pytest.mark.parametrize("fresh", [True, False], ids=["fresh_db", "existing_db"])
def test_exclusively_locked_database_gives_a_clear_error(tmp_path, fresh):
    if fresh:
        backend = make_backend(tmp_path)
        db = backend / "data" / "app.db"
        db.parent.mkdir()
    else:
        backend, db = migrated_backend(tmp_path)
    with closing(sqlite3.connect(db)) as holder:
        holder.execute("BEGIN EXCLUSIVE")
        server = run_once(backend)
    assert_clear_database_error(server)


@pytest.mark.parametrize("fresh", [True, False], ids=["fresh_db", "existing_db"])
def test_read_only_database_gives_a_clear_error(tmp_path, fresh):
    if fresh:
        backend = make_backend(tmp_path)
        db = backend / "data" / "app.db"
        db.parent.mkdir()
        db.touch()
    else:
        backend, db = migrated_backend(tmp_path)
    os.chmod(db, stat.S_IREAD)
    try:
        server = run_once(backend)
        assert_clear_database_error(server)
    finally:
        os.chmod(db, stat.S_IREAD | stat.S_IWRITE)


def test_corrupt_database_gives_a_clear_error(tmp_path):
    backend = make_backend(tmp_path)
    (backend / "data").mkdir()
    (backend / "data" / "app.db").write_bytes(b"this is not a database" * 100)
    assert_clear_database_error(run_once(backend))


def test_newer_database_is_refused_ki4(tmp_path):
    backend, db = migrated_backend(tmp_path)
    with closing(sqlite3.connect(db)) as conn:
        conn.execute("DROP TABLE app_state")  # a newer schema the old code doesn't know
        conn.execute("PRAGMA user_version = 99")
        conn.commit()
    before = db.read_bytes()
    server = run_once(backend)
    assert_clear_database_error(server)
    assert server.process.returncode != 0
    assert "schema version is 99" in server.log
    assert f"latest migration ({LATEST})" in server.log
    assert db.read_bytes() == before  # left alone


# --- security and leaks, against a real server -----------------------------

CRASH_MODULE = """
from app.config import BACKEND_DIR
from app.main import app

@app.get("/_test/crash")
def crash():
    raise RuntimeError(f"{BACKEND_DIR / 'data' / 'app.db'} key=SECRET-MARKER-7f3a")

@app.get("/_test/number")
def number(value: int):
    return value
"""


@pytest.fixture(scope="module")
def live(tmp_path_factory):
    backend = make_backend(tmp_path_factory.mktemp("live"))
    (backend / "crash_app.py").write_text(CRASH_MODULE, encoding="utf-8")
    server = Server(backend, "crash_app:app")
    assert server.started, server.log
    server.backend = backend
    yield server
    server.stop()


@pytest.mark.parametrize(
    "host",
    ["evil.example", "evil.example:8000", "127.0.0.1.evil.example", "localhost.evil.example",
     "localhost.", "0.0.0.0:8000", "[::1]:8000", "192.168.1.5", "evil.example@127.0.0.1", ""],
)
@pytest.mark.parametrize("method", ["GET", "POST"])
def test_foreign_host_is_400(live, method, host):
    status, _, body = live.request(method, "/health", [("Host", host)])
    assert (status, json.loads(body)["error"]["code"]) == (400, "host_not_allowed")


def test_request_with_no_host_header_is_refused(live):
    assert live.request("GET", "/health", [])[0] == 400


def test_a_second_foreign_host_header_is_refused(live):
    headers = [("Host", "localhost"), ("Host", "evil.example")]
    assert live.request("GET", "/health", headers)[0] == 400


@pytest.mark.parametrize("host", ["localhost", "localhost:8000", "LOCALHOST:8000", "127.0.0.1"])
def test_local_host_is_200(live, host):
    assert live.request("GET", "/health", [("Host", host)])[0] == 200


ORIGINS = {
    # label: (Origin header or None, GET status, mutating status, CORS header on GET)
    "frontend": (FRONTEND, 200, 405, FRONTEND),
    "none_curl": (None, 200, 405, None),
    "foreign": ("http://evil.example", 200, 403, None),
    "null": ("null", 200, 403, None),
    "empty": ("", 200, 403, None),
    "trailing_slash": (FRONTEND + "/", 200, 403, None),
    "https": ("https://localhost:3000", 200, 403, None),
    "swagger_ki5": ("http://127.0.0.1:8000", 200, 403, None),
}


@pytest.mark.parametrize("label", ORIGINS)
def test_origin_matrix(live, label):
    origin, get_status, write_status, allow = ORIGINS[label]
    headers = [("Host", "localhost")] + ([("Origin", origin)] if origin is not None else [])
    status, response_headers, _ = live.request("GET", "/health", headers)
    assert (status, response_headers.get("access-control-allow-origin")) == (get_status, allow)
    for method in ["POST", "PUT", "PATCH", "DELETE"]:
        assert live.request(method, "/health", headers)[0] == write_status, method


def preflight(live, origin):
    return live.request(
        "OPTIONS", "/health",
        [("Host", "localhost"), ("Origin", origin), ("Access-Control-Request-Method", "POST")],
    )


@pytest.mark.parametrize("origin", ["http://evil.example", "null"])
def test_foreign_preflight_is_refused(live, origin):
    status, headers, _ = preflight(live, origin)
    assert status == 400 and "access-control-allow-origin" not in headers


@pytest.mark.xfail(reason="KI-8", strict=True)
def test_refused_preflight_uses_the_one_error_shape(live):
    """Section 9: every non-2xx response is {"error": {...}}."""
    _, _, body = preflight(live, "http://evil.example")
    assert body.startswith('{"error"'), repr(body)


def test_health_shape_and_values(live):
    status, headers, body = live.request("GET", "/health?x=1")
    assert status == 200 and headers["content-type"] == "application/json"
    data = json.loads(body)
    assert data == {"status": "ok", "gmail_connected": False, "last_optout_check_at": None}
    assert data["gmail_connected"] is False


@pytest.mark.parametrize(
    ("method", "path", "headers", "status"),
    [
        ("GET", "/health", None, 200),
        ("GET", "/missing", None, 404),
        ("GET", "/..%2f..%2f.env", None, 404),
        ("GET", "/data/app.db", None, 404),
        ("GET", "/.env", None, 404),
        ("POST", "/health", None, 405),
        ("GET", "/health", [("Host", "evil.example")], 400),
        ("POST", "/health", [("Host", "localhost"), ("Origin", "null")], 403),
        ("GET", "/_test/number?value=SECRET-MARKER-7f3a", None, 422),
        ("GET", "/_test/crash", None, 500),
        ("GET", "/openapi.json", None, 200),
        ("GET", "/docs", None, 200),
        ("GET", "/redoc", None, 200),
    ],
)
def test_no_secret_or_path_leaks(live, method, path, headers, status):
    got, response_headers, body = live.request(method, path, headers)
    assert got == status
    text = (body + json.dumps(response_headers)).lower()
    banned = [SECRET, str(live.backend), live.backend.as_posix(), "app.db", "traceback",
              "runtimeerror", "client_secret", "token.json", "test sender", "site-packages"]
    assert [word for word in banned if word.lower() in text] == []


# --- constraints, enforced by SQLite itself --------------------------------

# Spec Section 8, typed in independently of the migration.
ENUMS = {
    ("audits", "status"): "queued crawling analyzing finding_contact completed failed",
    ("audits", "outreach_status"): "new skipped sent bounced replied not_interested",
    ("pages", "fetched_via"): "tinyfish httpx",
    ("findings", "category"): "design seo",
    ("findings", "severity"): "high medium low",
    ("contacts", "source_type"): "site_page schema_jsonld search_result manual",
    ("email_candidates", "confidence"): "verified likely guess generic",
    ("email_candidates", "method"): "found_on_site pattern_guess smtp_verified generic_fallback manual",
    ("drafts", "status"): "draft sent failed",
    ("suppression", "type"): "email domain",
    ("suppression", "reason"): "unsubscribed bounced manual",
    ("event_log", "event_type"): "audit_started audit_completed audit_failed fetch_fallback "
    "email_sent send_blocked send_blocked_cap send_failed opt_out_detected opt_out_check_failed "
    "history_imported contact_deleted crawl_time_budget_reached no_internal_links_found",
    ("replies", "classification"): "opt_out needs_review",
}


def add_row(conn, table):
    """Insert a valid row. Foreign keys are off here: only the CHECKs are under test."""
    row = {}
    for _, name, kind, notnull, default, pk in conn.execute(f"PRAGMA table_info({table})"):
        if (notnull or pk) and default is None:
            row[name] = 1 if kind == "INTEGER" else str(uuid.uuid4())
        if (table, name) in ENUMS:
            row[name] = ENUMS[(table, name)].split()[0]
    if table == "contacts":
        row["source_type"] = "manual"
    marks = ", ".join("?" * len(row))
    conn.execute(f"INSERT INTO {table} ({', '.join(row)}) VALUES ({marks})", list(row.values()))


@pytest.fixture(scope="module")
def schema_db(tmp_path_factory):
    _, db = migrated_backend(tmp_path_factory.mktemp("schema"))
    return db


@pytest.mark.parametrize(("table", "column"), ENUMS)
def test_database_rejects_bad_enum_values_on_insert_and_update(schema_db, table, column):
    good = ENUMS[(table, column)].split()[0]
    bad_values = ["bogus", "", good.upper(), good + " ", " " + good, good.encode(), 0, None]
    with closing(sqlite3.connect(schema_db)) as conn:  # not the app's connect()
        add_row(conn, table)
        for bad in bad_values:
            with pytest.raises(sqlite3.IntegrityError):
                conn.execute(f"UPDATE {table} SET {column} = ?", [bad])
            columns = [r[1] for r in conn.execute(f"PRAGMA table_info({table})")]
            select = ", ".join("?" if c == column else "lower(hex(randomblob(8)))" if c in
                               ("id", "value", "gmail_message_id") else c for c in columns)
            with pytest.raises(sqlite3.IntegrityError):
                conn.execute(
                    f"INSERT INTO {table} ({', '.join(columns)}) "
                    f"SELECT {select} FROM {table} LIMIT 1", [bad]
                )


@pytest.mark.parametrize(("table", "column"), [("pages", "blocked"), ("templates", "is_default")])
def test_database_rejects_bad_booleans(schema_db, table, column):
    with closing(sqlite3.connect(schema_db)) as conn:
        add_row(conn, table)
        for bad in [2, -1, "yes", None]:
            with pytest.raises(sqlite3.IntegrityError):
                conn.execute(f"UPDATE {table} SET {column} = ?", [bad])
