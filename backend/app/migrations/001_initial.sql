-- Every table in spec Section 8, with the column rules from Section 20a.
-- Ids and timestamps are set by Python. Bools are 0/1. JSON is stored as TEXT.

CREATE TABLE audits (
    id                      TEXT PRIMARY KEY NOT NULL,
    input_url               TEXT NOT NULL,
    domain                  TEXT NOT NULL,
    final_url               TEXT,
    -- No CHECK: valid codes come from regions.yaml.
    region                  TEXT NOT NULL,
    company_name            TEXT,
    default_outcome         TEXT,
    status                  TEXT NOT NULL DEFAULT 'queued'
        CHECK (status IN ('queued', 'crawling', 'analyzing', 'finding_contact', 'completed', 'failed')),
    error                   TEXT,
    pages_crawled           INTEGER NOT NULL DEFAULT 0,
    pagespeed_mobile        INTEGER,
    pagespeed_desktop       INTEGER,
    screenshot_desktop_path TEXT,
    screenshot_mobile_path  TEXT,
    outreach_status         TEXT NOT NULL DEFAULT 'new'
        CHECK (outreach_status IN ('new', 'skipped', 'sent', 'bounced', 'replied', 'not_interested')),
    created_at              TEXT NOT NULL,
    updated_at              TEXT NOT NULL
);
CREATE INDEX idx_audits_domain ON audits (domain);

CREATE TABLE pages (
    id               TEXT PRIMARY KEY NOT NULL,
    audit_id         TEXT NOT NULL REFERENCES audits (id) ON DELETE CASCADE,
    url              TEXT NOT NULL,
    http_status      INTEGER,
    title            TEXT,
    meta_description TEXT,
    h1_count         INTEGER,
    word_count       INTEGER,
    fetched_via      TEXT NOT NULL CHECK (fetched_via IN ('tinyfish', 'httpx')),
    blocked          INTEGER NOT NULL DEFAULT 0 CHECK (blocked IN (0, 1)),
    raw_html_path    TEXT,
    created_at       TEXT NOT NULL
);
CREATE INDEX idx_pages_audit_id ON pages (audit_id);

CREATE TABLE findings (
    id           TEXT PRIMARY KEY NOT NULL,
    audit_id     TEXT NOT NULL REFERENCES audits (id) ON DELETE CASCADE,
    category     TEXT NOT NULL CHECK (category IN ('design', 'seo')),
    code         TEXT NOT NULL,
    severity     TEXT NOT NULL CHECK (severity IN ('high', 'medium', 'low')),
    page_url     TEXT NOT NULL,
    evidence     TEXT NOT NULL,
    email_label  TEXT NOT NULL,
    email_detail TEXT NOT NULL,
    created_at   TEXT NOT NULL
);
CREATE INDEX idx_findings_audit_id ON findings (audit_id);

CREATE TABLE contacts (
    id             TEXT PRIMARY KEY NOT NULL,
    audit_id       TEXT NOT NULL REFERENCES audits (id) ON DELETE CASCADE,
    full_name      TEXT,
    first_name     TEXT,
    role           TEXT,
    source_type    TEXT NOT NULL
        CHECK (source_type IN ('site_page', 'schema_jsonld', 'search_result', 'manual')),
    source_url     TEXT,
    source_snippet TEXT,
    rank           INTEGER NOT NULL,
    created_at     TEXT NOT NULL,
    -- Only a manually entered contact may lack a source (no fabricated contacts).
    CHECK (source_type = 'manual' OR (source_url IS NOT NULL AND source_snippet IS NOT NULL))
);
CREATE INDEX idx_contacts_audit_id ON contacts (audit_id);

CREATE TABLE email_candidates (
    id         TEXT PRIMARY KEY NOT NULL,
    audit_id   TEXT NOT NULL REFERENCES audits (id) ON DELETE CASCADE,
    contact_id TEXT REFERENCES contacts (id) ON DELETE SET NULL,
    email      TEXT NOT NULL,
    confidence TEXT NOT NULL CHECK (confidence IN ('verified', 'likely', 'guess', 'generic')),
    method     TEXT NOT NULL
        CHECK (method IN ('found_on_site', 'pattern_guess', 'smtp_verified', 'generic_fallback', 'manual')),
    source_url TEXT,
    rank       INTEGER NOT NULL,
    created_at TEXT NOT NULL
);
CREATE INDEX idx_email_candidates_audit_id ON email_candidates (audit_id);

