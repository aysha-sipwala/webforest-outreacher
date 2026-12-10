# Project Spec: Cold Outreach Site Auditor (working title)

**Owner:** Aysha
**Created:** 2026-12-07
**Companion file:** `AGENT_PERSONAS.md` (persona prompts for every AI session).
**Purpose of this document:** This is the single source of truth for every AI agent (Architect, Coder, Reviewer, Tester) working on this project. Any Claude Code / Codex / Windsurf session should read this file in full before writing or reviewing any code. If a task isn't described here, stop and ask rather than assume.

> **Naming rule:** The app's name is chosen (WebforestAudit, decided 2026-12-09), but it lives only in env files and is never hardcoded in code, tests, templates or any committed file except this spec. Backend: `APP_NAME` in `backend/.env` only (`.env.example` holds an empty placeholder); it is used in logs and the crawler's User-Agent, and the app refuses to start if it is missing, empty or still `[APP_NAME]`. Frontend: `NEXT_PUBLIC_APP_NAME` in `frontend/.env.local` (gitignored), read in `lib/constants.ts` with no hardcoded fallback name. Tests use a dummy name such as "TestApp", never the real one. Reviewers grep every diff for hardcoded name strings, including "WebforestAudit". "Webforest" is Aysha's business identity, not the product name: it may appear only in the seed template, `email_assets/`, `SENDER_NAME` and `CRAWLER_CONTACT_URL`.

---

## 1. One-line pitch

A local tool where Aysha enters one website URL, and it crawls the site, finds real web-design and SEO problems, identifies the founder/decision-maker and their email, fills her cold-email template with those specific findings, and sends it from her Gmail **only after she reviews and clicks Send**.

## 2. Problem this solves

Aysha does web redesign + SEO outreach. Today, for every prospect she manually: opens the site, checks speed/mobile/SEO by hand, hunts for the founder on About/Team pages and LinkedIn, guesses their email, and writes a personalised email. This takes 15–30 minutes per site. Target: **under 2 minutes per site, 40–50 sites per day**, with every claim in the email backed by something the tool actually measured.

## 3. Non-negotiable constraints

These apply to every feature, every agent, every ticket:

1. **Never fabricate findings.** Every problem mentioned in an email must map to a stored finding with evidence (the page URL + the measured value, e.g. "mobile PageSpeed score 34", "no `<title>` tag on /about"). No generic "your site could be better" claims that weren't detected.
2. **Never fabricate contacts.** A person's name or role is only shown as "found" if it appears on the site or in a search result we stored. Guessed emails are always labelled as guesses.
3. **Human approval before every send.** The system never sends an email automatically. Every send needs an explicit click on a review screen showing the final rendered email and recipient. No "send all" bulk button in v1.
4. **Hard daily send cap, enforced in code.** Default 40/day, matching the current Apps Script `DAILY_LIMIT` (configurable). The send route refuses once the cap is hit, regardless of what the UI does.
5. **Never email the same domain twice** (v1 has no follow-ups; for free email providers, the same address, Section 15). Never email anyone on the suppression list (unsubscribed / bounced / manually blocked).
6. **Every email must contain an opt-out line** (e.g. "Reply 'no thanks' and I won't contact you again") and Aysha's real name and business identity. A template without `{signature}` and `{opt_out}` is rejected on save, and the backend appends both to every email, so editing the body can't remove them.
7. **Polite crawling.** Respect `robots.txt`, cap at ~15 pages per site, at least 1 second between requests to the same site, identify with a clear User-Agent. No login walls, no form submissions, no captcha bypassing.
8. **No LinkedIn scraping.** LinkedIn may appear only as a link in Google/TinyFish *search results*. The tool never fetches linkedin.com pages directly.
9. **Free-only stack for v1.** No paid email-finder APIs (Hunter, Apollo, etc.), no paid LLM calls, no TinyFish Agent/Browser (they bill the wallet). See Section 6.

## 4. In scope for v1

- Single-user, runs **locally** on Aysha's Windows laptop: frontend at `http://localhost:3000`, backend API at `http://localhost:8000`. No login needed (only she can reach it). Both servers bind to `127.0.0.1` only, never `0.0.0.0`.
- Enter **one URL at a time** → audit runs in the background → progress shown → results page.
- **Region per audit** (UAE / Switzerland / other, from config-driven country profiles, Section 22a): drives crawl keywords, contact-finder role words, the recipient's local-time warning, and compliance reminders.
- **Crawler:** homepage + up to ~15 internal pages, prioritising About, Team, Our Story, Leadership, Contact, Founder, and footer-linked pages.
- **Design audit** (rule-based, Section 10).
- **SEO audit** (rule-based, Section 11).
- **Homepage screenshot** (desktop + mobile), taken from the PageSpeed Insights response, shown on the review screen. No screenshot if PageSpeed gives none.
- **Contact finder** (Section 12): name + role of the most relevant person.
- **Email finder, free methods only** (Section 13), each result labelled Verified / Likely / Guess / Generic.
- **Templates:** Aysha stores one or more email templates with placeholders (Section 14). She picks one per send.
- **Review screen** (Next.js, Section 18a): findings (with checkboxes to choose which ones go in the email), contact, email + confidence, editable rendered subject and body, screenshot.
- **Send via Gmail API** (OAuth, personal Gmail), with the daily cap and minimum-gap rules (Section 15).
- **History page:** every audited site, status (audited / skipped / sent / bounced / replied / not interested), date.
- **Suppression list:** add an email or domain manually; checked before every send.
- **CSV history import** from the old Apps Script sheets, so no earlier prospect is emailed again (Section 15b). It only records history; it never audits or sends.
- **Opt-out reply check:** "no" replies are detected and suppressed automatically (Section 15a).
- **Delete this contact:** removes a person's contact details and keeps them suppressed (Section 15c).
- **Event log table** for key events (audit started/finished/failed, email sent, send failed).
- **Evaluation set:** 15–20 real-world test sites with expected results stored in the repo (Section 19).

## 5. Explicitly out of scope for v1

