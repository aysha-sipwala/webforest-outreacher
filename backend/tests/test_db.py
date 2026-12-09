import re
import shutil
import sqlite3
import uuid
from contextlib import closing

import pytest

from app.db import MIGRATIONS_DIR, connect, run_migrations, utc_now

LATEST = len(list(MIGRATIONS_DIR.glob("*.sql")))

# Spec Section 8, column for column. A "?" marks a nullable column.
SCHEMA = {
    "audits": "id input_url domain final_url? region company_name? default_outcome? status error? "
    "pages_crawled pagespeed_mobile? pagespeed_desktop? screenshot_desktop_path? "
    "screenshot_mobile_path? outreach_status created_at updated_at",
    "pages": "id audit_id url http_status? title? meta_description? h1_count? word_count? "
    "fetched_via blocked raw_html_path? created_at fetch_error? rendered_html_path?",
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
    "history_imported contact_deleted crawl_time_budget_reached no_internal_links_found",
    ("replies", "classification"): "opt_out needs_review",
}

# Columns not listed here are TEXT (Section 20a: ids, enums, JSON, timestamps).
INTEGER_COLUMNS = {
    "audits": "pages_crawled pagespeed_mobile pagespeed_desktop",
    "pages": "http_status h1_count word_count blocked",
    "contacts": "rank",
    "email_candidates": "rank",
    "templates": "is_default",
}

BOOL_COLUMNS = [("pages", "blocked"), ("templates", "is_default")]

OTHER_CHECKS = {
    "contacts": [
        "source_type = 'manual' OR (source_url IS NOT NULL AND source_snippet IS NOT NULL)"
    ],
}

