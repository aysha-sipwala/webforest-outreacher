# Architect decision log (pre-B0 consistency pass)

**Date:** 2026-12-07
**Status:** Approved and applied to `PROJECT_SPEC.md`. The spec is the source of truth; B0 is unblocked.

## Aysha's decisions (2026-12-07)

All five serious problems are approved as proposed (D1, D20, D23, D14, D15).

| # | Topic | Decision | Spec sections |
|---|---|---|---|
| A1 | Re-entering a skipped site | Open the existing audit, with "Re-run audit". | 7, 9, 18a, 20 |
| A2 | "Delete this contact" | In v1. Route in B9, History button in F5. Deletes the audit's contacts and email candidates; keeps suppression. | 4, 9, 15c, 18a, 20, 22b |
| A3 | Signature | Preview only in Settings; edited in the file. | 14.3 |
| A4 | Section 4 | Add CSV history import and the opt-out reply check. | 4 |
| A5 | History labels | Show `new` as "Audited"; add "Not interested". | 4, 18a |
| A6 | Opt-out domain rule | Configurable free-provider list: address only. Company domains: whole domain. | 15, 15a, 15b, 20a |
| C1 | Pattern inferred from a colleague | Confirmed: `guess`. | 13 |
| C2 | Constructed generic address | Confirmed: needs the guess tick. | 13, 15 |
| A7 | Imported history | The sheets have a website column. Import records its domain and dedupe matches on it; with no website, use the email domain unless it is a free provider. | 8, 15, 15b |
| A8 | Delete is not full erasure | Accepted limitation. | 22b, 24 (KI-1) |

### Architect details added while applying these

- **A1:** re-run replaces the audit's old results, including manually entered contacts and unsent drafts.
- **A2:** if no suppression entry exists yet, the delete creates one first. Otherwise "never emailed again" would not hold. A company domain is suppressed as a whole.
- **A2:** unsent drafts are deleted too. Sent drafts are kept for the cap and dedupe, so this is not a full erasure (spec Section 24, KI-1).
- **A5:** "Audited" appears only once the audit has completed.
- **A6:** the company's website domain is also suppressed when the person replied from a free address. A bounce suppresses the address only.
- **A7:** an opted-out row, or a later "no" from an imported contact, also suppresses the website domain.
- **A7:** `prior_contacts` is now unique on email plus domain, so one address listed with two websites blocks both. B0's migration must use this.

### Fixed while verifying the applied spec

Missed in the first pass:
- Section 4 still said "random delay"; the rule is a 20s minimum gap.
- Section 7 used an old route, `POST /emails/{draft_id}/send`.
- Section 8 used a finding code that doesn't exist, `DESIGN_NOT_MOBILE_FRIENDLY`.
- Section 6 said "Ticket 4" (now B4); Section 18 mentioned `start.bat`.

Introduced by the first pass:
- Section 20a made every unmarked column NOT NULL. Section 8 now marks nullable columns and defaults.

## Open (does not block B0)

- **For B3 (from memory, not verified):** current PageSpeed versions may no longer return the "tap targets" audit used by `DESIGN_SMALL_TAP_TARGETS`. Check a real response first.

## Decisions

### 1. Data model, routes and pages

| # | Found | Decided and why |
|---|---|---|
| D1 | Imported Apps Script rows have nowhere to be stored. Dedupe only looks at sent drafts. | New `prior_contacts` table. Without it, old prospects get emailed again. |
| D2 | "Replied: needs your review" has no table or resolve route. | New `replies` table (no message content) and `POST /replies/{id}/resolve`. |
| D3 | "Opt-out check status" has no storage or route. | New `app_state` table; returned by `/health`. |
| D4 | Company name and default outcome have no columns. | Add `audits.company_name`, `audits.default_outcome`. |
| D5 | Screenshots are file paths with no route to serve them. | `GET /audits/{id}/screenshot/{variant}`. |
| D6 | Pages omit calls they need: `/stats/today`, `/templates`, rerun, `/health`. | Add to Section 18a. |
| D7 | Cap, region list, default region and signature preview have no route. | `GET /settings`, read-only. The cap changes only in `.env`. |
| D8 | Label and detail are "editable", but no route edits findings. | Edit them in the draft body. Stored findings stay as measured. |
| D9 | `rendered_body` could be HTML or text; edits could remove the opt-out. | It is plain text above the signature. The backend always appends signature and opt-out. |
| D10 | The send route can't know the confidence of a free-typed `to_email`. | `to_email` must match a stored candidate. Typed addresses go through `PATCH /audits/{id}/contact` first. |
| D11 | Manual contacts have no source URL or snippet, and no confidence value. | Those columns are nullable. Manual email is `likely` + `manual`; retyping a known guess keeps `guess`. |
| D12 | "Not measured" and "blocked page" have no storage. | A null PageSpeed score means not measured. Add `pages.blocked`. |
| D13 | Problem and solution text on the review screen has no source. | Fixed text per finding code in a config file. |
| D14 | B8 needs the opt-out check, which is built in B9. | Move 15a into B8. |

### 2. Enums

`severity` is consistent everywhere. `confidence` is spelled consistently (see C1 for its use).

| # | Found | Decided and why |
|---|---|---|
| D15 | `region` is a fixed enum, but 22a says a new country needs no code change. | Text, validated against `regions.yaml`. |
| D16 | Readiness outcomes (`no_contact`, BLOCK, WARN) are unnamed and look like audit statuses. | Name a separate `readiness.state` list. |
| D17 | Role inboxes found on the site could be `likely` or `generic`. | Always `generic`. |
| D18 | `event_log` types are examples only. Audit "finished" has no name. | Fixed list. |
| D19 | Suppression `reason` for `not_interested` is undefined. | `unsubscribed`. |

### 3. Send safeguards

Cap (40) and gap (20s) match everywhere.

| # | Found | Decided and why |
|---|---|---|
| D20 | Swiss extra confirm is "enforced by the backend" (18a) but missing from Sections 9 and 15. | Add `acknowledge_compliance`, driven by the profile flag. |
| D21 | Opt-out check "runs before every send" is not in the Section 15 list. | Add it. If it fails, refuse to send. |
| D22 | `DELETE /suppression` conflicts with "suppression is permanent". | Only `manual` entries can be deleted. |
| D23 | Domain-level suppression of a `gmail.com` or `bluewin.ch` reply would block everyone on that provider. | Shared providers are matched by full address only. |
| D24 | Cap is "last 24h" but also "today". | Rolling 24h. |
| D25 | Recovery log is written but never read; double-clicks can race. | Checks read the log. One lock covers check, send and record. |
| D26 | `Gmail address on a business site` would be false for a Yahoo address. | `{provider} address on a business site`. |

### 4. Leftovers from earlier drafts

| Where | Leftover |
|---|---|
| Section 9, `GET /audits/{id}` | "HTML for the review page" (server-rendered draft) |
| Section 14.1 | Two mentions of the old `email_phrase` column |
| Section 8, `email_detail` example | States the problem only; 14.1 requires problem plus fix or benefit |
| Section 18 | Root folder `cold-outreach-auditor/`; `config.py` beside a `config/` folder |

No Jinja references, no cap of 25, and no plain-text-only requirement were found.

### 5. What a B0 Coder would have to guess

Folder root, Python version, dependency scope, DB library, migration method, column types, timestamp format, `.env` location and keys, `regions.yaml` shape, the `other` profile, `/health` shape, error shape, CORS and local-request protection, test tool. All answered in spec Section 20a.