CREATE TABLE templates (
    id         TEXT PRIMARY KEY NOT NULL,
    name       TEXT NOT NULL,
    subject    TEXT NOT NULL,
    body       TEXT NOT NULL,
    is_default INTEGER NOT NULL DEFAULT 0 CHECK (is_default IN (0, 1)),
    created_at TEXT NOT NULL,
    updated_at TEXT NOT NULL
);

CREATE TABLE drafts (
    id                   TEXT PRIMARY KEY NOT NULL,
    audit_id             TEXT NOT NULL REFERENCES audits (id) ON DELETE CASCADE,
    template_id          TEXT REFERENCES templates (id) ON DELETE SET NULL,
    contact_id           TEXT REFERENCES contacts (id) ON DELETE SET NULL,
    to_email             TEXT NOT NULL,
    selected_finding_ids TEXT NOT NULL,
    rendered_subject     TEXT NOT NULL,
    rendered_body        TEXT NOT NULL,
    status               TEXT NOT NULL DEFAULT 'draft' CHECK (status IN ('draft', 'sent', 'failed')),
    gmail_message_id     TEXT,
    error                TEXT,
    created_at           TEXT NOT NULL,
    sent_at              TEXT
);
CREATE INDEX idx_drafts_audit_id ON drafts (audit_id);

CREATE TABLE suppression (
    id         TEXT PRIMARY KEY NOT NULL,
    value      TEXT NOT NULL,
    type       TEXT NOT NULL CHECK (type IN ('email', 'domain')),
    reason     TEXT NOT NULL CHECK (reason IN ('unsubscribed', 'bounced', 'manual')),
    created_at TEXT NOT NULL,
    UNIQUE (value, type)
);
CREATE INDEX idx_suppression_value ON suppression (value);

-- A log, so no foreign keys: rows outlive whatever they mention.
CREATE TABLE event_log (
    id         TEXT PRIMARY KEY NOT NULL,
    audit_id   TEXT,
    draft_id   TEXT,
    event_type TEXT NOT NULL CHECK (event_type IN (
        'audit_started', 'audit_completed', 'audit_failed', 'fetch_fallback',
        'email_sent', 'send_blocked', 'send_blocked_cap', 'send_failed',
        'opt_out_detected', 'opt_out_check_failed', 'history_imported', 'contact_deleted')),
    detail     TEXT,
    created_at TEXT NOT NULL
);
CREATE INDEX idx_event_log_audit_id ON event_log (audit_id);

CREATE TABLE prior_contacts (
    id           TEXT PRIMARY KEY NOT NULL,
    email        TEXT NOT NULL,
    domain       TEXT,
    company_name TEXT,
    status_text  TEXT NOT NULL,
    sent_at      TEXT,
    created_at   TEXT NOT NULL
);
CREATE INDEX idx_prior_contacts_domain ON prior_contacts (domain);
-- SQLite treats NULLs as distinct, so fold a null domain into '' to stop duplicate imports.
CREATE UNIQUE INDEX uq_prior_contacts_email_domain ON prior_contacts (email, COALESCE(domain, ''));

CREATE TABLE replies (
    id               TEXT PRIMARY KEY NOT NULL,
    gmail_message_id TEXT NOT NULL UNIQUE,
    gmail_thread_id  TEXT NOT NULL,
    from_email       TEXT NOT NULL,
    audit_id         TEXT REFERENCES audits (id) ON DELETE SET NULL,
    classification   TEXT NOT NULL CHECK (classification IN ('opt_out', 'needs_review')),
    received_at      TEXT NOT NULL,
    resolved_at      TEXT,
    created_at       TEXT NOT NULL
);
CREATE INDEX idx_replies_audit_id ON replies (audit_id);

CREATE TABLE app_state (
    key        TEXT PRIMARY KEY NOT NULL,
    value      TEXT NOT NULL,
    updated_at TEXT NOT NULL
);
