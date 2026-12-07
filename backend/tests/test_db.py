import re
import sqlite3
import uuid
from contextlib import closing

import pytest

from app.db import connect, run_migrations, utc_now

# Spec Section 8, column for column. A "?" marks a nullable column.
SCHEMA = {
    "audits": "id input_url domain final_url? region company_name? default_outcome? status error? "
    "pages_crawled pagespeed_mobile? pagespeed_desktop? screenshot_desktop_path? "
    "screenshot_mobile_path? outreach_status created_at updated_at",
    "pages": "id audit_id url http_status? title? meta_description? h1_count? word_count? "
    "fetched_via blocked raw_html_path? created_at",
    "findings": "id audit_id category code severity page_url evidence email_label email_detail "
    "created_at",
    "contacts": "id audit_id full_name? first_name? role? source_type source_url? source_snippet? "
    "rank created_at",
    "email_candidates": "id audit_id contact_id? email confidence method source_url? rank created_at",
    "templates": "id name subject body is_default created_at updated_at",
    "drafts": "id audit_id template_id? contact_id? to_email selected_finding_ids rendered_subject "
    "rendered_body status gmail_message_id? error? created_at sent_at?",
    "suppression": "id value type reason created_at",
    "event_log": "id audit_id? draft_id? event_type detail? created_at",
    "prior_contacts": "id email domain? company_name? status_text sent_at? created_at",
    "replies": "id gmail_message_id gmail_thread_id from_email audit_id? classification "
    "received_at resolved_at? created_at",
    "app_state": "key value updated_at",
}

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
    "history_imported contact_deleted",
    ("replies", "classification"): "opt_out needs_review",
}


@pytest.fixture
def db_path(tmp_path):
    path = tmp_path / "app.db"
    run_migrations(path)
    return path


@pytest.fixture
def conn(db_path):
    with closing(connect(db_path)) as connection:
        yield connection


def insert(conn, table, **overrides):
    """Insert a row with a value for every required column that has no default."""
    row = {}
    for column in conn.execute(f"PRAGMA table_info({table})").fetchall():
        name = column["name"]
        if column["notnull"] and column["dflt_value"] is None:
            row[name] = 1 if column["type"] == "INTEGER" else str(uuid.uuid4())
            if (table, name) in ENUMS:
                row[name] = ENUMS[(table, name)].split()[0]
    if table == "contacts":
        row |= {"source_url": "https://example.com/about", "source_snippet": "Founder"}
    if "audit_id" in row:
        row["audit_id"] = overrides.get("audit_id") or insert(conn, "audits")
    row |= overrides
    columns = ", ".join(row)
    marks = ", ".join("?" for _ in row)
    conn.execute(f"INSERT INTO {table} ({columns}) VALUES ({marks})", list(row.values()))
    return row.get("id")


def value_of(conn, table, column, row_id):
    return conn.execute(f"SELECT {column} FROM {table} WHERE id = ?", [row_id]).fetchone()[0]


def test_all_tables_exist(conn):
    rows = conn.execute("SELECT name FROM sqlite_master WHERE type = 'table'").fetchall()
    assert {row["name"] for row in rows} == set(SCHEMA)


@pytest.mark.parametrize("table", SCHEMA)
def test_table_columns_and_nullability(conn, table):
    expected = {name.rstrip("?"): name.endswith("?") for name in SCHEMA[table].split()}
    actual = {
        column["name"]: not column["notnull"]
        for column in conn.execute(f"PRAGMA table_info({table})").fetchall()
    }
    assert actual == expected


@pytest.mark.parametrize(("table", "column"), ENUMS)
def test_enum_accepts_exactly_the_listed_values(conn, table, column):
    for value in ENUMS[(table, column)].split():
        insert(conn, table, **{column: value})
    with pytest.raises(sqlite3.IntegrityError, match="CHECK"):
        insert(conn, table, **{column: "not_a_value"})


def test_defaults(conn):
    audit = insert(conn, "audits")
    assert value_of(conn, "audits", "status", audit) == "queued"
    assert value_of(conn, "audits", "outreach_status", audit) == "new"
    assert value_of(conn, "audits", "pages_crawled", audit) == 0
    assert value_of(conn, "pages", "blocked", insert(conn, "pages")) == 0
    assert value_of(conn, "templates", "is_default", insert(conn, "templates")) == 0
    assert value_of(conn, "drafts", "status", insert(conn, "drafts")) == "draft"


def test_indexes(conn):
    indexed = set()
    for table in SCHEMA:
        for index in conn.execute(f"PRAGMA index_list({table})").fetchall():
            first = conn.execute(f"PRAGMA index_info({index['name']})").fetchone()
            indexed.add((table, first["name"]))
    expected = {("audits", "domain"), ("prior_contacts", "domain"), ("suppression", "value")}
    expected |= {(table, "audit_id") for table, columns in SCHEMA.items() if "audit_id" in columns}
    assert expected <= indexed