- Bulk/CSV mode, batch audits, and "send all".
- Automatic follow-up sequences.
- Paid email-finder APIs or paid LLM/AI design critique (it can be added later behind a config flag; see Section 21).
- TinyFish **Agent** and **Browser** products (paid per step/minute).
- Fetching LinkedIn, Facebook, or Instagram pages directly.
- Reading reply *content* beyond the opt-out check in Section 15a.
- Multi-user accounts, public deployment, Google Workspace domain.
- Open/click tracking pixels (hurts deliverability on a personal Gmail and isn't needed for v1).

## 6. Tech stack

| Layer | Choice | Notes |
|---|---|---|
| Backend | **FastAPI (Python)** | Same as Aysha's previous project, so the patterns carry over |
| Frontend | **Next.js + TypeScript + Tailwind CSS** | Decided 2026-12-07 ("all the way in"). Same stack as Aysha's previous project, so the patterns and portfolio story carry over. Pages in Section 18a. |
| Database | **SQLite** (one file, `data/app.db`) | Local, zero setup, easy to back up |
| Page fetching | **httpx** (primary) → **TinyFish Fetch API** (fallback) | Changed 2026-12-07 (B1): TinyFish returns *cleaned* HTML, and the audits need the site's own. TinyFish is used **only** for a page that loads but is empty without JavaScript. It is **never** used for a blocked page or a bot check (Section 3, rule 7). Behind a `PageFetcher` interface. `pages.raw_html_path` only ever holds the site's own HTML; TinyFish text is at `pages.rendered_html_path`, and a tag missing from it proves nothing. |
| Web search | **TinyFish Search API** | Free. Used only for finding the founder/decision-maker (Section 12). |
| HTML parsing | BeautifulSoup4 + lxml | |
| Page speed / mobile | **Google PageSpeed Insights API v5** | Free with an API key. Mobile + desktop strategy. |
| Screenshots | **From the PageSpeed Insights response** (`final-screenshot`, plus the full-page image when present) | Free, and no browser to install or run. Changed 2026-12-10: the local Playwright renderer was removed (KI-37). Don't use TinyFish Browser (paid). |
| DNS / MX | dnspython | For email-domain checks |
| Email sending | **Gmail API** (`google-api-python-client`, `google-auth-oauthlib`) | OAuth scopes `gmail.send` + `gmail.readonly` (read is used only for the opt-out reply check, Section 15a) |
| Background jobs | FastAPI `BackgroundTasks` + a status column | Polled by the UI. No Celery/Redis needed for one-at-a-time. |
| Config | `.env` + pydantic-settings | |

### Cost model (confirmed 2026-12-07)
- TinyFish Search and Fetch: **$0** per call, and they work even at a $0 wallet balance. Agent ($0.016/step) and Browser ($0.002/min) are **not used**.
- Expected volume: 50 sites/day × ~15 pages ≈ 750 fetches/day, plus ~2–3 searches per site.
- ✅ **Limits confirmed from Aysha's TinyFish dashboard (Hobby tier, 2026-12-07):** Search **30/min, free**; Fetch **150 URLs/min, free**; Agent 2 at once, $0.016/step (**not used**). v1 needs no throttling beyond the polite per-site crawl delay. If TinyFish errors or returns 429, wait and retry once, then use httpx only for the rest of that audit.
- **Daily limit (TinyFish Fetch docs, read 2026-12-07; the dashboard doesn't show it):** Fetch is free up to **1,000 URLs per day**. Beyond that it is charged to the wallet if wallet spending is enabled, so keep wallet spending **off**. The app counts the URLs it sends to TinyFish each UTC day and stops at `TINYFISH_DAILY_LIMIT` (default 500), using httpx only for the rest of the day. The count only covers this app, not other use of the same key.
- **TinyEnrich (company profile from a name or domain) is listed as free on both tiers.** Evaluate it in ticket B4 as an extra source for company name / founder / company details. Only use it if its output includes a source we can store (Section 3, rule 2).
- Wallet balance ($11.71) is kept for later. Builder tier is not needed for v1.
- PageSpeed Insights: free with an API key.
- Gmail API: free.
- **Total running cost for v1: $0.**

### Secrets (`.env`, never committed)
```
TINYFISH_API_KEY=
TINYFISH_DAILY_LIMIT=500
CRAWL_TIME_BUDGET_SECONDS=90
CRAWLER_CONTACT_URL=https://www.webforest.agency
PAGESPEED_API_KEY=
GOOGLE_OAUTH_CLIENT_SECRETS_PATH=secrets/client_secret.json
GMAIL_TOKEN_PATH=secrets/token.json
DAILY_SEND_CAP=40
MIN_SECONDS_BETWEEN_SENDS=20
SMTP_VERIFY_ENABLED=false
APP_NAME=   # your app name, e.g. used in the crawler User-Agent and logs
DEFAULT_REGION=uae
SENDER_NAME="Aysha | Webforest"
```
The file is `backend/.env`; relative paths resolve against `backend/`. The frontend has `frontend/.env.local` with `NEXT_PUBLIC_API_BASE_URL=http://localhost:8000` and `NEXT_PUBLIC_APP_NAME=` (the app name).

**App name (decided 2026-12-09):** the name is chosen (WebforestAudit) but lives only in env files: `APP_NAME` in `backend/.env` and `NEXT_PUBLIC_APP_NAME` in `frontend/.env.local`. Neither the real name nor a fallback name is hardcoded anywhere in code, tests or committed files other than this spec; tests use a dummy such as "TestApp". Reviewers still grep every diff for hardcoded name strings, including "WebforestAudit". The backend refuses to start if `APP_NAME` is missing, empty or still `[APP_NAME]` (Section 20a).
`.gitignore` must include `.env`, `.env.local`, `secrets/`, and `data/`.

## 7. User flow

**Two steps, as Aysha defined them (2026-12-07):**
1. **Paste a website** → get problems + solutions, the person's name, their email, and the ready-written email.
2. **Review → click Send** → it goes out from Gmail.

**Relationship to the current Apps Script:** today, Aysha fills a Google Sheet by hand (First Name, Company Name, Email, Opp1–3 Title/Detail, Outcome) and an Apps Script timer sends it automatically every 10 minutes. This tool replaces **both** the manual research and the timer: research is automated, and sending becomes one reviewed click per email, never timed or bulk. The template, signature, styling and sender name are copied exactly from the script, so recipients see no difference.

```
[Enter URL] → POST /audits
     ↓  (background: crawl → design audit, with screenshots → SEO audit → contact → email)
[Progress page, polls GET /audits/{id} every 2s]
     ↓  status = completed
[Review screen]
   - Findings list (checkbox per finding, top 3 pre-ticked by severity)
   - Contact: name, role, source link (editable)
   - Email: address + confidence label (editable / pick from candidates)
   - Template dropdown → rendered subject + body (editable)
   - Screenshot (desktop + mobile)
   - Decision-step warnings (Section 16)
     ↓  click "Send"  → confirm dialog showing recipient + subject
POST /drafts/{id}/send → Gmail API → log → History
```
"Skip" button on the review screen marks the site as skipped. Entering that domain again opens the existing audit, which offers "Re-run audit".

## 8. Data model (SQLite)

All IDs are UUID4 strings generated in Python. All timestamps are UTC ISO strings.

### `audits`
- `id` (pk)
- `input_url` (text): what Aysha typed
- `domain` (text, indexed): normalised, e.g. `example.com` (no `www.`)
- `final_url` (text, nullable): after redirects
- `region` (text: a region code from `regions.yaml`, currently `uae`, `ch`, `other`; default `DEFAULT_REGION`): drives the country profile (Section 22a). Fixed once the audit is created.
- `company_name` (text, nullable): from Section 12's company-name logic
- `default_outcome` (text, nullable): the `{outcome}` phrase picked during the audit (Section 14.2)
- `status` (enum: `queued`, `crawling`, `analyzing`, `finding_contact`, `completed`, `failed`; default `queued`)
- `error` (text, nullable)
- `pages_crawled` (int, default 0)
- `pagespeed_mobile` (int, nullable), `pagespeed_desktop` (int, nullable): null on a completed audit means "not measured"
- `screenshot_desktop_path`, `screenshot_mobile_path` (text, nullable)
- `outreach_status` (enum: `new`, `skipped`, `sent`, `bounced`, `replied`, `not_interested`)
- `created_at`, `updated_at`

### `pages`
- `id`, `audit_id` (fk), `url`, `http_status` (nullable), `title` (nullable), `meta_description` (nullable), `h1_count` (nullable), `word_count` (nullable), `fetched_via` (`tinyfish`|`httpx`), `blocked` (bool, default false), `raw_html_path` (nullable; the HTML is stored on disk, not in DB), `created_at`, `fetch_error` (nullable: why there is no content), `rendered_html_path` (nullable: TinyFish's cleaned copy of a JavaScript page). Paths are relative to `data/`.

### `findings`
- `id`, `audit_id` (fk)
- `category` (enum: `design`, `seo`)
- `code` (text): stable machine code, e.g. `SEO_MISSING_TITLE`, `DESIGN_NO_VIEWPORT` (full list in Sections 10–11)
- `severity` (enum: `high`, `medium`, `low`)
- `page_url` (text): where it was found
- `evidence` (text): the measured fact, e.g. `"Mobile PageSpeed score: 34/100"`
- `email_label` (text): short bold label for the bullet, from a fixed per-code template, e.g. `"Slow on mobile"`
- `email_detail` (text): one sentence after the label, e.g. `"Scores 34/100 on mobile; a faster page keeps visitors."` (see Section 14.1)
- `created_at`

### `contacts`
- `id`, `audit_id` (fk)
- `full_name` (nullable), `first_name` (nullable), `role` (nullable)
- `source_type` (enum: `site_page`, `schema_jsonld`, `search_result`, `manual`)
- `source_url` (text, nullable only when `source_type=manual`): the page/search result it came from
- `source_snippet` (text, nullable only when `source_type=manual`): the exact text the name/role was found in
- `rank` (int): 1 = best candidate
- `created_at`

### `email_candidates`
- `id`, `audit_id` (fk), `contact_id` (fk, nullable; null for generic inboxes)
- `email` (text)
- `confidence` (enum: `verified`, `likely`, `guess`, `generic`)
- `method` (enum: `found_on_site`, `pattern_guess`, `smtp_verified`, `generic_fallback`, `manual`)
- `source_url` (nullable)
- `rank` (int)
- `created_at`

### `templates`
- `id`, `name`, `subject` (text with placeholders), `body` (text with placeholders), `is_default` (bool, default false), `created_at`, `updated_at`

### `drafts`
- `id`, `audit_id` (fk), `template_id` (fk, nullable: set null if the template is deleted), `contact_id` (fk, nullable), `to_email` (must match an `email_candidates` row for this audit when the draft is created and sent)
- `selected_finding_ids` (JSON array)
- `rendered_subject`, `rendered_body`: final text after Aysha's edits. `rendered_body` is plain text for everything above the signature: blank line = new paragraph, a line `- Label: detail` = bullet. The backend builds the HTML and plain-text parts from it and appends signature and opt-out.
- `status` (enum: `draft`, `sent`, `failed`; default `draft`)
- `gmail_message_id` (nullable), `error` (nullable)
- `created_at`, `sent_at` (nullable)

### `suppression`
- `id`, `value` (email or domain, lowercase), `type` (`email`|`domain`), `reason` (`unsubscribed`, `bounced`, `manual`), `created_at`

### `event_log`
- `id`, `audit_id` (nullable), `draft_id` (nullable), `event_type` (enum: `audit_started`, `audit_completed`, `audit_failed`, `fetch_fallback`, `email_sent`, `send_blocked`, `send_blocked_cap`, `send_failed`, `opt_out_detected`, `opt_out_check_failed`, `history_imported`, `contact_deleted`, `crawl_time_budget_reached`, `no_internal_links_found`), `detail` (JSON, nullable), `created_at`

### `prior_contacts` (imported from the Apps Script, Section 15b)
- `id`, `email` (lowercase), `domain` (nullable, indexed: the website domain, Section 15b), `company_name` (nullable), `status_text`, `sent_at` (nullable), `created_at`. Unique on (`email`, `domain`), with a null domain counting as one value.

### `replies`
- `id`, `gmail_message_id` (unique), `gmail_thread_id`, `from_email`, `audit_id` (fk, nullable), `classification` (enum: `opt_out`, `needs_review`), `received_at`, `resolved_at` (nullable), `created_at`. No message text is stored.

### `app_state`
- `key` (pk, text; the one exception to UUID ids), `value`, `updated_at`. Holds `last_optout_check_at` (last successful check) and `tinyfish_fetches_<YYYY-MM-DD>` (URLs sent to TinyFish that UTC day).

## 9. API routes

| Method | Route | Purpose |
|---|---|---|
| GET | `/health` | `{status, gmail_connected, last_optout_check_at}` |
| GET | `/settings` | Read-only: `{daily_send_cap, min_seconds_between_sends, sender_name, default_region, regions: [{code, name}], signature_preview_html}` |
| GET | `/stats/today` | `{sent_last_24h, daily_send_cap}` (rolling 24h, not calendar day) |
| POST | `/audits` | Body `{url, region?}`. Normalise and validate the URL (domain = lowercase host without `www.`). If the domain was already contacted (sent draft or `prior_contacts`) or is suppressed, return 409 with the reason and `audit_id` (null if none). If the latest audit for the domain was skipped, create nothing and return 200 `{audit_id, existing: true}`; the frontend opens it. Otherwise create the audit, start the background job and return 201 `{audit_id, existing: false}`. |
| GET | `/audits/{id}` | JSON: audit, findings (with `title`, `problem`, `solution` from config), contacts, email_candidates, `readiness` (Section 16), `region_info` (local time, outside-window flag, compliance notes, sensitive-industry flag), `latest_draft_id` |
| GET | `/audits/{id}/screenshot/{variant}` | The image; `variant` = `desktop` or `mobile` |
| POST | `/audits/{id}/rerun` | "Re-run audit", for a `failed` or `skipped` audit. Replaces its pages, findings, contacts, email candidates, screenshots and unsent drafts, and resets `outreach_status` to `new`. 409 if the audit is running, or the domain was contacted or is suppressed. |
| POST | `/audits/{id}/skip` | Set `outreach_status=skipped`. Refused if already sent. |
| PATCH | `/audits/{id}/contact` | Body `{contact_id?, full_name?, first_name?, role?, email?}`. A new or changed contact is saved with `source_type=manual`. A new email is saved as `method=manual`, `confidence=likely`; an address that is already a candidate keeps its confidence. |
| DELETE | `/audits/{id}/contact` | "Delete this contact" (Section 15c) |
| PATCH | `/audits/{id}/outreach-status` | Manual update: `replied`, `bounced`, `not_interested`. `bounced` suppresses the recipient address only (reason `bounced`); `not_interested` applies the opt-out suppression rule (Section 15). |
| POST | `/drafts` | Body `{audit_id, template_id, contact_id, to_email, selected_finding_ids}` (2–3 findings; `contact_id` may be null) → returns the draft with `preview_html`, `preview_text`, `required_acknowledgements`. Changing recipient, template or findings creates a new draft. |
| GET | `/drafts/{id}` | The same draft response |
| PATCH | `/drafts/{id}` | Body `{rendered_subject?, rendered_body?}` → returns the updated draft |
| POST | `/drafts/{id}/send` | Body `{confirm, acknowledge_guess?, acknowledge_compliance?}`. Runs **all** pre-send checks (Section 15) and sends via Gmail. |
| GET | `/history` | `{audits: [...], replies_to_review: [...]}`; audits carry domain, region, contact, status, outreach status, date |
| POST | `/replies/{id}/resolve` | Body `{outcome: "replied" \| "not_interested"}`. `not_interested` applies the opt-out suppression rule (Section 15). |
| POST | `/opt-outs/check` | Run the opt-out reply check (Section 15a) now. It also runs when the app starts and before every send. |
| POST | `/import/history` | Upload a CSV export of the old Apps Script Google Sheet (Section 15b) |
| GET/POST | `/templates` | List and create |
| PUT/DELETE | `/templates/{id}` | Update and delete. The default template can't be deleted. |
| GET/POST | `/suppression` | List and add |
| DELETE | `/suppression/{id}` | Only entries with reason `manual`; others return 409 |
| GET | `/auth/google/start`, `/auth/google/callback` | Gmail OAuth (one-time connect, and reconnect when the token expires) |

**Errors:** every non-2xx response is `{"error": {"code": "...", "message": "...", ...}}`. `acknowledge_guess` is required when the recipient's `confidence=guess` or `method=generic_fallback`.

**`required_acknowledgements`** lists which of `acknowledge_guess` and `acknowledge_compliance` this draft needs, so the frontend never works it out itself.

## 10. Design audit: checks (rule-based)

Each check produces a finding with a fixed `code`, `severity`, `evidence`, and `email_label` + `email_detail` templates (Section 14.1). Thresholds live in one config file, not scattered in code.

| Code | Check | Severity |
|---|---|---|
| `DESIGN_SLOW_MOBILE` | PSI mobile performance score < 50 | high |
| `DESIGN_SLOW_DESKTOP` | PSI desktop performance score < 50 | medium |
| `DESIGN_POOR_LCP` | PSI mobile Largest Contentful Paint > 4s | high |
| `DESIGN_LAYOUT_SHIFT` | PSI CLS > 0.25 | medium |
| `DESIGN_NO_VIEWPORT` | No `<meta name="viewport">` (not mobile-friendly) | high |
| `DESIGN_NO_HTTPS` | Final URL is http, or HTTPS redirect missing | high |
| `DESIGN_MIXED_CONTENT` | HTTPS page loads http:// assets | medium |
| `DESIGN_OLD_COPYRIGHT` | Footer copyright year ≤ current year − 2 | low |
| `DESIGN_BROKEN_LINKS` | ≥ 1 internal link returns **404 or 410** (nothing else counts; checked only on crawled pages, HEAD requests, capped) | medium |
| `DESIGN_BROKEN_IMAGES` | ≥ 1 `<img>` returns **404 or 410** | medium |
| `DESIGN_HEAVY_IMAGES` | Any image > 500 KB (from PSI diagnostics) | medium |
| `DESIGN_OUTDATED_TECH` | jQuery < 3, Flash/`<object>`, layout `<table>`s, `<marquee>`, `<font>` tags. A jQuery version is read only from the file name (`jquery-1.12.4.min.js`), a `/jquery/1.12.4/` folder, or `ver=` on WordPress's `/wp-includes/js/jquery/` file; if it is not certain, nothing is reported | low |
| `DESIGN_NO_FAVICON` | No favicon | low |
| ~~`DESIGN_SMALL_TAP_TARGETS`~~ | **Removed in v1:** Lighthouse no longer reports tap targets, so the check could never be measured. | n/a |
| `DESIGN_FREE_EMAIL_ON_SITE` | Site lists a free email (gmail.com, yahoo.com, hotmail.com, outlook.com, rediffmail.com) as its contact. "As its contact" means the address is on a contact page, or is presented as the business's own: in the footer, site header, `<address>` or a contact block, after a label such as "Email:" or "Contact us at", or as the business's `email` in structured data. An address in a testimonial, review, comment, quotation, example or ordinary page text does not count. Only those five domains: not internet providers' addresses, and not `email_providers.yaml` (Section 15). Label: "{provider} address on a business site" (Gmail, Yahoo, etc., as found) | medium |
| ~~`DESIGN_NO_CTA_ABOVE_FOLD`~~ | **Removed in v1:** needs a real browser; false-claim risk. | n/a |

**PageSpeed answers and screenshots:** a PageSpeed run counts only if Lighthouse ended on the audited site (its domain or a subdomain of it); otherwise it is "not measured" and its screenshot is not kept. Screenshots are saved as `data/screenshots/<audit_id>/<device>.jpg` (the first screen, named in the audit row) and `<device>-full.webp` (the whole page, when sent), each in the format received. A run whose final address cannot be read is also "not measured". A picture is kept only if it starts and ends like a JPEG, PNG or WebP and is at least 500 bytes. The API key is removed from every PageSpeed answer before it is read, logged or stored.

**Not in v1:** subjective "looks outdated" judgments. These need an AI vision model (paid). Planned later as an optional flag (Section 21).

## 11. SEO audit: checks (rule-based)

| Code | Check | Severity |
|---|---|---|
| `SEO_MISSING_TITLE` | Homepage or key page has no `<title>` | high |
| `SEO_BAD_TITLE_LENGTH` | Title < 15 or > 65 characters | low |
| `SEO_DUPLICATE_TITLES` | ≥ 2 crawled pages share the same title | medium |
| `SEO_MISSING_META_DESC` | No meta description on the homepage | medium |
| `SEO_NO_H1` | Homepage has no `<h1>` | medium |
| `SEO_MULTIPLE_H1` | Homepage has > 1 `<h1>` | low |
| `SEO_MISSING_ALT` | > 30% of images have no alt text | medium |
| `SEO_NO_SITEMAP` | `/sitemap.xml` (or the one in robots.txt) returns 404 | medium |
| `SEO_NO_ROBOTS` | `/robots.txt` missing | low |
| `SEO_NOINDEX_HOMEPAGE` | Homepage has `noindex` | high |
| `SEO_NO_CANONICAL` | No canonical tag on the homepage | low |
| `SEO_NO_SCHEMA` | No JSON-LD / schema.org markup (e.g. LocalBusiness/Organization) | medium |
| `SEO_NO_OG_TAGS` | No Open Graph title/image (bad link previews when shared) | low |
| `SEO_THIN_CONTENT` | Homepage visible text < 250 words | medium |
| `SEO_META_KEYWORDS_STUFFED` | `<meta name="keywords">` present with > 10 terms (Google ignores this tag; a sign of outdated SEO) | low |
| `SEO_TITLE_TOO_BROAD` | Homepage title lists ≥ 4 different services/topics (≥ 3 separators like `,` `|` `-` `&`), so no single topic ranks well | medium |
| `SEO_PSI_SEO_SCORE` | PSI SEO category score < 80 | medium |

**Choosing what goes in the email:** the review screen pre-ticks the top 3 findings by severity (high > medium > low), with at most 2 from one category, so the email mentions both design and SEO where possible. Aysha can change the selection.

## 12. Contact finder

Goal: the best person to talk to about a redesign/SEO, in priority order: **Founder / Co-founder / Owner / CEO / Managing Director → Marketing Head/Manager → General Manager → generic inbox.**

Methods, in order. Each candidate stores its `source_url` + `source_snippet`.

1. **Schema/JSON-LD on any crawled page:** `Person`, `founder`, `employee` fields.
2. **Impressum page (Switzerland, top priority for `ch`):** Swiss and German-language business sites usually have an `Impressum` / `Mentions légales` / `Note legali` page that names the owner or managing director (`Inhaber`, `Geschäftsführer`, `Geschäftsführung`, `Verantwortlich`) and often a direct email. The crawler always fetches it when linked, usually from the footer.
3. **About/Team/Leadership pages:** find text blocks where a person-like name (2–3 capitalised words, not in a stop-list of common nav words) sits near a role keyword. Page names and role keywords are **multilingual** and stored in config per region (Section 22a):
   - English: `founder`, `co-founder`, `owner`, `ceo`, `managing director`, `md`, `director`, `principal`, `managing partner`, `general manager`, `marketing manager`, `head of`
   - German (CH): `Gründer`, `Gründerin`, `Inhaber`, `Inhaberin`, `Geschäftsführer`, `Geschäftsführerin`, `Partner`, `Leitung`; pages `Über uns`, `Team`, `Kontakt`, `Impressum`
   - French (CH): `fondateur`, `fondatrice`, `propriétaire`, `directeur`, `directrice`, `gérant`; pages `À propos`, `Équipe`, `Contact`, `Mentions légales`
   - Italian (CH): `fondatore`, `titolare`, `direttore`; pages `Chi siamo`, `Contatti`, `Note legali`
   - UAE: English roles above plus `Founder & CEO`, `Managing Partner`, `Clinic Director`, `Medical Director`; Arabic pages `من نحن` (about) and `اتصل بنا` (contact) are fetched, but names are only taken from Latin-script text in v1.
   - Doctors (common in UAE clinics): `Dr`/`Dr.` before a name is kept for `{greeting_name}` (Section 14.2).
4. **Footer / contact page:** sometimes names the owner.
5. **TinyFish Search (fallback, max 2 queries per site):**
   - `"<Company Name>" founder OR owner OR CEO`
   - `"<domain>" founder linkedin`
   - Parse only the **search result titles/snippets** (e.g. "Jane Doe – Founder – Acme | LinkedIn"). Never fetch the LinkedIn page itself.
   - Company name comes from: `og:site_name` → schema `Organization.name` → homepage `<title>` (cleaned) → domain.
6. If nothing is found, there's no contact and the email falls back to a generic inbox, with first-name placeholders using the fallback text (Section 14).

**Rank:** candidates found on the site itself rank above search results; Founder/Owner roles rank above Marketing ones. Aysha can choose a different candidate or type one manually on the review screen.

## 13. Email finder (free methods only)

In order, collecting all candidates:

1. **Found on site** (`confidence = verified` if the address is on the company's own domain and next to the person's name; otherwise `likely`):
   - `mailto:` links, plain-text emails, simple obfuscations (`name [at] domain [dot] com`, `name(at)domain.com`).
   - Ignore image-file false positives (`logo@2x.png`) and third-party addresses (wix, sentry, example.com).
2. **Pattern guess** for the top contact (`confidence = guess`), only if the domain has MX records:
   - Patterns: `first@`, `first.last@`, `firstlast@`, `flast@`, `f.last@`, `last@`.
   - If the site shows any personal-looking email for *another* person (e.g. `rahul.mehta@`), infer the company's pattern from it and rank that pattern first (still `confidence = guess`).
3. **Optional SMTP mailbox check**: **off by default** (`SMTP_VERIFY_ENABLED=false`). Many Indian ISPs block outbound port 25, and many domains are catch-all (accept every address). If it's enabled and works, a passing non-catch-all result upgrades a guess to `verified`. Detect catch-all by testing a random nonsense address first.
4. **Generic inboxes** (`confidence = generic`): `info@`, `contact@`, `hello@`, `admin@`, `sales@`, `office@`, `kontakt@`. A role inbox is always `generic`, even when found on the site (`method = found_on_site`). One constructed without being seen is `method = generic_fallback` and needs `acknowledge_guess`.
5. **MX check on every candidate's domain.** No MX record means the address is discarded.

**Expected hit rate (set expectations honestly):** a correct personal email for roughly 40–60% of small-business sites; the rest fall back to a generic inbox. This is the weakest part of v1 by design (free-only).

## 14. Templates, placeholders & signature

### 14.1 Default template (provided by Aysha, 2026-12-07, locked)

Based on the email Aysha already sends by hand (example sent to Dr Mansoori Clinic, 2026-12-07).

**Subject:**
```
Quick note on {company}'s website
```

**Body:**
```
Hi {greeting_name},

I'm Aysha from Webforest, a full-stack marketing agency.

I came across {company} and noticed a few opportunities to strengthen your online presence and attract more relevant enquiries:

{issues_list}

At Webforest, we help businesses grow through SEO, website optimisation, content strategy, and broader digital marketing solutions.

Would you be open to a brief conversation about how {company} could turn these opportunities into {outcome}?

Best regards,

{signature}

{opt_out}
```

`{issues_list}` renders as a bulleted list, one line per selected finding, in the format **Bold label:** detail. For example:
- **Gmail address on a business site:** A branded email would build trust.
- **Dental and skin on one page:** The title mixes implants, Botox and laser hair removal.
- **Keywords tag is long:** Google ignores it; real content depth is the gap.

Every finding code has **two** fixed text templates: a short `email_label` (2–6 words) and an `email_detail` (one sentence, ≤ 15 words, giving the **problem + the fix or benefit**, e.g. "A branded email would build trust."). The review screen also shows each finding's full problem, evidence and suggested solution for Aysha's own reference, even though only the short label + detail go in the email. These map 1:1 to the `Opp1 Title` / `Opp1 Detail` columns the current Apps Script uses. Aysha edits their wording in the draft body before sending; the stored finding is not changed. The per-code `title`, `problem` and `solution` texts live in one config file.

### 14.2 Placeholders

| Placeholder | Value | Fallback if missing |
|---|---|---|
| `{greeting_name}` | First name, or "Dr {last_name}" when the contact's name starts with Dr/Dr. (e.g. "Hi Dr Mansoori") | `there` (so "Hi there,") |
| `{first_name}` / `{full_name}` | Contact's name | `there` / removed |
| `{company}` | Company name (Section 12's company-name logic) | the domain |
| `{domain}` | e.g. `acme.com` | n/a |
| `{issues_list}` | Selected findings, 2–3 bullets, formatted as above | **required**, at least 2 findings, otherwise send is blocked |
| `{outcome}` | Business outcome phrase | Picked by keyword from the site (see below); always editable on the review screen |
| `{signature}` | Aysha's HTML signature (14.3) | **required** |
| `{opt_out}` | `If you'd rather not hear from me, just reply "no" and I won't email again.` (small grey text) | **required** |

**`{outcome}` defaults, chosen by keywords found on the homepage/title** (stored in config, easy to edit):

| Site keywords | Default outcome |
|---|---|
| dental, dentist, clinic, hospital, doctor, skin, derma, physio | `more patient enquiries from Google` |
| restaurant, cafe, bakery | `more table bookings and orders` |
| plumber, electrician, cleaning, repair, contractor, HVAC | `more service calls from local searches` |
| real estate, property, realty | `more qualified buyer and seller leads` |
| salon, spa, beauty | `more appointment bookings` |
| law, lawyer, advocate, legal | `more client consultations` |
| *(no match)* | `more qualified enquiries from Google` |

### 14.3 Signature (locked, copied from Aysha's current Apps Script, 2026-12-07)

**Important technical note:** the Gmail API does **not** add the signature saved in Gmail settings. Emails sent through the API go out exactly as built. So the signature has to be part of the email the tool builds, the same way the current Apps Script does it.

Stored in `app/email_assets/signature.html`, with a plain-text version in `signature.txt` (not hardcoded in Python; shown read-only on the Settings page, with the `cid:` images swapped for data URIs in every browser preview). Exact HTML, ported from the Apps Script:

```html
<table cellpadding="0" cellspacing="0" style="font-family:Verdana,Geneva,sans-serif;margin-top:12px"><tr>
  <td style="padding-right:16px;border-right:1px solid #ccc;vertical-align:top">
    <img src="cid:logo" width="120" alt="Webforest">
  </td>
  <td style="padding-left:16px;font-size:13px;line-height:1.6;vertical-align:top">
    <div style="font-size:16px;font-weight:bold;color:#222">Aysha</div>
    <div style="color:#6cc24a">Business Consultant</div>
    <div style="margin-top:8px;color:#444">+91 9328558988</div>
    <div style="color:#444">connect@webforest.agency</div>
    <div><a href="https://www.webforest.agency" style="color:#6cc24a;text-decoration:none">www.webforest.agency</a></div>
    <div style="margin-top:8px">
      <a href="https://www.facebook.com/webforestagency/"><img src="cid:fb" width="26" height="26" alt="Facebook" style="border:0"></a>
      &nbsp;
      <a href="https://www.linkedin.com/company/webforest-llp/"><img src="cid:li" width="26" height="26" alt="LinkedIn" style="border:0"></a>
    </div>
  </td>
</tr></table>
```

**Images:** inline (CID) images, the same method as the current script (`inlineImages`). The three files are copied from the Drive "logos" folder into `app/email_assets/`:
- `webforest-logo.png` → `cid:logo`
- `facebook-icon.png` → `cid:fb`
- `linkedin-icon.png` → `cid:li`

The Gmail API sender builds a `multipart/related` message with these as inline parts (`Content-ID: <logo>` etc., `Content-Disposition: inline`). Every image keeps its `alt` text so the signature still reads correctly when images are blocked.
*(Optional later: switch to hosted HTTPS image URLs on webforest.agency, which makes emails slightly lighter. Not needed for v1, since the CID approach already works in Aysha's current sends.)*

### 14.4 Email format & styling

- Body wrapper, copied from the current script: `<div style="font-family:Verdana,Geneva,sans-serif;font-size:13px;color:#222;line-height:1.6">`. Each paragraph is a `<p>`. Bullets are `<ul><li><b>{label}:</b> {detail}</li></ul>`. The opt-out is `<p style="color:#888;font-size:12px">…</p>`.
- MIME structure: `multipart/alternative` → (1) plain-text part, (2) `multipart/related` containing the HTML + 3 inline images.
- **Improvement over the current script:** the plain-text part is a real text version of the email (greeting, bullets as `- Label: detail`, signature as plain lines). The script currently sends "Please view this email in HTML." as its plain-text part, which looks spammy to filters.
- From display name: `Aysha | Webforest`.
- Every inserted value is HTML-escaped, so a company name containing `<` or `&` can't break the layout.
- No tracking pixels, no link shorteners, no file attachments. The only links are the website, Facebook and LinkedIn in the signature.

### 14.5 Rules

- Rendering is plain Python substitution, **no AI rewriting** in v1. The email keeps Aysha's exact wording; only placeholders change.
- Any `{...}` left unfilled after rendering **blocks sending**, with a clear message.
- **Tone guard:** labels and details are factual and polite, framed as "opportunities" (matching the template's wording), never insulting. Example: "Homepage loads slowly on mobile", not "Your site is terrible".
- **Fact guard:** every bullet must come from a stored finding with evidence (Section 3). Aysha can edit wording, but the review screen shows each finding's evidence next to its bullet so edits stay truthful.
- The review screen shows a **live preview** that looks like the final email, including the signature.

## 15. Sending rules (Gmail API, personal Gmail)

**One-time setup** (documented in README):
1. Create a Google Cloud project, enable the Gmail API.
2. OAuth consent screen: External, **Testing** mode, add Aysha's Gmail as a test user.
3. Create an OAuth client (Desktop or Web, with redirect `http://localhost:8000/auth/google/callback`), download `client_secret.json` to `secrets/`.
4. Scopes: **`gmail.send`** (sending) and **`gmail.readonly`** (only to detect "no" replies, Section 15a). Nothing broader. No modify, delete or label permissions.
5. Known annoyance: in Testing mode, Google refresh tokens expire after about 7 days. The app must detect `invalid_grant`, show a "Reconnect Gmail" banner, and never crash.

**Pre-send checks, all enforced server-side in `POST /drafts/{id}/send`, in this order** (HTTP status, error code):
1. `confirm: true` present. (400 `confirm_required`)
2. The draft is not already `sent`. A `failed` draft may be retried. (409 `already_sent`)
3. Gmail is connected and the token is valid. (401 `gmail_not_connected`)
4. An opt-out check (15a) has succeeded in the last 10 minutes, or succeeds now. If it fails, nothing is sent. (503 `optout_check_failed`)
5. Emails sent in the last 24h (rolling) < `DAILY_SEND_CAP`; log `send_blocked_cap`. (429 `daily_cap_reached`)
6. At least `MIN_SECONDS_BETWEEN_SENDS` (default 20s, matching the script's `GAP_SECONDS` lower bound) since the last send. (429 `gap_too_short`, with `retry_after_seconds`)
7. Recipient email, recipient domain and audit domain are not in `suppression`. (409 `suppressed`)
8. None of the audit domain, recipient address or recipient domain has been contacted before (sent drafts, and `prior_contacts` as matched in 15b). (409 `already_contacted`)
9. No unfilled placeholders; subject and body not empty; signature and opt-out available. (422 `content_invalid`)
10. Recipient is a stored candidate for this audit, with valid syntax and an MX record. (422 `recipient_invalid`)
11. If `confidence = guess` or `method = generic_fallback`: `acknowledge_guess: true`. (409 `guess_not_acknowledged`)
12. If the region profile has `require_extra_confirm`: `acknowledge_compliance: true`. (409 `compliance_not_acknowledged`)

A Gmail API failure returns 502 `gmail_send_failed`.

**One send at a time:** checks, send and recording run under a single lock. Checks 2, 5, 6 and 8 also read `data/send_recovery.log`.

**Free email providers:** the list lives in `app/config_files/email_providers.yaml` and can be edited without code changes (starting list in Section 20a). For an address on one of these providers, suppression and dedupe use the **full address only**, never the provider's domain. For a company domain they cover the **whole domain**. This applies to checks 7 and 8 and to 15a, 15b and 15c. It is separate from the list used by the `DESIGN_FREE_EMAIL_ON_SITE` check.

**Opt-out suppression rule** (used by 15a, 15b, 15c and `not_interested`), reason `unsubscribed`:
- always suppress the person's email address;
- also suppress its domain, unless it is a free email provider;
- also suppress the business's website domain, when known (from the audit or the imported row).

An existing `manual` entry for the same value is changed to `unsubscribed`, so it can't be deleted.

**On send:** build a MIME message (From = Aysha's Gmail, display name from settings), send through `users.messages.send`, store `gmail_message_id`, set draft `sent`, set audit `outreach_status = sent`, write `event_log`.

**Write criticality (same pattern as the previous project):**
- *Must-succeed:* recording that an email was sent. If the Gmail send succeeds but the DB write fails, log the `gmail_message_id` to a local fallback file (`data/send_recovery.log`) so the dedupe/cap logic can't silently lose a send.
- *Best-effort:* `event_log` rows, wrapped in try/except and never failing the request.

**Deliverability guidance shown in the UI:**
- The account is already sending about 40/day via the Apps Script, so the default cap is 40. If bounce or spam rates rise, lower `DAILY_SEND_CAP`.
- **The cap only counts emails sent by this tool.** It can't see emails sent by the Apps Script. If both run on the same day, Gmail's own limit (about 500/day for a personal account) covers both, so stop the Apps Script trigger (`stopAutoSend()`) or lower both caps.
- Keep emails short, no tracking, no attachments; the only links are in the signature.
- If a bounce comes back, mark the audit `bounced` (auto-suppresses).

### 15a. Opt-out replies ("no") — automatic suppression

Prompted by a real reply on 2026-12-07 (a Swiss law firm answered "no" to the opt-out line). People reply "no" exactly as the opt-out line asks, so the tool must catch those replies **without depending on Aysha remembering to mark them by hand**.

- **Extra OAuth scope:** `gmail.readonly`, used only to search for replies. It is requested at the same one-time Gmail connect step, so no extra setup is needed.
- **Check:** Gmail search `in:inbox newer_than:60d` limited to threads containing a message the tool (or the old Apps Script) sent. A reply counts as an **opt-out** if its new text (after removing quoted history and signatures) is short (≤ 10 words) and matches: `no`, `no thanks`, `no thank you`, `not interested`, `stop`, `unsubscribe`, `remove me`, `please remove`, `take me off`, `nein`, `nein danke`, `kein interesse`, `non`, `non merci`, `pas intéressé`. Matching is case-insensitive and ignores punctuation. Replies are found by Gmail thread (for messages the tool sent) and by sender address (sent drafts and `prior_contacts`). For imported contacts with no audit, only `suppression` is updated.
- **Action:** apply the opt-out suppression rule (Section 15) to the sender, set the audit's `outreach_status = not_interested`, and write `event_log`. The suppression is permanent.
- **When it runs:** on app start, before every send (cached for 10 minutes so it doesn't slow down sends), and with a "Check replies now" button.
- **Anything ambiguous** (a longer reply, a question, an out-of-office) is **not** auto-classified. It is saved in `replies` as `needs_review` and shows on the History page as "Replied: needs your review" until Aysha resolves it.
- **The tool never sends anything in response** to a reply. There's no auto-reply or confirmation email.

### 15b. Import history from the current Apps Script

Aysha has already emailed prospects through the Apps Script + Google Sheet (e.g. Dubai_Dental, Plumbers sheets). The new tool must **never re-email** any of them.

- `POST /import/history` takes a CSV export of each sheet (columns `Email`, `Company Name`, `Status` and a website column, plus optional others). Headers are matched case-insensitively, ignoring surrounding spaces. The website column may be headed `Website`, `Website URL`, `URL` or `Site`.
- **Row's domain:** the website value, normalised with the same function as `POST /audits` (lowercase host without `www.`; a missing `http(s)://` is accepted). If the website is empty or not a valid address, use the email's domain, but only if it isn't a free email provider; otherwise the domain is null.
- Every row with a `Status` starting with `Sent` is saved in `prior_contacts` with that domain, which is then recorded as already contacted (Section 3, rule 5). Imports don't count towards the daily cap.
- **Dedupe against imports** (`POST /audits` and send check 8) blocks any of: the row's domain; its email address; its email's domain, unless that is a free email provider.
- The import response reports any row it could not use, with the reason, so nothing is dropped silently.
- Rows can also be marked opted-out in the CSV (e.g. a `Status` of `No` / `Unsubscribed`). These go straight into `suppression` (opt-out suppression rule, Section 15).
- Known opt-out to add on day one: **Berner Anwälte (Bern)**. Use the exact domain from the `info@` address it replied from. The opt-out reply check (15a) will also find it automatically, since it searches replies to old Apps Script emails too.
- Import is idempotent: importing the same CSV twice creates no duplicates.

### 15c. Delete this contact

`DELETE /audits/{id}/contact`, from a button on the History page. The confirm dialog says this person and company will never be emailed again. In one transaction:
1. Apply the opt-out suppression rule (Section 15) to every address stored for the audit (candidates and draft recipients). Suppression entries are always kept.
2. Delete the audit's `contacts`, `email_candidates` and unsent drafts. Sent drafts stay, because the cap and dedupe need them; their `contact_id` becomes null.
3. Log `contact_deleted`, with no name or address in `detail`.

Refused with 409 while the audit is running.

## 16. Decision step (plain Python, no framework)

A function `evaluate_readiness(audit) -> Readiness` runs after the audit completes and decides what the review screen shows:

```
if audit.status == failed:
    → show error + Rerun button. No draft possible.

elif domain already sent OR suppressed:
    → BLOCK. Show "Already contacted on <date>" / "Suppressed".

elif no email candidate at all (not even generic):
    → status "no_contact". Allow manual entry only.

elif number of findings with severity high/medium == 0:
    → WARN "Low opportunity: site looks healthy". Pre-select Skip, but allow continuing.

elif best email confidence == guess:
    → WARN "Email is a pattern guess, may bounce". Require acknowledge_guess at send.

elif best email confidence == generic:
    → INFO "Sending to generic inbox". {first_name} will use fallback "there".

else:
    → READY. Pre-fill the draft with the default template + top 3 findings.
```

`readiness.state` is one of, in the order of the branches above: `failed`, `blocked`, `no_contact`, `low_opportunity`, `guess_email`, `generic_email`, `ready`. It is null while the audit is running and is not stored. It only controls what is shown; the send route re-checks everything.

This logic is the core "agentic" part. Aysha should be able to explain and rebuild it without AI help.

## 17. Error handling

| Failure | Behaviour |
|---|---|
| URL unreachable / DNS fails / timeout (15s per page) | Audit `failed` with a clear message ("Site didn't respond within 15s") |
| Site blocks crawler (403/429/Cloudflare or other bot check) | Don't try to get past it (Section 3, rule 7): no other fetcher. Record the page as blocked, skip it and continue; if the homepage is blocked, fail the audit |
| robots.txt can't be read: 429 or 5xx, or it redirects somewhere we never fetch (another domain, social site, local or IP address, login/account/admin/basket path) | Treat the site as disallowed: don't crawl, and fail the audit with a clear message. (Other 4xx means there are no rules.) If robots.txt or the homepage redirects to another ordinary domain, the message is "<domain> redirects to <new domain>. Run the audit on <new domain> instead." |
| A hostname resolves to a loopback, private, link-local or reserved IP | Don't connect, for pages or robots.txt. Record why; if it's the homepage, fail the audit |
| A page redirects (any hop) to another domain, a social site, a local or private address, or a login/account/admin/basket/file path (English, German, French and Italian names, matched as whole path segments) | Don't request the target. Stop that page and continue; for a skipped path, record a `fetch_error`. If it's the homepage, fail the audit |
| Page loads but is empty without JavaScript | Fetch it through TinyFish |
| TinyFish error / rate limit | Retry once, then use httpx only for the rest of that audit; log the event |
| TinyFish daily limit reached | Use httpx only; log the event |
| Crawl longer than `CRAWL_TIME_BUDGET_SECONDS` (default 90) | Start no new pages, keep what was collected, log the event. A page already being fetched finishes, and the homepage is always fetched (except below) |
| A page labelled `text/html` is really a file (PDF, image, archive; judged by its first bytes) | Not a page: keep a record with `fetch_error` `not_html: <type>`, no content. If it's the homepage, fail the audit |
| A page's HTML is identical to one already stored (a rendered page: raw and rendered HTML both) | Don't store it again: keep a record with `fetch_error` `duplicate_content: same HTML as <address>` and don't follow its links. It still uses one of the 15 page slots. `/home`, `/index` and `/home-page` at the site root count as the homepage, unless the homepage is a splash page: fewer than 10 visible words in its own HTML (whether or not TinyFish ran or returned anything) and a link to one of them, as on a "Click to enter" page. Then the link is followed |
| The homepage has no links that may be crawled | Not an error. Log a `no_internal_links_found` event and flag the crawl result (`no_internal_links`) |
| robots.txt sets a `Crawl-delay` | Honour it in full, never under 1s. The crawl time budget limits the total: a page isn't started if its wait would reach the budget. If one wait is longer than the whole budget, don't crawl: fail the audit with a message saying so |
| PageSpeed API error / timeout (60s) | Skip PSI-based findings; mark them "not measured" (don't invent scores); audit still completes |
| PageSpeed gives no screenshot, or it cannot be saved | Continue without the screenshot; nothing else is put in its place |
| Gmail token expired | "Reconnect Gmail" banner; send returns 401 with a clear message |
| Gmail API error | Draft `failed` with the error stored; nothing marked as sent; retry allowed |
| Any check throws | Catch per check, log it, continue the other checks. One broken check must not fail the whole audit. |

Target audit time: **under 60 seconds** per site (PSI is the slowest part; run it in parallel with crawling).

## 18. Project structure

Two apps in one repo, both running locally: **backend** (FastAPI, `http://localhost:8000`, API only) and **frontend** (Next.js, `http://localhost:3000`). A single `start.ps1` launches both.

```
<repo root>/                 ← the existing repository folder; do not create a nested one
├── PROJECT_SPEC.md          ← this file
├── AGENT_PERSONAS.md        ← persona prompts for every AI session
├── README.md
├── start.ps1                ← starts backend + frontend together
├── backend/
│   ├── .env.example
│   ├── requirements.txt
│   ├── app/
│   │   ├── main.py          ← FastAPI app, CORS allows only http://localhost:3000
│   │   ├── config.py        ← settings + thresholds
│   │   ├── config_files/    ← regions.yaml, email_providers.yaml, finding_texts.yaml
│   │   ├── migrations/      ← numbered SQL files (Section 20a)
│   │   ├── db.py            ← SQLite connection + migrations
│   │   ├── models/          ← pydantic models (request/response contracts)
│   │   ├── routers/         ← health, settings, stats, audits, drafts, templates, suppression, auth, history, replies, optouts, import
│   │   ├── services/
│   │   │   ├── fetcher.py   ← PageFetcher interface: TinyFishFetcher, HttpxFetcher
│   │   │   ├── crawler.py
│   │   │   ├── design_audit.py
│   │   │   ├── contact_emails.py ← which addresses are the business's contact
│   │   │   ├── seo_audit.py
│   │   │   ├── pagespeed.py
│   │   │   ├── screenshot.py ← saves the pictures PageSpeed sends
│   │   │   ├── contact_finder.py
│   │   │   ├── email_finder.py
│   │   │   ├── decision.py  ← Section 16
│   │   │   ├── renderer.py  ← template placeholders + signature
│   │   │   ├── gmail_sender.py
│   │   │   └── optout_checker.py ← Section 15a
│   │   └── email_assets/    ← signature.html, signature.txt, webforest-logo.png, facebook-icon.png, linkedin-icon.png
│   ├── data/                ← app.db, screenshots, raw html (gitignored)
│   ├── secrets/             ← OAuth files (gitignored)
│   └── tests/
│       ├── fixtures/        ← saved HTML pages for offline tests
│       └── eval/            ← Section 19 evaluation set
└── frontend/
    ├── lib/constants.ts     ← APP_NAME read from NEXT_PUBLIC_APP_NAME (frontend/.env.local); no hardcoded fallback
    ├── lib/api.ts           ← single API client, base URL from NEXT_PUBLIC_API_BASE_URL
    ├── lib/types.ts         ← TypeScript types mirroring backend pydantic models
    ├── app/                 ← pages (Section 18a)
    └── components/
```

### 18a. Frontend pages (Next.js App Router)

| Route | Page | Backend calls |
|---|---|---|
| `/` | **New audit:** URL box + region picker, send count for the last 24h (`12 / 40`), Gmail connection status, last opt-out check. A skipped domain opens its existing audit | `POST /audits`, `GET /health`, `GET /settings`, `GET /stats/today` |
| `/audits/[id]` | **Audit workspace:** progress while running, then the review screen (findings with evidence + checkboxes, contact, email + confidence, recipient local time, warnings, screenshot, live email preview, editable subject/body, Send/Skip), "Re-run audit" on failed or skipped audits | `GET /audits/{id}`, `GET /audits/{id}/screenshot/{variant}`, `POST /audits/{id}/rerun`, `PATCH /audits/{id}/contact`, `GET /templates`, `POST /drafts`, `GET /drafts/{id}`, `PATCH /drafts/{id}`, `POST /drafts/{id}/send`, `POST /audits/{id}/skip` |
| `/history` | All audits, filter by status/region, inline outreach-status change (`new` shows as "Audited" once the audit has completed; `not_interested` as "Not interested"), "Delete this contact" button, "Replied: needs your review" list, "Check replies now" | `GET /history`, `PATCH /audits/{id}/outreach-status`, `POST /replies/{id}/resolve`, `POST /opt-outs/check`, `DELETE /audits/{id}/contact` |
| `/settings` | Templates, signature preview, daily cap (read-only), suppression list, import old sheets (CSV), Gmail connect/reconnect | `GET /settings`, `GET /health`, `/templates`, `/suppression`, `POST /import/history`, `GET /auth/google/start` |

**Frontend rules:**
- The frontend **never** decides whether an email may be sent. Every safeguard (cap, gap, dedupe, suppression, placeholders, guess acknowledgement, Swiss extra confirmation) is enforced by the backend. The UI only shows the backend's answer clearly.
- There is no "send all" or batch button anywhere. One Send button per email, with a confirm dialog.
- No secrets in the frontend. The TinyFish/PageSpeed keys and Gmail tokens live only in the backend.
- The email preview renders the backend's rendered HTML in a sandboxed `<iframe srcdoc>`, so what Aysha sees is exactly what gets sent.
- Mobile layout isn't required (local desktop tool), but nothing should break at laptop widths.

## 19. Evaluation set

`backend/tests/eval/sites.yaml`: 15–20 entries, each with a URL, a saved HTML snapshot (so tests run offline), and expected results:
- At least 5 sites with a known founder name on the About/Impressum page (mix of UAE and CH).
- At least 3 with an email in a `mailto:`; 2 with an obfuscated email.
- At least 3 with no findable person (should fall back to generic).
- At least 3 with known SEO problems (missing title/H1/meta), and 2 "clean" sites (should show the low-opportunity warning).
- 1 http-only site, 1 site that blocks crawlers, 1 dead domain.
- At least 2 German/French-language Swiss sites (multilingual contact finding).

Record pass/fail per field (contact found? correct role? email correct? expected findings present? no false "high" findings?) in `backend/tests/eval/RESULTS.md`.

## 20. Build order (tickets)

Same workflow as the previous project: **Coder → Reviewer → fix → Tester** per ticket, with personas from `AGENT_PERSONAS.md`. One ticket ≈ one Coder session. Don't bundle. Backend tickets come first; frontend tickets build on finished, tested routes.

**Backend**

| # | Ticket | Depends on | Status |
|---|---|---|---|
| B0 | **Scaffold:** FastAPI app, CORS (localhost:3000 only), config + `regions.yaml` (UAE, CH, other) + `email_providers.yaml`, SQLite + migrations for all Section 8 tables, `.env.example`, `.gitignore`, `/health` (decisions in 20a) | — | Not started |
| B1 | **Fetcher + crawler:** `PageFetcher` interface (TinyFish + httpx), robots.txt, page prioritisation (incl. Impressum + multilingual pages), 15-page cap, delays, store `pages` | B0 | Not started |
| B2 | **SEO audit** (Section 11) + findings storage + `email_label`/`email_detail` templates | B1 | Not started |
| B3 | **Design audit** (Section 10): PageSpeed client, HTML checks, screenshots from PageSpeed | B1 | Not started |
| B4 | **Contact finder** (Section 12) incl. multilingual roles, Impressum, TinyFish Search fallback, evaluate TinyEnrich | B1 | Not started |
| B5 | **Email finder** (Section 13) incl. MX, pattern guessing, optional SMTP check | B4 | Not started |
| B6 | **Audit orchestration:** `POST /audits` background job, status updates, error handling (Section 17), decision step (Section 16), region warnings, `GET /audits/{id}`, screenshot, rerun, skip and `PATCH` contact routes | B2, B3, B5 | Not started |
| B7 | **Templates + renderer:** template CRUD, renderer (Section 14), signature + inline images, HTML + plain-text output, seed default template, `POST/GET/PATCH /drafts`, `GET /settings` | B6 | Not started |
| B8 | **Gmail OAuth + send:** OAuth flow (send + readonly), all pre-send checks (Section 15), cap, gap, recovery log, opt-out reply check (15a) + `POST /opt-outs/check`, `GET /stats/today` | B7 | Not started |
| B9 | **History, suppression, import:** history route, outreach status, reply resolve, suppression CRUD, CSV import (15b), delete contact (15c) | B8 | Not started |

**Frontend** (same stack as the previous project: Next.js + TypeScript + Tailwind)

| # | Ticket | Depends on | Status |
|---|---|---|---|
| F1 | **Scaffold:** Next.js + TS + Tailwind in `frontend/`, `constants.ts` (APP_NAME read from `NEXT_PUBLIC_APP_NAME` in the gitignored `frontend/.env.local`, no hardcoded fallback name), `api.ts` client, `types.ts`, app shell with nav (New audit / History / Settings) | B0 | Not started |
| F2 | **New audit page (`/`)** + progress view on `/audits/[id]` (polling); a skipped domain opens its existing audit | F1, B6 | Not started |
| F3 | **Review screen** on `/audits/[id]`: findings + evidence + selection, contact/email editing, warnings, screenshot, live preview, Skip, Re-run audit | F2, B7 | Not started |
| F4 | **Send flow:** confirm dialog (incl. guess acknowledgement and Swiss extra confirmation), clear display of every backend refusal (cap, gap, suppressed, unfilled placeholder, token expired) | F3, B8 | Not started |
| F5 | **History page** (`/history`) incl. "needs your review" replies, "Check replies now" and "Delete this contact" | F1, B9 | Not started |
| F6 | **Settings page** (`/settings`): templates, signature preview, cap, suppression list, CSV import, Gmail connect/reconnect | F1, B7–B9 | Not started |

**Final**

| # | Ticket | Depends on | Status |
|---|---|---|---|
| Z1 | **Evaluation set + README** (setup guide incl. Google Cloud steps, architecture diagram, known limitations), `start.ps1` | all | Not started |


### 20a. B0 decisions

**Builds:** `backend/` (app, config, DB, `/health`, tests), root `.gitignore`, `backend/.env.example`. No frontend, `start.ps1`, README, seed data or other routes.

- **Python 3.12.** `requirements.txt` pins only what B0 uses (FastAPI, uvicorn, pydantic-settings, PyYAML, tzdata, pytest, httpx for the test client). Later tickets add their own. `tzdata` is needed for time zones on Windows.
- **Run** from `backend/`: `uvicorn app.main:app --host 127.0.0.1 --port 8000`. The app must start with empty API keys and no OAuth files, and creates `data/` itself. It refuses to start, with a clear error, if `SENDER_NAME` is missing or empty, or if `APP_NAME` is missing, empty or still `[APP_NAME]`.
- **Startup checks:** before serving, a pre-flight checks the settings (including `SENDER_NAME`, `APP_NAME` and `DEFAULT_REGION`), the three YAML files (`regions.yaml`, `email_providers.yaml` and `finding_texts.yaml`, which must hold a valid label and detail for every finding code, using only the `{name}` values that code provides, Section 14.1) and the database (integrity, schema not newer than the code, migrations, a rolled-back test write). A known problem prints one line and exits non-zero; an unexpected error does the same and writes the traceback to `backend/data/logs/startup.log`.
- **Database:** standard-library `sqlite3`, no ORM. `PRAGMA foreign_keys=ON`, one connection per request or job. Path `backend/data/app.db`.
- **Migrations:** numbered SQL files in `app/migrations/`, applied at startup, tracked with `PRAGMA user_version`. Running twice changes nothing. Migrations run with foreign_keys OFF; ON DELETE rules do not fire inside a migration. PRAGMA foreign_key_check runs before commit and any violation rolls the migration back.
- **Columns:** ids and enums are TEXT (enums with a CHECK constraint, except `region`); bools INTEGER 0/1; JSON as TEXT. NOT NULL unless Section 8 says nullable. Deleting an audit cascades to pages, findings, contacts, email_candidates and drafts. `drafts.contact_id`, `drafts.template_id` and `email_candidates.contact_id` are set null when the referenced row is deleted. Index `audits.domain`, `prior_contacts.domain`, `suppression.value` and every `audit_id`. `suppression` is unique on (`value`, `type`). `outreach_status` defaults to `new`.
- **Timestamps:** `YYYY-MM-DDTHH:MM:SS.ffffffZ`, from one shared helper.
- **`/health` in B0:** `{"status": "ok", "gmail_connected": false, "last_optout_check_at": null}`.
- **Errors:** register one handler producing the Section 9 error shape, including validation errors.
- **Local protection:** CORS allows origin `http://localhost:3000` only, no credentials. Reject requests whose Host is not `localhost` or `127.0.0.1`. Reject POST/PUT/PATCH/DELETE whose `Origin` is present and is not `http://localhost:3000`, so other websites open in the browser can't trigger actions.
- **Logging:** standard `logging`, prefixed with `APP_NAME` (from `backend/.env`). Never log secrets.
- **Tests:** pytest, temporary database: health, all tables created, migrations idempotent, both config files load, foreign origin and host rejected.

**`regions.yaml`:** the key is the region code. Validate at startup and fail with a clear message. `DEFAULT_REGION` must be one of the keys. `defaults` keywords apply to every region and each region adds to them.

```yaml
defaults:
  page_keywords: [about, team, our story, leadership, contact, founder]
  role_keywords: [founder, co-founder, owner, ceo, managing director, md, director,
                  principal, managing partner, general manager, marketing manager, head of]
regions:
  uae:
    name: UAE
    timezone: Asia/Dubai
    send_window: {start: "09:00", end: "17:00"}
    workweek: [mon, tue, wed, thu, fri]
    page_keywords: ["من نحن", "اتصل بنا"]
    role_keywords: [founder & ceo, clinic director, medical director]
    compliance_notes: "UAE (checked 2026-12-07): identify yourself, give an easy opt-out and honour it immediately, make no misleading claims."
    require_extra_confirm: false
    sensitive_industries: []
  ch:
    name: Switzerland
    timezone: Europe/Zurich
    send_window: {start: "08:30", end: "17:00"}
    workweek: [mon, tue, wed, thu, fri]
    page_keywords: [Impressum, Über uns, Team, Kontakt, À propos, Équipe, Mentions légales, Chi siamo, Contatti, Note legali]
    role_keywords: [Gründer, Gründerin, Inhaber, Inhaberin, Geschäftsführer, Geschäftsführerin,
                    Geschäftsführung, Verantwortlich, Partner, Leitung, fondateur, fondatrice,
                    propriétaire, directeur, directrice, gérant, fondatore, titolare, direttore]
    compliance_notes: "Switzerland: anti-spam law (UWG Art. 3 o) applies. This email is individual, identifies you and has an opt-out."
    require_extra_confirm: true
    sensitive_industries: [law, lawyer, Anwalt, Anwälte, Rechtsanwalt, Kanzlei, avocat, avvocato, notary, Notar]
  other:
    name: Other
    timezone: null
    send_window: null
    workweek: null
    page_keywords: []
    role_keywords: []
    compliance_notes: "Check this country's anti-spam and data protection rules before sending."
    require_extra_confirm: false
    sensitive_industries: []
```

A null `timezone` hides the local time and the send-window warning.

**`email_providers.yaml`** (validated at startup; entries are lowercase domains):

```yaml
free_email_domains: [gmail.com, googlemail.com, yahoo.com, hotmail.com, outlook.com, live.com,
                     icloud.com, aol.com, proton.me, protonmail.com, rediffmail.com,
                     bluewin.ch, gmx.ch, gmx.net, emirates.net.ae, eim.ae]
```

## 21. Open items (decide before the noted ticket)

1. ~~Email template text~~: **resolved 2026-12-07**, see Section 14.1.
2. ~~Signature assets~~: **resolved 2026-12-07**, HTML, links and image files taken from the current Apps Script (Section 14.3). Only remaining step: download the 3 PNGs from the Drive "logos" folder into `app/email_assets/`. If targeting US/EU, add a postal address line to the signature.
3. ~~Confirm TinyFish free limits~~: **resolved 2026-12-07** from the dashboard (Section 6).
4. ~~Target geography~~: **resolved 2026-12-07**. Current targets are **Dubai (UAE) and Switzerland**, and they will keep changing, so regions are config-driven country profiles (Section 22a), not hardcoded. Adding a new country = adding one profile.
5. ~~Email language~~: **resolved 2026-12-07: English everywhere**, for every region. No translated templates. Findings for non-English sites are still written in English (e.g. "The title is just 'Berner Anwälte', with no city or practice area"); quoted site text stays in its original language.
6. **Swiss compliance check (before sending to Swiss prospects at volume):** see Section 22a. Get a quick opinion from a Swiss lawyer or trusted local contact.
7. ~~Frontend choice~~: **resolved 2026-12-07: Next.js + TypeScript + Tailwind** (Sections 6, 18a).
8. **v2 backlog (not now):** CSV batch mode, follow-up sequences, AI design critique from screenshot (paid model, behind a flag), paid email-finder fallback (Hunter/Apollo), Google Workspace sending domain, full reply detection/classification beyond opt-outs.

## 22. Compliance, regions & risk notes

*(Not legal advice. Rules were checked on 2026-12-07. Re-check when targets change.)*

### 22a. Country profiles (config-driven)

Targets change often, so everything country-specific lives in `app/config_files/regions.yaml`, one block per region. **Adding a new country means adding one block, with no code changes.** Each profile holds:

| Field | Purpose |
|---|---|
| `name`, `code` | e.g. `Switzerland`, `ch` |
| `timezone` | For the "recipient's local time" display and send-window warning |
| `send_window` | Recipient's local business hours, e.g. `09:00–17:00`, weekdays |
| `workweek` | e.g. `Mon–Fri` |
| `page_keywords` | Extra page names to prioritise when crawling (Impressum, Über uns, من نحن…) |
| `role_keywords` | Extra role words for the contact finder (Section 12) |
| `compliance_notes` | Shown as a reminder banner on the review screen |
| `require_extra_confirm` | If `true`, the send dialog shows the compliance note and needs one extra tick |
| `sensitive_industries` | Words that trigger the high-complaint-risk warning (may be empty) |

**Send-window warning (not scheduling):** the review screen shows "It's 15:40 in Zurich" or "It's 22:10 in Dubai, outside business hours", and warns, without blocking, when sending outside the recipient's window. Sending is always a manual click, so there's no scheduled sending in v1.

**Starting profiles:**

**🇦🇪 UAE / Dubai (`uae`)**
- Timezone `Asia/Dubai` (UTC+4, 1h30 behind IST). Send window 09:00–17:00 local, which is 10:30–18:30 IST. Workweek **Mon–Fri** (the UAE moved to a Monday–Friday week in 2022).
- Rules: the TDRA's Regulations on Unsolicited Electronic Communication cover unsolicited messages with a UAE link, and its rules stress consent, record-keeping and penalties. The UAE PDPL (Federal Decree-Law 45/2021) also applies, while free zones like DIFC and ADGM keep their own data protection laws. Guidance for email is less centralised than for phone calls. Some sources say B2B email is exempt from consent rules, but those are vendor blogs, not legal sources. **Treat it as: clearly identify yourself, give an easy opt-out, honour it immediately, make no misleading claims, and keep volume low and personal.** The template already does all of this.
- `require_extra_confirm: false`

**🇨🇭 Switzerland (`ch`)**
- Timezone `Europe/Zurich` (UTC+1 in winter, which is 4h30 behind IST; UTC+2 in summer, 3h30 behind). Send window 08:30–17:00 local, which is about 13:00–21:30 IST in winter. Workweek Mon–Fri.
- **Stricter rules. Read before sending at volume.** Under Art. 3(1)(o) of the Swiss Unfair Competition Act (UCA/UWG), mass advertising with no direct connection to something the recipient requested needs the recipient's prior consent, and every message must name the sender correctly and offer an easy opt-out. A deliberate breach can be punished as a crime under Art. 23 UCA, although case law so far has been fairly lenient. Data protection is covered separately by the revised Federal Act on Data Protection (FADP/nDSG).
- What this means for the tool: the law targets **mass** advertising. Individually researched, one-at-a-time emails reviewed by a human are arguably different, but that's an interpretation, not a guarantee. **Get a quick opinion from a Swiss lawyer or trusted local contact before scaling Swiss outreach (open item 6).** Until then, the tool's safeguards are: one email per domain, no bulk, a clear sender, a free and simple opt-out, and immediate suppression.
- `require_extra_confirm: true`. The send dialog shows: "Switzerland: anti-spam law (UWG Art. 3 o) applies. This email is individual, identifies you and has an opt-out."
- Practical: many Swiss sites are in German, French or Italian. **Emails are always in English** (decided 2026-12-07), and findings are still detected because the checks are language-independent.
- **Real-world signal (2026-12-07):** a Bern law firm (Berner Anwälte, emailed 2026-12-04 via the Apps Script) replied "no" within about a minute. The opt-out worked as intended, and the domain must never be emailed again. Lesson: **Swiss law firms are the audience most likely to know UWG Art. 3(1)(o).** The `ch` profile gets a `sensitive_industries` list (`law`, `lawyer`, `Anwalt`, `Anwälte`, `Rechtsanwalt`, `Kanzlei`, `avocat`, `avvocato`, `notary`, `Notar`). When the site matches, the review screen shows a red warning: "Swiss law firm: high complaint risk, consider skipping." It warns but doesn't block.

### 22b. General risks

- **Gmail account risk:** a personal Gmail used for cold outreach can be rate-limited or suspended if bounces or spam complaints are high. Mitigations are built in (daily cap, delays, dedupe, suppression, confidence warnings). Long term, moving to a separate Google Workspace domain is recommended (v2).
- **Data minimisation:** store only what's needed (name, role, email, source link). The suppression list and "delete this contact" action (Section 15c) support opt-out and deletion requests in every region. Deletion is partial (Section 24, KI-1).
- **Crawling etiquette:** robots.txt respected, low page cap, polite delays, honest User-Agent.
- **Changing targets:** when a new country is added, check its anti-spam and data protection rules and record them in its profile's `compliance_notes`, with the date checked.

## 23. Definition of done (v1)

- Enter a URL and get, in under ~60s, a review screen with design + SEO findings (each with evidence), a contact (with source), and an email with a confidence label.
- Send one email from Aysha's Gmail with all pre-send checks enforced server-side.
- The daily cap, dedupe, and suppression are each proven by a test.
- Evaluation set (15–20 sites) has documented results.
- README lets a fresh machine get running, including the Google Cloud OAuth setup.
- Aysha can explain every route, every table, and the decision step from memory.

## 24. Known issues log

*(Reviewer/Tester findings get logged here per ticket, same as the previous project.)*

| ID | Logged | Issue | Status |
|---|---|---|---|
| KI-1 | 2026-12-07 | "Delete this contact" (15c) is not full erasure. The address, and possibly the name, stays in sent drafts, `suppression`, `prior_contacts`, `replies` and saved page copies. A request for full erasure has to be handled by hand, keeping the suppression entry. | Accepted limitation for v1 |
| KI-2 | 2026-12-07 | (B0 review N5) The database accepts empty strings as a contact's source: it only requires `source_url` and `source_snippet` to be non-null. | Open. B4 must never save `''` |
| KI-3 | 2026-12-07 | (B0 review N7) Some log lines lack the `APP_NAME` prefix: Uvicorn's own lines, including the traceback of an unhandled error. | Open, not fixed |
| KI-4 | 2026-12-07 | (B0 review N8) A database newer than the code starts without complaint. WebSocket requests skip the host check (there are no WebSocket routes). | Database part fixed: the app refuses to start. WebSocket part open: add the check with any WebSocket route |
| KI-5 | 2026-12-07 | `/docs` origins stay blocked, so POST/PUT/PATCH/DELETE from Swagger get 403 (`/docs` runs third-party script from a CDN). Use `curl.exe` or `Invoke-RestMethod` for manual testing. | Decided, by design |
| KI-6 | 2026-12-07 | `foreign_key_check` covers the whole DB, so an orphan row from a manual edit would block the next migration with a misleading "Migration X breaks foreign keys" message. Fails safely. | Open, not fixed |
| KI-7 | 2026-12-07 | Z1 must check that `start.ps1` runs uvicorn with `--host 127.0.0.1`; the loopback test only covers `python -m app.main`. | Open, check in Z1 |
| KI-8 | 2026-12-07 | A refused CORS preflight returns plain text (such as `Disallowed CORS origin`) with 400, not the Section 9 error shape. Only the browser sees it; the request it guards is never sent. `test_refused_preflight_uses_the_one_error_shape` is marked expected-to-fail because of this. | Accepted, not fixed |
| KI-9 | 2026-12-07 | Full test suite takes ~80-100s because preflight tests start real servers. | Open, not fixed |
| KI-10 | 2026-12-07 | A failed integrity check says 'restore a backup', but an older backup may lose recent sends and opt-outs; for index damage, REINDEX is usually safe. Improve the message/recovery before B8. | Open, fix before B8 |
| KI-11 | 2026-12-07 | (For B6) Dedupe must use the registrable domain (e.g. example.com for blog.example.com) so one business isn't emailed twice. | Open, for B6 |
| KI-12 | 2026-12-07 | (B1 review B2) Bot-check detection is marker-based; an unfamiliar bot check could still reach TinyFish. | Open. Add markers as they are found |
| KI-13 | 2026-12-07 | (For B6) `crawl_site` raises `CrawlError` for expected failures, but other exceptions are possible (e.g. the database can't be opened). B6 must catch all exceptions from `crawl_site`, so no audit is left stuck as running. | Open, for B6 |
| KI-14 | 2026-12-07 | (B1 review) Before using TinyFish, only redirects written in the page are seen (meta refresh, inline script). One in an external `.js` file or built at run time is not, so TinyFish could follow it, even to a social site. A result that ends off the site is thrown away. | Open, not fixed |
| KI-15 | 2026-12-07 | (B1 review) A hostname's IPs are checked, then httpx looks the name up again to connect. A DNS server that changes its answer in between (DNS rebinding) could get a private address through. Needs a deliberately hostile site. Fix would be connecting to the checked IP. | Open, not fixed |
| KI-16 | 2026-12-08 | If only robots.txt is hosted on another domain (e.g. a CDN), the N1 message wrongly suggests auditing that domain; the site is correctly not crawled. | Accepted, not fixed |
| KI-17 | 2026-12-09 | (B1 Tester round) "The homepage has no crawlable internal links" is reported only on the crawl result (`no_internal_links`), not in `event_log`: that table's `event_type` is a CHECK-constrained list with no suitable value, so recording it needs a new event type and a migration (004). Decide before B6, which owns what is stored about an audit. | Closed 2026-12-09: migration 004 adds `no_internal_links_found`, and the crawler logs it |
| KI-18 | 2026-12-09 | (B2) `SEO_NOINDEX_HOMEPAGE` reads only the `robots` and `googlebot` meta tags. A `noindex` sent in the `X-Robots-Tag` HTTP header is not seen, because headers are not stored. | Open, not fixed |
| KI-19 | 2026-12-09 | (B2) `SEO_NO_ROBOTS` and `SEO_NO_SITEMAP` fire only on HTTP 404 or 410. A site that answers 200 with an HTML error page for these files counts as having them (no false finding, but a missed one). Any other status or a failed request is "not measured". An HTTP 204 (no content) for a sitemap is neither a sitemap nor proof that none exists, so it is "not measured"; 200 and 206 count as present. If robots.txt names a sitemap that B2 does not check (another domain such as a CDN, a refused redirect, or over the limit of 3 sitemap files in all, the default `/sitemap.xml` included), `SEO_NO_SITEMAP` is "not measured" unless some sitemap was found. | Accepted, not fixed |
| KI-20 | 2026-12-09 | (B2) A page the crawler could not measure (a JavaScript shell) gets no "missing" finding (title, meta description, H1, alt text, schema, Open Graph, canonical, thin content, duplicate titles), because a script may add them. A site that depends on JavaScript for these gets few SEO findings, and only `SEO_NOINDEX_HOMEPAGE` can still fire on its homepage. A homepage `<h1>` with no readable text (empty, SVG-only, a logo without alt) is not "No H1" and not "several H1": it is "not measured", since Section 11 has no code for it. | Accepted, by design |
| KI-21 | 2026-12-09 | (B2) Word counts split on spaces, so `SEO_THIN_CONTENT` is skipped for pages in Chinese, Japanese, Korean or Thai (`lang` zh, ja, ko, th). A page in one of those languages with no `lang` attribute could still be wrongly reported as thin. | Open, not fixed |
| KI-22 | 2026-12-09 | (B2) Interpretations of Section 11 where the spec is open: key pages are those whose address matches the region's `page_keywords` (link text isn't stored); alt text is judged across all pages read, and `alt=""` counts as missing (tracking pixels, `role=presentation`/`aria-hidden` and source-less images don't count); `SEO_NO_OG_TAGS` fires if `og:title` or `og:image` is missing; `SEO_NO_SCHEMA` passes if any page read has JSON-LD, microdata or RDFa; title separators are `,` (not inside a number), `\|`, `&` and a dash with spaces around it. | Resolved 2026-12-09: confirmed by Aysha as implemented |
| KI-23 | 2026-12-09 | (B2) At most one finding per code per audit: with several affected pages, `page_url` is the first (homepage first) and the evidence names the others. The crawler doesn't store robots.txt, so B2 fetches `/robots.txt` and the sitemap itself (with the crawler's politeness rules, waiting one second before the first request because the crawler's last request time is unknown). | Accepted, by design |
| KI-24 | 2026-12-09 | (B2 review) Redirect hops while fetching robots.txt or a sitemap count as extra requests, each with the 1s gap. The limit of 3 sitemap files counts addresses, not hops, so a chain of redirects makes the check slow (up to about 8s per file). It is slow, not impolite. | Accepted, not fixed |
| KI-25 | 2026-12-09 | (B2 review) Not tested: a `Sitemap:` line in robots.txt with an unusable address (the "unusable address" note), and the same sitemap declared twice (it is fetched once; only the default-address case is tested). | Open, add tests when B2 is next touched |
| KI-26 | 2026-12-09 | (B2 review) A `204` answer for robots.txt counts as "present" (any 2xx does), whereas a `204` sitemap is "not measured" (KI-19). The two files are treated differently. | Accepted, not fixed |
| KI-27 | 2026-12-09 | (B2 review) The list of `{name}` values per code in the header comment of `finding_texts.yaml` is not guarded by a test. The real list is `FINDING_TEXT_FIELDS` in `config.py`, which is guarded (tests compare it with what the checks pass and with the shipped texts); the comment can drift from it. | Open, not fixed |
| KI-28 | 2026-12-09 | (B2 review) robots.txt rules aimed at our own agent token (a `User-agent:` group naming this app, with its own `Disallow` or `Crawl-delay`) are not tested; only the `*` group and another robot's group are. | Open, add a test when B2 is next touched |
| KI-29 | 2026-12-09 | (B3) `PageFetcher` gained a `head()` method (B1's fetcher touched; no schema or API change). Link, image and favicon checks use HEAD only; the default raises `unsupported`, `HttpxFetcher` implements it with the same private-address and size rules. | Accepted |
| KI-30 | 2026-12-09 | (B3) The PageSpeed key is sent in the `X-Goog-Api-Key` header, not in the URL (verified live on 2026-12-09). That alone did not keep it out of logs: Google can quote the key back in an error message. Since 2026-12-10 the key, as written and URL-encoded, is replaced with `[redacted]` in every string of an answer before it is read, errors from the HTTP library are reported by type only, and unexpected errors are logged without their message. A value shorter than 8 characters, or with spaces or non-ASCII characters, is never sent. **Tested** with a dummy key in faked answers and errors (logs, reasons, exceptions, database and files). **Not covered:** a key written another way (shortened, base64), and what the HTTP library logs on a real connection beyond the one live run of 2026-12-10, whose debug log and saved files did not contain the key. | Closed, with the stated limits |
| KI-31 | 2026-12-09 | (B3) Lighthouse may no longer report a `tap-targets` audit. When a PageSpeed answer has none, `DESIGN_SMALL_TAP_TARGETS` is "not measured" (never invented), so it may never fire in practice. | Closed: `DESIGN_SMALL_TAP_TARGETS` removed in v1 (decision 2026-12-09); the live run confirmed PageSpeed returns no tap-targets result. |
| KI-32 | 2026-12-09 | (B3) Thresholds, all in `config.py`: slow below 50, LCP over 4s (mobile only), layout shift over 0.25 (worse of mobile and desktop), heavy image over 500 KiB (one finding, images from both runs merged), copyright 2 or more years old, jQuery below 3, 2 or more layout tables, links and images capped at 15 each. | Confirmed by Aysha (2026-12-10) |
| KI-33 | 2026-12-09 | (B3) A link or image counts as broken only on HTTP 404 or 410 (`DESIGN_BROKEN_STATUSES`). Every other answer (400, 401, 403, 405, 408, 418, 429, 5xx, 520...), a timeout or a refused request proves nothing and gives no finding. Pages the crawler already fetched are judged the same way and are not asked again. | Decided 2026-12-09 (reviewer) |
| KI-34 | 2026-12-09 | (B3) Heuristics: Flash means an `object`/`embed` pointing at `.swf`; a layout table has no heading cells and either nests or carries presentation attributes; a copyright year must sit next to a (c) sign, so a year elsewhere in the footer (phone number, founding year) is ignored. | Accepted |
| KI-35 | 2026-12-09 | (B3) Screenshots needed the Playwright package and a Chromium download. **No longer true:** the renderer, its dependency, its install step and its opt-in browser tests were removed on 2026-12-10 (why: KI-37). | Closed: renderer removed |
| KI-36 | 2026-12-09 | (B3) For B6: `run_design_audit` raises `ValueError` (unknown audit or an audit id that is not safe in a file path), `ConfigError` and `sqlite3.Error`; B6 must catch them. B6 passes the crawler's fetcher and a `PageSpeedClient` (or an already measured report as `psi=`, to start PageSpeed early). There is no renderer to build any more. The screenshot paths are written by a second short transaction, after the files are in place; if only that one fails, the findings stay and the audit has no screenshot. | Open, for B6 |
| KI-37 | 2026-12-10 | (B3) **The local Playwright renderer is gone.** Four review rounds each found a new way for it to be wrong: redirects it did not check (the last through path normalisation) and "no contact button" findings that were false. Decision: remove it rather than patch it again; screenshots come from PageSpeed (KI-41) and `DESIGN_NO_CTA_ABOVE_FOLD` is dropped. **Lessons for a possible v2:** (1) Chromium follows every redirect hop after the first without asking Playwright's route handler, so a route handler alone cannot enforce the fetch rules; sockets, SharedWorkers and popups slip past it too. Block the network below the browser, not inside it. (2) The address that was checked must be byte for byte the one requested. (3) "The page has no button" cannot be proved from one render: error and bot-check pages, lost files, frames, shadow roots and late scripts all look like absence. Claim absence only with a second, independent source, or not at all. (4) A fake browser proves nothing about the real one. | Closed: renderer removed |
| KI-38 | 2026-12-09 | (B3) `finding_texts.yaml` accepts optional `email_label_one` and `email_detail_one`, used when a finding's `count` is exactly 1 ("1 link leads to a missing page"). Same length and placeholder rules. Used by the broken-link, broken-image, mixed-content and heavy-image texts. | Accepted |
| KI-39 | 2026-12-10 | (B3) Images on other domains (CDNs, Google-hosted files) are not checked for broken links: `DESIGN_BROKEN_IMAGES` only asks the site's own addresses, and the skipped count is reported as a partial note. On the clinic test site 55 images are off-domain (29 of them on the homepage), so a broken one there is missed. (Not part of the removed renderer: this still applies.) | Accepted for v1 |
| KI-40 | 2026-12-10 | (B3) When a render could be trusted enough to say a contact button was missing. **No longer applies:** there is no render and no such finding (KI-37, lesson 3). | Closed: renderer removed |
| KI-41 | 2026-12-10 | (B3) Screenshots come from PageSpeed. **The live PageSpeed response format is unverified:** no test reads a real answer (the fixtures are hand-made), and Google can change the format without notice; a missing or changed field means no screenshot or "not measured". **Observed by hand** on 2026-12-10, one measurement of vitalixpolyclinic.com (Lighthouse 13.7.0): both mobile and desktop had `lighthouseResult.audits["final-screenshot"].details.data` (JPEG, 250×498 mobile, 500×348 desktop, 8–9 KB) and `lighthouseResult.fullPageScreenshot.screenshot.data` (WebP, 412×16383 mobile, 1350×9823 desktop; **not** an audit); `finalDisplayedUrl`, `finalUrl` and `mainDocumentUrl` were all the site's homepage; scores 80 mobile, 97 desktop; all four pictures were saved and passed the whole-image check. The full-page image can be distorted: on this site its full-screen header was stretched to thousands of blank pixels (seen in an earlier run), so the audit row names the first screen. The full-page file has no column or API route. The pictures show what Google's servers were sent, which may be a consent wall or bot check that a visitor would not see (the same is true of the scores). "The same site" means the audit's domain or a subdomain of it, as for the crawler: another registrable domain is always rejected, and so is a parent or sibling of an audited subdomain (there is no public-suffix list). | Accepted for v1 |
| KI-42 | 2026-12-10 | (B3) Deciding whether a free address is the business's contact is a heuristic over markup and a few labels (English, and some German, French, Italian and Spanish contact-page names). It leans to silence: an address shown only in a sentence on an ordinary page is not reported. It can still be wrong where a theme's markup misleads, for example a third party's address in a footer or on a contact page. | Accepted for v1 |
