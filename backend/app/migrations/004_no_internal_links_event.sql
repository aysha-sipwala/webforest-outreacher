-- Add the event type 'no_internal_links_found' (ticket B1). SQLite can't change a CHECK
-- constraint, so the table is rebuilt: new table, copy, drop, rename.

CREATE TABLE event_log_new (
    id         TEXT PRIMARY KEY NOT NULL,
    audit_id   TEXT,
    draft_id   TEXT,
    event_type TEXT NOT NULL CHECK (event_type IN (
        'audit_started', 'audit_completed', 'audit_failed', 'fetch_fallback',
        'email_sent', 'send_blocked', 'send_blocked_cap', 'send_failed',
        'opt_out_detected', 'opt_out_check_failed', 'history_imported', 'contact_deleted',
        'crawl_time_budget_reached', 'no_internal_links_found')),
    detail     TEXT,
    created_at TEXT NOT NULL
);
INSERT INTO event_log_new (id, audit_id, draft_id, event_type, detail, created_at)
    SELECT id, audit_id, draft_id, event_type, detail, created_at FROM event_log;
DROP TABLE event_log;
ALTER TABLE event_log_new RENAME TO event_log;
CREATE INDEX idx_event_log_audit_id ON event_log (audit_id);