@pytest.mark.parametrize("source_type", ["site_page", "schema_jsonld", "search_result"])
@pytest.mark.parametrize("missing", ["source_url", "source_snippet"])
def test_found_contact_needs_a_source(conn, source_type, missing):
    with pytest.raises(sqlite3.IntegrityError, match="CHECK"):
        insert(conn, "contacts", source_type=source_type, **{missing: None})


def test_manual_contact_needs_no_source(conn):
    insert(conn, "contacts", source_type="manual", source_url=None, source_snippet=None)


def test_rows_cannot_point_at_a_missing_audit(conn):
    with pytest.raises(sqlite3.IntegrityError, match="FOREIGN KEY"):
        insert(conn, "pages", audit_id="no-such-audit")


def test_deleting_an_audit_removes_its_rows(conn):
    audit = insert(conn, "audits")
    children = ["pages", "findings", "contacts", "email_candidates", "drafts"]
    for table in children:
        insert(conn, table, audit_id=audit)
    reply = insert(conn, "replies", audit_id=audit)
    event = insert(conn, "event_log", audit_id=audit)

    conn.execute("DELETE FROM audits WHERE id = ?", [audit])

    for table in children:
        assert conn.execute(f"SELECT COUNT(*) FROM {table}").fetchone()[0] == 0
    assert value_of(conn, "replies", "audit_id", reply) is None
    assert value_of(conn, "event_log", "audit_id", event) == audit


def test_deleting_a_contact_or_template_keeps_drafts_and_emails(conn):
    audit = insert(conn, "audits")
    contact = insert(conn, "contacts", audit_id=audit)
    template = insert(conn, "templates")
    email = insert(conn, "email_candidates", audit_id=audit, contact_id=contact)
    draft = insert(conn, "drafts", audit_id=audit, contact_id=contact, template_id=template)

    conn.execute("DELETE FROM contacts WHERE id = ?", [contact])
    conn.execute("DELETE FROM templates WHERE id = ?", [template])

    assert value_of(conn, "email_candidates", "contact_id", email) is None
    assert value_of(conn, "drafts", "contact_id", draft) is None
    assert value_of(conn, "drafts", "template_id", draft) is None


def test_suppression_is_unique_per_value_and_type(conn):
    insert(conn, "suppression", value="a.com", type="domain")
    insert(conn, "suppression", value="a.com", type="email")
    with pytest.raises(sqlite3.IntegrityError, match="UNIQUE"):
        insert(conn, "suppression", value="a.com", type="domain")


@pytest.mark.parametrize("domain", [None, "acme.com"])
def test_prior_contact_cannot_be_imported_twice(conn, domain):
    insert(conn, "prior_contacts", email="a@gmail.com", domain=domain)
    with pytest.raises(sqlite3.IntegrityError, match="UNIQUE"):
        insert(conn, "prior_contacts", email="a@gmail.com", domain=domain)


def test_one_email_can_have_two_websites(conn):
    insert(conn, "prior_contacts", email="a@gmail.com", domain="one.com")
    insert(conn, "prior_contacts", email="a@gmail.com", domain="two.com")


def test_running_migrations_twice_is_safe(db_path):
    with closing(connect(db_path)) as conn:
        audit = insert(conn, "audits")
        conn.commit()

    assert run_migrations(db_path) == 1
    assert run_migrations(db_path) == 1

    with closing(connect(db_path)) as conn:
        assert conn.execute("PRAGMA user_version").fetchone()[0] == 1
        assert conn.execute("SELECT id FROM audits").fetchone()["id"] == audit


def test_failed_migration_leaves_no_trace(tmp_path):
    migrations = tmp_path / "migrations"
    migrations.mkdir()
    (migrations / "001_ok.sql").write_text("CREATE TABLE kept (a);", encoding="utf-8")
    (migrations / "002_bad.sql").write_text(
        "CREATE TABLE half_done (a);\nTHIS IS NOT SQL;", encoding="utf-8"
    )
    path = tmp_path / "app.db"

    with pytest.raises(sqlite3.OperationalError):
        run_migrations(path, migrations)

    with closing(connect(path)) as conn:
        assert conn.execute("PRAGMA user_version").fetchone()[0] == 1
        tables = {row[0] for row in conn.execute("SELECT name FROM sqlite_master").fetchall()}
    assert tables == {"kept"}


@pytest.mark.parametrize("names", [["002_late.sql"], ["001_a.sql", "001_b.sql"], ["1_a.sql"]])
def test_badly_numbered_migrations_are_refused(tmp_path, names):
    migrations = tmp_path / "migrations"
    migrations.mkdir()
    for name in names:
        (migrations / name).write_text("SELECT 1;", encoding="utf-8")
    with pytest.raises(RuntimeError):
        run_migrations(tmp_path / "app.db", migrations)


def test_timestamp_format():
    assert re.fullmatch(r"\d{4}-\d\d-\d\dT\d\d:\d\d:\d\d\.\d{6}Z", utc_now())