# (table, columns, unique), primary keys aside. None is the COALESCE(domain, '') expression.
INDEXES = {
    ("audits", ("domain",), False),
    ("pages", ("audit_id",), False),
    ("findings", ("audit_id",), False),
    ("contacts", ("audit_id",), False),
    ("email_candidates", ("audit_id",), False),
    ("drafts", ("audit_id",), False),
    ("event_log", ("audit_id",), False),
    ("replies", ("audit_id",), False),
    ("replies", ("gmail_message_id",), True),
    ("suppression", ("value",), False),
    ("suppression", ("value", "type"), True),
    ("prior_contacts", ("domain",), False),
    ("prior_contacts", ("email", None), True),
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
def test_table_columns_types_and_nullability(conn, table):
    integers = INTEGER_COLUMNS.get(table, "").split()
    expected = {
        name.rstrip("?"): ("INTEGER" if name.rstrip("?") in integers else "TEXT", name[-1] == "?")
        for name in SCHEMA[table].split()
    }
    actual = {
        column["name"]: (column["type"], not column["notnull"])
        for column in conn.execute(f"PRAGMA table_info({table})").fetchall()
    }
    assert actual == expected


def check_clauses(create_sql):
    """The body of every CHECK (...) in a CREATE TABLE statement."""
    sql = re.sub(r"--[^\n]*", "", create_sql)
    for match in re.finditer(r"\bCHECK\s*\(", sql, re.IGNORECASE):
        depth, end = 1, match.end()
        while depth:
            depth += {"(": 1, ")": -1}.get(sql[end], 0)
            end += 1
        yield " ".join(sql[match.end() : end - 1].split())


def normalise_check(clause):
    """Make the order of values in `col IN (...)` irrelevant."""
    match = re.fullmatch(r"(\w+) IN \((.*)\)", clause)
    if not match:
        return clause
    values = sorted(value.strip() for value in match[2].split(","))
    return f"{match[1]} IN ({', '.join(values)})"


@pytest.mark.parametrize("table", SCHEMA)
def test_check_constraints_are_exactly_those_in_the_spec(conn, table):
    expected = [
        f"{column} IN ({', '.join(repr(value) for value in values.split())})"
        for (enum_table, column), values in ENUMS.items()
        if enum_table == table
    ]
    expected += [f"{column} IN (0, 1)" for bool_table, column in BOOL_COLUMNS if bool_table == table]
    expected += OTHER_CHECKS.get(table, [])

    create_sql = conn.execute("SELECT sql FROM sqlite_master WHERE name = ?", [table]).fetchone()[0]
    actual = check_clauses(create_sql)

    assert sorted(map(normalise_check, actual)) == sorted(map(normalise_check, expected))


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
    actual = set()
    for table in SCHEMA:
        for index in conn.execute(f"PRAGMA index_list({table})").fetchall():
            if index["origin"] == "pk":
                continue
            columns = conn.execute(f"PRAGMA index_info({index['name']})").fetchall()
            actual.add((table, tuple(c["name"] for c in columns), bool(index["unique"])))
    assert actual == INDEXES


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

    assert run_migrations(db_path) == LATEST
    assert run_migrations(db_path) == LATEST

    with closing(connect(db_path)) as conn:
        assert conn.execute("PRAGMA user_version").fetchone()[0] == LATEST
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


def with_extra_migration(tmp_path, sql):
    """A migrations folder holding the real ones plus a test-only one after them."""
    migrations = tmp_path / "migrations"
    shutil.copytree(MIGRATIONS_DIR, migrations)
    (migrations / f"{LATEST + 1:03d}_change.sql").write_text(sql, encoding="utf-8")
    return migrations


def seed_audit_with_children(db_path):
    with closing(connect(db_path)) as conn:
        audit = insert(conn, "audits")
        contact = insert(conn, "contacts", audit_id=audit)
        for table in ["pages", "findings"]:
            insert(conn, table, audit_id=audit)
        insert(conn, "email_candidates", audit_id=audit, contact_id=contact)
        insert(conn, "drafts", audit_id=audit, contact_id=contact, status="sent")
        insert(conn, "replies", audit_id=audit)
        conn.commit()


def snapshot(db_path):
    """Schema version, schema, and every row of every table."""
    with closing(connect(db_path)) as conn:
        version = conn.execute("PRAGMA user_version").fetchone()[0]
        schema = {
            tuple(row)
            for row in conn.execute("SELECT type, name, sql FROM sqlite_master").fetchall()
        }
        rows = {
            table: [dict(row) for row in conn.execute(f"SELECT * FROM {table}").fetchall()]
            for table in SCHEMA
        }
    return version, schema, rows


def test_rebuilding_a_parent_table_keeps_every_child_row(db_path, tmp_path):
    seed_audit_with_children(db_path)
    with closing(connect(db_path)) as conn:
        create_sql = conn.execute("SELECT sql FROM sqlite_master WHERE name = 'audits'").fetchone()
    # SQLite's recommended rebuild: new table, copy, drop the old one, rename.
    rebuild = f"""{create_sql[0].replace("CREATE TABLE audits", "CREATE TABLE audits_new", 1)};
        INSERT INTO audits_new SELECT * FROM audits;
        DROP TABLE audits;
        ALTER TABLE audits_new RENAME TO audits;
        CREATE INDEX idx_audits_domain ON audits (domain);"""
    _, _, rows_before = snapshot(db_path)

    assert run_migrations(db_path, with_extra_migration(tmp_path, rebuild)) == LATEST + 1

    _, _, rows_after = snapshot(db_path)
    assert rows_after == rows_before
    assert all(rows_after[table] for table in ["pages", "contacts", "drafts", "replies"])
    # Foreign keys still work afterwards.
    with closing(connect(db_path)) as conn:
        conn.execute("DELETE FROM audits")
        assert conn.execute("SELECT COUNT(*) FROM drafts").fetchone()[0] == 0


RENAME_OLD_TABLE_FIRST = """
    ALTER TABLE contacts RENAME TO contacts_old;
    CREATE TABLE contacts AS SELECT * FROM contacts_old;
    DROP TABLE contacts_old;
"""


@pytest.mark.parametrize(
    ("sql", "has_rows", "message"),
    [
        ("DELETE FROM audits;", True, "has no matching row in audits"),
        # Passes PRAGMA foreign_key_check when the child tables are empty.
        (RENAME_OLD_TABLE_FIRST, False, "references missing table contacts_old"),
        (RENAME_OLD_TABLE_FIRST, True, "references missing table contacts_old"),
    ],
)
def test_migration_that_breaks_foreign_keys_is_rolled_back(
    db_path, tmp_path, sql, has_rows, message
):
    if has_rows:
        seed_audit_with_children(db_path)
    before = snapshot(db_path)

    with pytest.raises(RuntimeError, match=message):
        run_migrations(db_path, with_extra_migration(tmp_path, sql))

    assert snapshot(db_path) == before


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


def test_upgrading_an_existing_database_keeps_its_pages_and_events(tmp_path):
    first_only = tmp_path / "migrations"
    first_only.mkdir()
    shutil.copy(MIGRATIONS_DIR / "001_initial.sql", first_only)
    path = tmp_path / "app.db"
    assert run_migrations(path, first_only) == 1
    with closing(connect(path)) as conn:
        page = insert(conn, "pages", url="https://example.com/")
        event = insert(conn, "event_log", audit_id="a", event_type="email_sent", detail="{}")
        before = dict(conn.execute("SELECT * FROM event_log WHERE id = ?", [event]).fetchone())
        conn.commit()

    assert run_migrations(path) == LATEST

    with closing(connect(path)) as conn:
        row = dict(conn.execute("SELECT * FROM pages WHERE id = ?", [page]).fetchone())
    assert row["url"] == "https://example.com/"
    assert row["fetch_error"] is None and row["rendered_html_path"] is None
    with closing(connect(path)) as conn:
        assert [dict(r) for r in conn.execute("SELECT * FROM event_log")] == [before]


def test_migration_004_adds_the_no_internal_links_event_and_keeps_old_events(tmp_path):
    db_path = tmp_path / "old.db"  # not the fixture's: that one is already up to date
    before = tmp_path / "up_to_003"
    before.mkdir()
    for migration in sorted(MIGRATIONS_DIR.glob("*.sql"))[:3]:
        shutil.copy(migration, before / migration.name)
    assert run_migrations(db_path, before) == 3
    with closing(connect(db_path)) as conn:
        insert(conn, "event_log", event_type="crawl_time_budget_reached", detail="{}")
        with pytest.raises(sqlite3.IntegrityError):
            insert(conn, "event_log", event_type="no_internal_links_found")
        conn.commit()

    assert run_migrations(db_path) == LATEST
    with closing(connect(db_path)) as conn:
        insert(conn, "event_log", event_type="no_internal_links_found", detail="{}")
        kinds = [r[0] for r in conn.execute("SELECT event_type FROM event_log ORDER BY rowid")]
        assert kinds == ["crawl_time_budget_reached", "no_internal_links_found"]
        with pytest.raises(sqlite3.IntegrityError):
            insert(conn, "event_log", event_type="made_up")
        # The index the rebuild had to recreate.
        indexes = {r[1] for r in conn.execute("PRAGMA index_list(event_log)")}
        assert "idx_event_log_audit_id" in indexes
