"""Ticket B3: the design audit. Saved HTML, saved or hand-made PageSpeed answers and a fake
site; nothing here opens a connection."""

import json
import re
import sqlite3
import uuid
from contextlib import closing
from dataclasses import replace
from datetime import date
from pathlib import Path

import httpx
import pytest

from app import config
from app.config import (
    DESIGN_SEVERITIES,
    FINDING_TEXT_FIELDS,
    ConfigError,
    Settings,
    load_finding_texts,
    load_regions,
)
from app.db import connect, run_migrations, utc_now
from app.services import design_audit, screenshot, seo_audit
from app.services.fetcher import FetchError
from app.services.page_parser import parse_page
from app.services.pagespeed import (
    PageSpeedClient,
    PsiReport,
    PsiStrategyResult,
    Screenshot,
    parse_report,
)
from app.services.seo_audit import run_seo_audit
from crawl_support import Clock, FakeSite, no_network, page, redirect  # noqa: F401

pytestmark = pytest.mark.usefixtures("no_network")

HOME = "https://acme.ae/"
TODAY = date(2026, 12, 9)  # a fixed clock: the year is never read from the machine
REGIONS = load_regions()
SAVED = Path(__file__).parent / "fixtures" / "design"
PNG = b"\x89PNG\r\n\x1a\n"
JPG = b"\xff\xd8\xff\xe0"
WEBP = b"RIFF\x00\x00\x00\x00WEBP"
PSI_SEO = "SEO_PSI_SEO_SCORE"
DESIGN = list(DESIGN_SEVERITIES)

_numbers = iter(range(1, 10**6))


# --- builders ----------------------------------------------------------------


def html(
    *,
    viewport=True,
    icon=True,
    year=2026,
    footer=True,
    head="",
    body="",
    footer_text=None,
    words=300,
):
    """A page that has nothing to report, unless an argument says otherwise."""
    parts = ["<!doctype html>", '<html lang="en">', "<head>", '<meta charset="utf-8">',
             f"<title>A good page title number {next(_numbers)}</title>"]
    if viewport:
        parts.append('<meta name="viewport" content="width=device-width, initial-scale=1">')
    if icon:
        parts.append('<link rel="icon" href="/favicon.png">')
    parts += [head, "</head>", "<body>", "<h1>Welcome</h1>", body]
    parts.append("<p>" + " ".join(f"word{i}" for i in range(words)) + "</p>")
    if footer:
        parts.append(f"<footer>{footer_text or f'&copy; {year} Acme Dental Clinic'}</footer>")
    parts += ["</body>", "</html>"]
    return "\n".join(parts)


def picture(label, extension="jpg"):
    return Screenshot(extension, {"jpg": JPG, "png": PNG, "webp": WEBP}[extension] + label.encode())


def result(**changes):
    base = PsiStrategyResult(
        performance=88, seo=96, lcp_seconds=1.9, cls=0.03,
        images=((HOME + "logo.png", 20_000),), final_urls=(HOME,), screenshot=picture("first screen"),
    )
    return replace(base, **changes)


def psi(mobile=None, desktop=None, errors=None):
    """A PageSpeed report. `mobile` and `desktop` are results, or a dict of changes to the good one."""
    results = {}
    for name, value in (("mobile", mobile), ("desktop", desktop)):
        if value is None:
            value = {}
        if isinstance(value, dict):
            value = result(**{"screenshot": picture(name), **value})
        results[name] = value
    return PsiReport(HOME, results, dict(errors or {}))


def failed_psi(reason="PageSpeed did not answer in time"):
    return PsiReport(HOME, {}, {"mobile": reason, "desktop": reason})


class Audit:
    """One audit in a temporary database, with stored pages, a fake site and a fake PageSpeed report."""

    def __init__(self, tmp_path):
        self.data_dir = tmp_path / "data"
        self.db_path = self.data_dir / "app.db"
        run_migrations(self.db_path)
        self.clock = Clock()
        self.audit_id = str(uuid.uuid4())
        self.routes = {
            HOME + "robots.txt": page("User-agent: *\nAllow: /\n", 200, "text/plain"),
            "http://acme.ae/": redirect(HOME),
        }
        self.site = FakeSite(self.routes, self.clock)
        self.psi = psi()
        self.today = TODAY
        self.sql(
            "INSERT INTO audits (id, input_url, domain, final_url, region, created_at, updated_at)"
            " VALUES (?, 'acme.ae', 'acme.ae', ?, 'uae', ?, ?)",
            [self.audit_id, HOME, utc_now(), utc_now()],
        )

    def sql(self, statement, params=()):
        with closing(connect(self.db_path)) as conn:
            rows = [dict(r) for r in conn.execute(statement, list(params)).fetchall()]
            conn.commit()
            return rows

    def add(self, url, text=None, *, via="httpx", blocked=False, fetch_error=None, measured=True,
            status=200):
        """Store a page the way the crawler does: a row, and the HTML on disk."""
        page_id = str(uuid.uuid4())
        path = None
        facts = parse_page(text, url) if text is not None else None
        if text is not None:
            path = f"html/{self.audit_id}/{page_id}.html"
            (self.data_dir / path).parent.mkdir(parents=True, exist_ok=True)
            (self.data_dir / path).write_text(text, encoding="utf-8")
        shown = measured and facts is not None
        self.sql(
            "INSERT INTO pages (id, audit_id, url, http_status, title, meta_description, h1_count,"
            " word_count, fetched_via, blocked, raw_html_path, created_at, fetch_error)"
            " VALUES (?, ?, ?, ?, NULL, NULL, ?, ?, ?, ?, ?, ?, ?)",
            [page_id, self.audit_id, url, status, facts.h1_count if shown else None,
             facts.word_count if shown else None, via, int(blocked), path, utc_now(), fetch_error],
        )

    def home(self, text=None, **kwargs):
        """Store the homepage, replacing any earlier one."""
        self.sql("DELETE FROM pages WHERE url = ?", [HOME])
        return self.add(HOME, html() if text is None else text, **kwargs)

    def run(self, **overrides):
        settings = overrides.pop("settings", {})
        settings.setdefault("app_name", "TestApp")
        arguments = dict(
            http=self.site, psi=self.psi, today=lambda: self.today,
            db_path=self.db_path, data_dir=self.data_dir, clock=self.clock, sleep=self.clock.sleep,
        )
        arguments.update(overrides)
        return design_audit.run_design_audit(
            self.audit_id, REGIONS["uae"], Settings(_env_file=None, **settings), **arguments
        )

    def stored(self):
        return self.sql("SELECT * FROM findings WHERE audit_id = ? ORDER BY code", [self.audit_id])

    def row(self):
        return self.sql("SELECT * FROM audits WHERE id = ?", [self.audit_id])[0]


@pytest.fixture
def audit(tmp_path):
    return Audit(tmp_path)


def codes(outcome):
    return [f.code for f in outcome.findings]


def only(outcome, code):
    [found] = [f for f in outcome.findings if f.code == code]
    return found


def head_requests(audit):
    return [u for u, m in zip(audit.site.urls, audit.site.methods) if m == "HEAD"]


# --- the baseline ------------------------------------------------------------


def test_the_baseline_has_nothing_to_report_and_nothing_unmeasured(audit):
    audit.home()
    outcome = audit.run()
    assert outcome.findings == []
    assert outcome.failed_checks == []
    assert outcome.not_measured == {}
    assert outcome.partial == {}
    assert outcome.pages_checked == [HOME]
    assert audit.stored() == []
    assert outcome.pagespeed == {"mobile": 88, "desktop": 88}
    assert audit.row()["pagespeed_mobile"] == 88
    # robots.txt (https), robots.txt (http origin), then the http:// homepage: nothing else
    assert audit.site.urls == [HOME + "robots.txt", "http://acme.ae/robots.txt", "http://acme.ae/"]


# --- every check fires alone, with evidence and texts -------------------------


def _bad_psi(**mobile):
    return lambda a: setattr(a, "psi", psi(mobile=mobile))


def _gone(path, status=404):
    def setup(a):
        a.routes[HOME + path] = page("", status)
    return setup


FIRES = {
    "DESIGN_SLOW_MOBILE": (
        _bad_psi(performance=49), "mobile performance score for https://acme.ae/: 49/100"
    ),
    "DESIGN_SLOW_DESKTOP": (
        lambda a: setattr(a, "psi", psi(desktop={"performance": 40})),
        "desktop performance score for https://acme.ae/: 40/100",
    ),
    "DESIGN_POOR_LCP": (_bad_psi(lcp_seconds=5.23), "Largest Contentful Paint on mobile for https://acme.ae/: 5.2s"),
    "DESIGN_LAYOUT_SHIFT": (_bad_psi(cls=0.4), "Cumulative Layout Shift on mobile for https://acme.ae/: 0.40"),
    "DESIGN_NO_VIEWPORT": (lambda a: a.home(html(viewport=False)), 'No <meta name="viewport">'),
    "DESIGN_NO_HTTPS": (
        lambda a: a.routes.update({"http://acme.ae/": page("<html></html>")}),
        "http://acme.ae/ answers HTTP 200 over http, with no redirect to https",
    ),
    "DESIGN_MIXED_CONTENT": (
        lambda a: (a.routes.update({"http://acme.ae/photo.jpg": page("", 200, "image/jpeg")}),
                   a.home(html(body='<img src="http://acme.ae/photo.jpg">'))),
        "loads 1 file(s) over http: http://acme.ae/photo.jpg",
    ),
    "DESIGN_OLD_COPYRIGHT": (
        lambda a: a.home(html(year=2019)), 'Footer of https://acme.ae/ says "© 2019 Acme Dental Clinic"'
    ),
    "DESIGN_BROKEN_LINKS": (
        lambda a: (_gone("gone")(a), a.home(html(body='<a href="/gone">Old</a>'))),
        "1 broken internal link(s): https://acme.ae/gone (HTTP 404, on https://acme.ae/)",
    ),
    "DESIGN_BROKEN_IMAGES": (
        lambda a: (_gone("missing.jpg")(a), a.home(html(body='<img src="/missing.jpg" alt="x">'))),
        "1 broken image(s): https://acme.ae/missing.jpg (HTTP 404, on https://acme.ae/)",
    ),
    "DESIGN_HEAVY_IMAGES": (
        lambda a: setattr(a, "psi", psi(mobile={"images": ((HOME + "hero.jpg", 600 * 1024),)})),
        "1 image(s) over 500 KB on https://acme.ae/: https://acme.ae/hero.jpg (600 KB)",
    ),
    "DESIGN_OUTDATED_TECH": (
        lambda a: a.home(html(head='<script src="/js/jquery-1.12.4.min.js"></script>')),
        "Outdated technology: jQuery 1.12.4 (https://acme.ae/js/jquery-1.12.4.min.js) on https://acme.ae/",
    ),
    "DESIGN_NO_FAVICON": (
        lambda a: (_gone("favicon.ico")(a), a.home(html(icon=False))),
        'No <link rel="icon"> on https://acme.ae/, and https://acme.ae/favicon.ico returned HTTP 404',
    ),
    "DESIGN_FREE_EMAIL_ON_SITE": (
        lambda a: a.home(html(body='<a href="mailto:acme.dental@gmail.com">Email us</a>')),
        "acme.dental@gmail.com is given as a contact address on https://acme.ae/",
    ),
}


def test_every_check_of_section_10_has_a_test_here():
    assert sorted(FIRES) == sorted(DESIGN)
    assert sorted(design_audit.CHECKS) == sorted(DESIGN)
    assert len(DESIGN) == 14


@pytest.mark.parametrize("code", DESIGN)
def test_each_check_fires_alone_with_evidence_and_texts(audit, code):
    setup, expected_evidence = FIRES[code]
    audit.home()  # a setup may store its own homepage instead
    setup(audit)
    outcome = audit.run()

    assert codes(outcome) == [code]  # and none of the other 15 checks, or the PSI SEO one
    found = outcome.findings[0]
    assert expected_evidence in found.evidence
    assert found.page_url in found.evidence  # Section 3: the page, and what was measured
    assert found.severity == DESIGN_SEVERITIES[code]
    assert 2 <= len(found.email_label.split()) <= 6 and ":" not in found.email_label
    assert 1 <= len(found.email_detail.split()) <= 15
    assert found.email_detail.endswith(".")
    assert "{" not in found.email_label + found.email_detail
    [row] = audit.stored()
    assert (row["category"], row["code"], row["severity"], row["page_url"]) == (
        "design", code, found.severity, found.page_url
    )
    assert (row["evidence"], row["email_label"], row["email_detail"]) == (
        found.evidence, found.email_label, found.email_detail
    )


def test_the_texts_use_the_real_values(audit):
    audit.home()
    audit.psi = psi(mobile={"performance": 34, "lcp_seconds": 5.2, "cls": 0.31})
    outcome = audit.run()
    assert only(outcome, "DESIGN_SLOW_MOBILE").email_detail == (
        "Scores 34/100 on mobile; a faster page keeps visitors."
    )
    assert only(outcome, "DESIGN_SLOW_MOBILE").email_label == "Slow on mobile"
    assert only(outcome, "DESIGN_POOR_LCP").email_detail == (
        "Main content takes 5.2s to appear on mobile; aim for under 2.5s."
    )
    assert only(outcome, "DESIGN_LAYOUT_SHIFT").email_detail == (
        "Layout shift is 0.31 on mobile; a stable page feels more trustworthy."
    )


def test_the_placeholders_the_texts_may_use_are_exactly_what_the_design_checks_fill_in(
    audit, monkeypatch
):
    passed = {}
    real = design_audit._make

    def spy(texts, code, page_url, evidence, **values):
        passed[code] = tuple(values)
        return real(texts, code, page_url, evidence, **values)

    monkeypatch.setattr(design_audit, "_make", spy)
    for code, (setup, _) in FIRES.items():
        audit.sql("DELETE FROM pages")
        audit.routes.update({"http://acme.ae/": redirect(HOME)})
        audit.routes.pop(HOME + "favicon.ico", None)
        audit.psi = psi()
        audit.home()
        setup(audit)
        assert code in codes(audit.run()), code
    assert sorted(passed) == sorted(DESIGN)
    for code, names in passed.items():
        assert sorted(names) == sorted(FINDING_TEXT_FIELDS.get(code, ())), code


@pytest.mark.parametrize(
    "code, detail",
    [("DESIGN_POOR_LCP", "Takes {minutes} to load."), ("DESIGN_NO_HTTPS", "Has {count} pages."),
     ("DESIGN_HEAVY_IMAGES", "{count} images over {kb} KB."),
     ("DESIGN_SLOW_MOBILE", "Scores {seconds}s.")],
)
def test_design_texts_get_the_same_placeholder_validation_as_seo_texts(tmp_path, code, detail):
    path = tmp_path / "finding_texts.yaml"
    path.write_text(
        f"findings:\n  {code}:\n    email_label: 'Two words'\n    email_detail: '{detail}'\n",
        encoding="utf-8",
    )
    with pytest.raises(ConfigError, match=f"{code} email_detail uses"):
        load_finding_texts(path)


def test_severities_come_from_config_and_match_the_spec():
    assert DESIGN_SEVERITIES == {
        "DESIGN_SLOW_MOBILE": "high", "DESIGN_SLOW_DESKTOP": "medium", "DESIGN_POOR_LCP": "high",
        "DESIGN_LAYOUT_SHIFT": "medium", "DESIGN_NO_VIEWPORT": "high", "DESIGN_NO_HTTPS": "high",
        "DESIGN_MIXED_CONTENT": "medium", "DESIGN_OLD_COPYRIGHT": "low",
        "DESIGN_BROKEN_LINKS": "medium", "DESIGN_BROKEN_IMAGES": "medium",
        "DESIGN_HEAVY_IMAGES": "medium", "DESIGN_OUTDATED_TECH": "low", "DESIGN_NO_FAVICON": "low",
        "DESIGN_FREE_EMAIL_ON_SITE": "medium",
    }


# --- PageSpeed checks, at their boundaries -----------------------------------


@pytest.mark.parametrize("score, fires", [(0, True), (49, True), (50, False), (51, False), (100, False)])
@pytest.mark.parametrize("strategy, code", [("mobile", "DESIGN_SLOW_MOBILE"),
                                            ("desktop", "DESIGN_SLOW_DESKTOP")])
def test_slow_scores_below_fifty(audit, strategy, code, score, fires):
    audit.home()
    audit.psi = psi(**{strategy: {"performance": score}})
    assert (code in codes(audit.run())) is fires


@pytest.mark.parametrize("lcp, fires", [(0.5, False), (4.0, False), (4.01, True), (9, True)])
def test_poor_lcp_is_over_four_seconds_on_mobile(audit, lcp, fires):
    audit.home()
    audit.psi = psi(mobile={"lcp_seconds": lcp})
    assert ("DESIGN_POOR_LCP" in codes(audit.run())) is fires


def test_a_slow_desktop_lcp_is_not_a_finding(audit):
    audit.home()
    audit.psi = psi(desktop={"lcp_seconds": 9})
    assert audit.run().findings == []


@pytest.mark.parametrize("cls, fires", [(0, False), (0.25, False), (0.26, True), (1.2, True)])
def test_layout_shift_is_over_a_quarter(audit, cls, fires):
    audit.home()
    audit.psi = psi(mobile={"cls": cls})
    assert ("DESIGN_LAYOUT_SHIFT" in codes(audit.run())) is fires


def test_layout_shift_looks_at_both_runs_and_names_the_worse_one(audit):
    audit.home()
    audit.psi = psi(mobile={"cls": 0.1}, desktop={"cls": 0.6})
    found = only(audit.run(), "DESIGN_LAYOUT_SHIFT")
    assert "on desktop" in found.evidence and "0.60" in found.evidence
    assert found.email_detail == "Layout shift is 0.60 on desktop; a stable page feels more trustworthy."


@pytest.mark.parametrize(
    "size, fires", [(512_000, False), (512_000 + 1 - 1024 + 1024 - 1, False), (512 * 1000, False),
                    (500 * 1024, False), (500 * 1024 + 1, True)],
)
def test_a_heavy_image_is_over_500_kb(audit, size, fires):
    audit.home()
    audit.psi = psi(mobile={"images": ((HOME + "a.jpg", size),)})
    assert ("DESIGN_HEAVY_IMAGES" in codes(audit.run())) is fires


def test_heavy_images_are_counted_once_across_both_runs_and_the_biggest_size_wins(audit):
    audit.home()
    audit.psi = psi(
        mobile={"images": ((HOME + "a.jpg", 600 * 1024), (HOME + "b.jpg", 900 * 1024),
                           (HOME + "c.jpg", 10))},
        desktop={"images": ((HOME + "a.jpg", 700 * 1024), (HOME + "d.jpg", 800 * 1024),
                            (HOME + "e.jpg", 520 * 1024), (HOME + "f.jpg", 530 * 1024))},
    )
    found = only(audit.run(), "DESIGN_HEAVY_IMAGES")
    assert found.evidence.startswith("5 image(s) over 500 KB on https://acme.ae/: ")
    assert "b.jpg (900 KB), https://acme.ae/d.jpg (800 KB), https://acme.ae/a.jpg (700 KB) and 2 more" in found.evidence
    assert found.email_detail == "5 images exceed 500 KB; compressing them speeds up loading."


PSI_CODES = ["DESIGN_SLOW_MOBILE", "DESIGN_SLOW_DESKTOP", "DESIGN_POOR_LCP", "DESIGN_LAYOUT_SHIFT",
             "DESIGN_HEAVY_IMAGES", PSI_SEO]


def test_without_pagespeed_every_psi_finding_is_not_measured_and_nothing_is_invented(audit):
    audit.home()
    outcome = audit.run(psi=None, pagespeed=None)
    assert outcome.findings == []
    assert sorted(outcome.not_measured) == sorted(PSI_CODES)
    assert set(outcome.not_measured.values()) == {"PageSpeed was not run"}
    assert outcome.pagespeed == {"mobile": None, "desktop": None}
    row = audit.row()
    assert (row["pagespeed_mobile"], row["pagespeed_desktop"]) == (None, None)


@pytest.mark.parametrize(
    "reason", ["PageSpeed did not answer in time (ReadTimeout)", "PageSpeed returned HTTP 500",
               "PAGESPEED_API_KEY is not set"],
)
def test_a_failed_pagespeed_run_makes_its_findings_not_measured(audit, reason):
    audit.home()
    outcome = audit.run(psi=failed_psi(reason))
    assert outcome.findings == []
    assert sorted(outcome.not_measured) == sorted(PSI_CODES)
    assert set(outcome.not_measured.values()) == {reason}
    assert audit.stored() == []
    assert outcome.pagespeed == {"mobile": None, "desktop": None}


def test_one_failed_strategy_only_loses_its_own_findings(audit):
    audit.home()
    report = psi(desktop={"performance": 20}, errors={"mobile": "PageSpeed returned HTTP 500"})
    del report.results["mobile"]
    outcome = audit.run(psi=report)
    assert codes(outcome) == ["DESIGN_SLOW_DESKTOP", PSI_SEO] or codes(outcome) == ["DESIGN_SLOW_DESKTOP"]
    assert "DESIGN_SLOW_MOBILE" in outcome.not_measured
    assert "DESIGN_POOR_LCP" in outcome.not_measured
    assert "DESIGN_SLOW_DESKTOP" not in outcome.not_measured
    assert outcome.pagespeed == {"mobile": None, "desktop": 20}
    row = audit.row()
    assert (row["pagespeed_mobile"], row["pagespeed_desktop"]) == (None, 20)


def test_pagespeed_is_measured_by_the_client_and_the_scores_are_stored(audit):
    def google(request):
        name = {"mobile": "psi_mobile_bad.json", "desktop": "psi_desktop_good.json"}[
            request.url.params["strategy"]]
        return httpx.Response(200, json=json.loads((SAVED / name).read_text(encoding="utf-8")))

    client = PageSpeedClient("test-key", transport=httpx.MockTransport(google))
    audit.home()
    outcome = audit.run(psi=None, pagespeed=client)
    assert outcome.pagespeed == {"mobile": 34, "desktop": 95}
    row = audit.row()
    assert (row["pagespeed_mobile"], row["pagespeed_desktop"]) == (34, 95)
    assert codes(outcome) == [
        "DESIGN_SLOW_MOBILE", "DESIGN_POOR_LCP", "DESIGN_LAYOUT_SHIFT", "DESIGN_HEAVY_IMAGES",
        PSI_SEO,
    ]
    assert only(outcome, "DESIGN_HEAVY_IMAGES").evidence.startswith("2 image(s) over 500 KB")


def test_a_client_that_fails_leaves_the_audit_complete(audit):
    audit.home()
    client = PageSpeedClient(
        "test-key", transport=httpx.MockTransport(lambda r: httpx.Response(503, text="down"))
    )
    outcome = audit.run(psi=None, pagespeed=client)
    assert outcome.findings == [] and outcome.failed_checks == []
    assert "returned HTTP 503" in outcome.not_measured["DESIGN_SLOW_MOBILE"]
    assert outcome.pagespeed == {"mobile": None, "desktop": None}


def test_a_client_with_no_key_makes_no_request_and_measures_nothing(audit):
    sent = []
    client = PageSpeedClient("", transport=httpx.MockTransport(lambda r: sent.append(r)))
    audit.home()
    outcome = audit.run(psi=None, pagespeed=client)
    assert sent == []
    assert outcome.not_measured["DESIGN_SLOW_MOBILE"] == "PAGESPEED_API_KEY is not set"


def test_build_pagespeed_reads_the_key_from_settings():
    client = design_audit.build_pagespeed(Settings(_env_file=None, pagespeed_api_key="abc-test-key"))
    assert client._unusable is None
    assert design_audit.build_pagespeed(Settings(_env_file=None))._unusable == "PAGESPEED_API_KEY is not set"


# --- the PageSpeed SEO score, through B2's hook -------------------------------


@pytest.mark.parametrize("score, fires", [(0, True), (79, True), (80, False), (100, False)])
def test_the_psi_seo_score_below_80_becomes_a_finding(audit, score, fires):
    audit.home()
    audit.psi = psi(mobile={"seo": score})
    outcome = audit.run()
    assert (PSI_SEO in codes(outcome)) is fires
    if fires:
        found = only(outcome, PSI_SEO)
        assert found.evidence == f"PageSpeed Insights SEO score for {HOME}: {score}/100 (mobile)"
        assert found.severity == "medium" and found.page_url == HOME
        [row] = audit.stored()
        assert (row["category"], row["code"]) == ("seo", PSI_SEO)  # an SEO finding, stored here
    else:
        assert audit.stored() == []


def test_the_psi_seo_score_falls_back_to_desktop_and_says_so(audit):
    audit.home()
    report = psi(desktop={"seo": 60})
    del report.results["mobile"]
    report.errors["mobile"] = "PageSpeed returned HTTP 500"
    found = only(audit.run(psi=report), PSI_SEO)
    assert found.evidence.endswith("60/100 (desktop)")


def test_a_psi_report_without_an_seo_score_is_not_measured(audit):
    audit.home()
    audit.psi = psi(mobile={"seo": None}, desktop={"seo": None})
    outcome = audit.run()
    assert PSI_SEO not in codes(outcome)
    assert outcome.not_measured[PSI_SEO] == "PageSpeed gave no SEO score"


def test_a_crash_in_the_seo_score_step_is_isolated(audit, monkeypatch):
    audit.home()
    audit.psi = psi(mobile={"performance": 10, "seo": 10})

    def boom(*args):
        raise RuntimeError("boom")

    monkeypatch.setattr(design_audit, "psi_seo_finding", boom)
    outcome = audit.run()
    assert outcome.failed_checks == [PSI_SEO]
    assert codes(outcome) == ["DESIGN_SLOW_MOBILE"]


def test_the_psi_seo_finding_survives_a_b2_rerun_and_b2_findings_survive_b3(audit):
    audit.home(html().replace("<title>", "<title></title><title>", 1))  # an SEO problem too
    audit.psi = psi(mobile={"seo": 50, "performance": 30})
    audit.run()
    settings = Settings(_env_file=None, app_name="TestApp")
    kwargs = dict(http=audit.site, db_path=audit.db_path, data_dir=audit.data_dir,
                  clock=audit.clock, sleep=audit.clock.sleep)
    run_seo_audit(audit.audit_id, REGIONS["uae"], settings, **kwargs)
    run_seo_audit(audit.audit_id, REGIONS["uae"], settings, **kwargs)
    codes_now = {r["code"] for r in audit.stored()}
    assert {"DESIGN_SLOW_MOBILE", PSI_SEO} <= codes_now  # B3's, untouched by B2
    seo_before = {r["code"] for r in audit.stored() if r["category"] == "seo"}
    audit.run()  # B3 again
    assert {r["code"] for r in audit.stored() if r["category"] == "seo"} == seo_before
    assert len([r for r in audit.stored() if r["code"] == PSI_SEO]) == 1


# --- viewport, favicon: "missing" needs a page read in full --------------------


@pytest.mark.parametrize(
    "head, fires",
    [("", True), ('<meta name="viewport" content="width=device-width">', False),
     ('<META NAME="Viewport" CONTENT="width=1024">', False)],
)
def test_viewport(audit, head, fires):
    audit.home(html(viewport=False, head=head))
    outcome = audit.run()
    assert ("DESIGN_NO_VIEWPORT" in codes(outcome)) is fires


SHELL = '<html><head><title>x</title><script src="/app.js"></script></head><body><div id="root"></div></body></html>'


@pytest.mark.parametrize("kwargs", [{"via": "tinyfish"}, {"measured": False}])
def test_a_javascript_homepage_gets_no_missing_findings(audit, kwargs):
    audit.home(SHELL, **kwargs)
    outcome = audit.run()
    assert outcome.findings == []
    assert "needs JavaScript" in outcome.not_measured["DESIGN_NO_VIEWPORT"]
    assert "needs JavaScript" in outcome.not_measured["DESIGN_NO_FAVICON"]
    assert audit.site.urls.count(HOME + "favicon.ico") == 0  # not even asked


def test_a_javascript_page_still_proves_what_is_there(audit):
    shell = SHELL.replace("</head>", '<script src="/jquery-1.8.3.min.js"></script></head>').replace(
        "<div", '<footer><a href="mailto:me@yahoo.com">x</a></footer><img src="http://acme.ae/x.png"><div')
    audit.home(shell, via="tinyfish")
    outcome = audit.run()
    assert {"DESIGN_OUTDATED_TECH", "DESIGN_FREE_EMAIL_ON_SITE", "DESIGN_MIXED_CONTENT"} <= set(codes(outcome))
    assert "DESIGN_NO_VIEWPORT" not in codes(outcome)


def test_no_stored_page_means_the_page_checks_are_not_measured(audit):
    outcome = audit.run()
    for code in ("DESIGN_NO_VIEWPORT", "DESIGN_MIXED_CONTENT", "DESIGN_OLD_COPYRIGHT",
                 "DESIGN_BROKEN_LINKS", "DESIGN_BROKEN_IMAGES", "DESIGN_OUTDATED_TECH",
                 "DESIGN_NO_FAVICON", "DESIGN_FREE_EMAIL_ON_SITE"):
        assert code in outcome.not_measured, code
    assert outcome.findings == []


def test_blocked_failed_and_duplicate_pages_are_ignored(audit):
    audit.home()
    bad = html(viewport=False, icon=False, year=2001,
               head='<script src="/jquery-1.4.js"></script>', body='<img src="http://x.test/a.png">')
    audit.add(HOME + "blocked", bad, blocked=True)
    audit.add(HOME + "failed", bad, fetch_error="http_status: HTTP 500")
    audit.add(HOME + "twin", None, fetch_error="duplicate_content: same HTML as " + HOME)
    outcome = audit.run()
    assert outcome.findings == []
    assert outcome.pages_checked == [HOME]


def test_a_page_whose_file_is_gone_is_left_out(audit):
    audit.home()
    audit.add(HOME + "lost", html(viewport=False))
    (audit.data_dir / audit.sql("SELECT raw_html_path p FROM pages WHERE url LIKE '%lost'")[0]["p"]).unlink()
    assert audit.run().pages_checked == [HOME]


def test_the_homepage_is_the_audits_final_url_not_the_first_row(audit):
    audit.add(HOME + "about", html(viewport=False))
    audit.home()
    outcome = audit.run()
    assert outcome.pages_checked[0] == HOME
    assert "DESIGN_NO_VIEWPORT" not in codes(outcome)  # only the homepage is judged


def test_an_unknown_audit_is_refused(audit):
    audit.audit_id = "nope"
    with pytest.raises(ValueError, match="No audit with id"):
        audit.run()


# --- https -------------------------------------------------------------------


def test_a_site_whose_final_address_is_http_has_no_https_and_asks_nothing_more(audit):
    audit.sql("UPDATE audits SET final_url = 'http://acme.ae/'")
    audit.add("http://acme.ae/", html().replace("viewport", "viewport"))
    outcome = audit.run()
    found = only(outcome, "DESIGN_NO_HTTPS")
    assert found.evidence == "The site's final address is http://acme.ae/, not https"
    assert found.page_url == "http://acme.ae/"
    assert audit.site.urls == []  # no request for what is already known


def test_the_http_version_is_tested_itself_and_a_redirect_to_https_is_fine(audit):
    audit.home()
    outcome = audit.run()
    assert "DESIGN_NO_HTTPS" not in codes(outcome)
    assert "http://acme.ae/" in audit.site.urls
    assert HOME not in audit.site.urls  # the redirect target is not fetched again


def test_a_redirect_chain_through_http_that_ends_on_https_is_fine(audit):
    audit.routes["http://acme.ae/"] = redirect("http://www.acme.ae/")
    audit.routes["http://www.acme.ae/"] = redirect("https://www.acme.ae/")
    audit.home()
    assert "DESIGN_NO_HTTPS" not in codes(audit.run())


def test_an_http_version_that_serves_the_site_without_a_redirect_is_reported(audit):
    audit.routes["http://acme.ae/"] = page("<html><body>hello</body></html>")
    audit.home()
    found = only(audit.run(), "DESIGN_NO_HTTPS")
    assert found.page_url == "http://acme.ae/"
    assert found.evidence == "http://acme.ae/ answers HTTP 200 over http, with no redirect to https"


def test_an_http_version_that_redirects_to_another_http_page_is_followed_and_judged(audit):
    audit.routes["http://acme.ae/"] = redirect("http://acme.ae/en/")
    audit.routes["http://acme.ae/en/"] = page("<html></html>")
    audit.home()
    found = only(audit.run(), "DESIGN_NO_HTTPS")
    assert found.evidence == (
        "http://acme.ae/ leads to http://acme.ae/en/, which answers HTTP 200 over http"
    )


@pytest.mark.parametrize(
    "answer, why",
    [(FetchError("connect", "refused"), "could not be fetched (connect)"),
     (FetchError("timeout"), "could not be fetched (timeout)"),
     (page("no", 403), "answered HTTP 403"),
     (page("no", 404), "answered HTTP 404"),
     (page("down", 503), "answered HTTP 503"),
     (redirect("https://evil-acme.ae/"), "another domain"),
     (redirect("https://www.facebook.com/acme"), "never fetched"),
     (redirect("http://127.0.0.1/"), "never fetched")],
)
def test_an_http_version_that_cannot_be_tested_is_not_measured_not_reported(audit, answer, why):
    audit.routes["http://acme.ae/"] = answer
    audit.home()
    outcome = audit.run()
    assert "DESIGN_NO_HTTPS" not in codes(outcome)
    assert why in outcome.not_measured["DESIGN_NO_HTTPS"]
    assert "https://evil-acme.ae/" not in audit.site.urls


def test_robots_txt_of_the_http_origin_is_obeyed(audit):
    audit.routes["http://acme.ae/robots.txt"] = page("User-agent: *\nDisallow: /\n", 200, "text/plain")
    audit.home()
    outcome = audit.run()
    assert "robots.txt does not allow" in outcome.not_measured["DESIGN_NO_HTTPS"]
    assert "http://acme.ae/" not in audit.site.urls


def test_a_site_on_another_port_is_not_tested_over_http(audit):
    audit.sql("UPDATE audits SET final_url = 'https://acme.ae:8443/'")
    audit.add("https://acme.ae:8443/", html())
    outcome = audit.run()
    assert "non-standard port" in outcome.not_measured["DESIGN_NO_HTTPS"]


def test_no_final_url_means_not_measured(audit):
    audit.sql("UPDATE audits SET final_url = NULL")
    outcome = audit.run()
    assert outcome.not_measured["DESIGN_NO_HTTPS"] == "the audit has no final URL"


def test_without_a_fetcher_the_http_version_is_not_measured(audit):
    audit.home()
    outcome = audit.run(http=None)
    assert outcome.not_measured["DESIGN_NO_HTTPS"] == "no fetcher was given"


# --- mixed content ------------------------------------------------------------


@pytest.mark.parametrize(
    "markup, fires",
    [('<img src="http://acme.ae/a.jpg">', True),
     ('<img data-src="http://acme.ae/a.jpg">', True),
     ('<img srcset="http://acme.ae/a.jpg 1x, https://acme.ae/b.jpg 2x">', True),
     ('<script src="http://cdn.example/x.js"></script>', True),
     ('<iframe src="http://maps.example/"></iframe>', True),
     ('<video poster="http://acme.ae/p.jpg"></video>', True),
     ('<link rel="stylesheet" href="http://acme.ae/s.css">', True),
     ('<object data="http://acme.ae/f.pdf"></object>', True),
     ('<a href="http://old.example/">a plain link</a>', False),
     ('<link rel="canonical" href="http://acme.ae/">', False),
     ('<img src="//acme.ae/a.jpg">', False),  # as the page itself: https
     ('<img src="https://acme.ae/a.jpg">', False),
     ('<form action="http://acme.ae/send"></form>', False),
     ("<script>var u = 'http://acme.ae/x.js';</script>", False)],
)
def test_mixed_content(audit, markup, fires):
    audit.home(html(body=markup))
    assert ("DESIGN_MIXED_CONTENT" in codes(audit.run())) is fires


def test_mixed_content_counts_every_file_and_names_the_first_page(audit):
    audit.home(html(body='<img src="http://a.test/1.jpg"><img src="http://a.test/2.jpg">'))
    audit.add(HOME + "about", html(body='<script src="http://a.test/3.js"></script>'))
    found = only(audit.run(), "DESIGN_MIXED_CONTENT")
    assert found.page_url == HOME
    assert "loads 2 file(s) over http: http://a.test/1.jpg, http://a.test/2.jpg" in found.evidence
    assert "also on 1 other page(s)" in found.evidence
    assert found.email_detail == "Secure pages load 3 files over http; browsers may flag them."


def test_an_http_page_cannot_have_mixed_content(audit):
    audit.sql("UPDATE audits SET final_url = 'http://acme.ae/'")
    audit.add("http://acme.ae/", html(body='<img src="http://acme.ae/a.jpg">'))
    outcome = audit.run()
    assert "DESIGN_MIXED_CONTENT" not in codes(outcome)
    assert outcome.not_measured["DESIGN_MIXED_CONTENT"] == "no https page was stored"


# --- copyright year, against a fixed clock ------------------------------------


@pytest.mark.parametrize(
    "footer, fires",
    [("© 2026 Acme", False), ("© 2025 Acme", False), ("© 2024 Acme", True), ("© 2019 Acme", True),
     ("&copy; 2018", True), ("Copyright 2020 Acme", True), ("Copyright © 2015-2024", True),
     ("© 2015 - 2026 Acme", False), ("(c) 2012 Acme", True), ("2017 © Acme Dental", True),
     ("©2016 Acme", True), ("© Acme Dental Clinic LLC. All rights reserved. Licensed since 1999", False),
     ("© 2099 Acme", False), ("© Acme, call +971 4 2010 123", False), ("All rights reserved", False),
     ("© 1989 Acme", False)],  # not a year anyone means
)
def test_copyright_year_is_two_or_more_years_behind(audit, footer, fires):
    audit.home(html(footer_text=footer))
    assert ("DESIGN_OLD_COPYRIGHT" in codes(audit.run())) is fires


@pytest.mark.parametrize(
    "today, year, fires",
    [(date(2026, 12, 31), 2024, True), (date(2026, 12, 31), 2025, False),
     (date(2027, 1, 1), 2025, True), (date(2027, 1, 1), 2026, False),
     (date(2030, 6, 1), 2028, True), (date(2030, 6, 1), 2029, False)],
)
def test_the_current_year_comes_from_the_clock_not_from_the_code(audit, today, year, fires):
    audit.home(html(year=year))
    audit.today = today
    outcome = audit.run()
    assert ("DESIGN_OLD_COPYRIGHT" in codes(outcome)) is fires
    if fires:
        assert f"the current year is {today.year}" in only(outcome, "DESIGN_OLD_COPYRIGHT").evidence


def test_no_year_is_hardcoded_in_the_design_audit():
    source = Path(design_audit.__file__).read_text(encoding="utf-8")
    assert not re.search(r"(?<![\d.])20[0-9]{2}(?![\d])", source)
    settings = Path(config.__file__).read_text(encoding="utf-8")
    assert "DESIGN_COPYRIGHT_MAX_AGE_YEARS = 2" in settings


def test_the_default_clock_is_todays_date():
    from datetime import UTC, datetime
    assert design_audit._today() == datetime.now(UTC).date()


def test_the_old_copyright_evidence_and_text(audit):
    audit.home(html(year=2018))
    found = only(audit.run(), "DESIGN_OLD_COPYRIGHT")
    assert found.evidence == 'Footer of https://acme.ae/ says "© 2018 Acme Dental Clinic"; the current year is 2026'
    assert found.email_detail == "Footer says 2018; a current year signals an active business."


def test_the_latest_year_in_the_footer_counts(audit):
    audit.home(html(footer_text="© 2010 Acme · site design © 2025 Studio"))
    assert "DESIGN_OLD_COPYRIGHT" not in codes(audit.run())


def test_a_year_in_the_end_of_the_page_counts_when_there_is_no_footer_element(audit):
    audit.home(html(footer=False, words=0, body="<p>Welcome</p><div>© 2014 Acme Dental</div>"))
    assert only(audit.run(), "DESIGN_OLD_COPYRIGHT").evidence.startswith('Footer of')


def test_a_year_with_no_copyright_sign_is_not_a_copyright_year(audit):
    audit.home(html(footer_text="Established in 2001. Open since 2003."))
    assert "DESIGN_OLD_COPYRIGHT" not in codes(audit.run())


def test_a_footer_the_script_fills_in_gives_nothing_to_judge(audit):
    audit.home(html(footer_text="© <span id='y'></span> Acme <script>y.innerText=new Date().getFullYear()</script>"))
    assert "DESIGN_OLD_COPYRIGHT" not in codes(audit.run())


def test_the_homepage_footer_decides_before_other_pages(audit):
    audit.home(html(year=2026))
    audit.add(HOME + "about", html(year=2012))
    assert "DESIGN_OLD_COPYRIGHT" not in codes(audit.run())


def test_another_page_is_used_when_the_homepage_shows_no_year(audit):
    audit.home(html(footer_text="All rights reserved"))
    audit.add(HOME + "about", html(year=2012))
    assert only(audit.run(), "DESIGN_OLD_COPYRIGHT").page_url == HOME + "about"


# --- broken links ------------------------------------------------------------


def links(*paths):
    return "".join(f'<a href="{p}">link {i}</a>' for i, p in enumerate(paths))


def test_only_404_and_410_links_are_broken(audit):
    audit.home(html(body=links("/a", "/b", "/c", "/ok")))
    for path, status in (("a", 404), ("b", 410), ("c", 500), ("ok", 200)):
        audit.routes[HOME + path] = page("", status)
    found = only(audit.run(), "DESIGN_BROKEN_LINKS")
    assert found.evidence.startswith("2 broken internal link(s): ")
    assert "/c" not in found.evidence
    assert head_requests(audit) == [HOME + p for p in ("a", "b", "c", "ok")]
    assert found.email_detail == "2 links lead to missing pages; fixing them helps visitors and SEO."


NOT_PROOF = [400, 401, 403, 405, 406, 408, 418, 429, 451, 500, 501, 502, 503, 504, 520, 522, 200, 204, 301]


@pytest.mark.parametrize("status", NOT_PROOF)
def test_statuses_other_than_404_and_410_never_make_a_broken_link(audit, status):
    audit.home(html(body=links("/x")))
    audit.routes[HOME + "x"] = page("", status) if status != 301 else redirect(HOME + "y")
    audit.routes[HOME + "y"] = page("", 200)
    assert "DESIGN_BROKEN_LINKS" not in codes(audit.run())


@pytest.mark.parametrize("status", [404, 410])
def test_statuses_that_do_prove_a_link_is_broken(audit, status):
    audit.home(html(body=links("/x")))
    audit.routes[HOME + "x"] = page("", status)
    assert "DESIGN_BROKEN_LINKS" in codes(audit.run())


@pytest.mark.parametrize("status", NOT_PROOF)
def test_a_status_the_crawler_saw_is_judged_the_same_way(audit, status):
    audit.home(html(body=links("/seen")))
    audit.add(HOME + "seen", None, status=status, fetch_error=f"http_status: HTTP {status}")
    assert "DESIGN_BROKEN_LINKS" not in codes(audit.run())
    assert head_requests(audit) == []


def test_a_blocked_crawler_row_is_not_judged_even_if_it_says_404(audit):
    audit.home(html(body=links("/seen")))
    audit.add(HOME + "seen", None, status=404, blocked=True, fetch_error="blocked: bot check")
    assert "DESIGN_BROKEN_LINKS" not in codes(audit.run())


@pytest.mark.parametrize(
    "count, label, detail",
    [(1, "Broken link found", "1 link leads to a missing page; fixing it helps visitors and SEO."),
     (2, "Broken links found", "2 links lead to missing pages; fixing them helps visitors and SEO.")],
)
def test_broken_links_read_correctly_in_the_singular_and_plural(audit, count, label, detail):
    names = [f"/gone{i}" for i in range(count)]
    audit.home(html(body=links(*names)))
    for n in names:
        audit.routes[HOME + n.lstrip("/")] = page("", 404)
    found = only(audit.run(), "DESIGN_BROKEN_LINKS")
    assert (found.email_label, found.email_detail) == (label, detail)


def test_no_broken_links_means_no_text_at_all(audit):
    audit.home(html(body=links("/fine")))
    audit.routes[HOME + "fine"] = page("", 200)
    assert audit.run().findings == []


@pytest.mark.parametrize(
    "count, label, detail",
    [(1, "Broken image found", "1 image fails to load; fixing it improves trust and looks."),
     (2, "Broken images found", "2 images fail to load; fixing them improves trust and looks.")],
)
def test_broken_images_read_correctly_in_the_singular_and_plural(audit, count, label, detail):
    names = [f"/gone{i}.jpg" for i in range(count)]
    audit.home(html(body="".join(f'<img src="{n}" alt="x">' for n in names)))
    for n in names:
        audit.routes[HOME + n.lstrip("/")] = page("", 404)
    found = only(audit.run(), "DESIGN_BROKEN_IMAGES")
    assert (found.email_label, found.email_detail) == (label, detail)


def test_no_broken_images_means_no_text_at_all(audit):
    audit.home(html(body='<img src="/fine.jpg" alt="x">'))
    audit.routes[HOME + "fine.jpg"] = page("", 200, "image/jpeg")
    assert audit.run().findings == []


def test_one_heavy_image_and_one_insecure_file_read_correctly_too(audit):
    audit.home(html(body='<img src="http://acme.ae/p.jpg">'))
    audit.routes["http://acme.ae/p.jpg"] = page("", 200, "image/jpeg")
    audit.psi = psi(mobile={"images": ((HOME + "hero.jpg", 600 * 1024),)})
    outcome = audit.run()
    assert only(outcome, "DESIGN_HEAVY_IMAGES").email_detail == (
        "1 image exceeds 500 KB; compressing it speeds up loading.")
    assert only(outcome, "DESIGN_MIXED_CONTENT").email_detail == (
        "Secure pages load 1 file over http; browsers may flag it.")


def test_only_head_requests_are_made_for_links_and_images(audit):
    audit.home(html(body=links("/a", "/b") + '<img src="/i.jpg">'))
    audit.run()
    pairs = list(zip(audit.site.urls, audit.site.methods))
    assert (HOME + "a", "HEAD") in pairs and (HOME + "i.jpg", "HEAD") in pairs
    assert not [u for u, m in pairs if m == "GET" and u.endswith(("/a", "/b", "/i.jpg"))]


def test_a_redirect_that_ends_on_a_missing_page_is_broken(audit):
    audit.home(html(body=links("/old")))
    audit.routes[HOME + "old"] = redirect(HOME + "new")
    found = only(audit.run(), "DESIGN_BROKEN_LINKS")
    assert "https://acme.ae/old (HTTP 404" in found.evidence  # /new is not in the routes: 404


def test_a_link_that_redirects_off_the_site_is_neither_followed_nor_broken(audit):
    audit.home(html(body=links("/promo")))
    audit.routes[HOME + "promo"] = redirect("https://partner.example/offer")
    outcome = audit.run()
    assert "DESIGN_BROKEN_LINKS" not in codes(outcome)
    assert "https://partner.example/offer" not in audit.site.urls


def test_what_the_crawler_already_saw_is_not_asked_again(audit):
    audit.home(html(body=links("/fine", "/dead", "/blocked")))
    audit.add(HOME + "fine", html(), status=200)
    audit.add(HOME + "dead", None, status=404, fetch_error="http_status: HTTP 404")
    audit.add(HOME + "blocked", None, status=403, blocked=True, fetch_error="blocked: HTTP 403")
    outcome = audit.run()
    found = only(outcome, "DESIGN_BROKEN_LINKS")
    assert found.evidence == "1 broken internal link(s): https://acme.ae/dead (HTTP 404, on https://acme.ae/)"
    assert head_requests(audit) == []


def test_links_are_checked_once_however_often_they_appear(audit):
    audit.home(html(body=links("/a", "/a", "/a/", "/a#top")))
    audit.add(HOME + "about", html(body=links("/a")))
    audit.run()
    assert head_requests(audit) == [HOME + "a"]


def test_links_that_are_never_requested(audit):
    audit.home(html(body=links(
        "https://www.facebook.com/acme", "https://www.linkedin.com/company/acme",
        "https://other-site.example/", "https://evil-acme.ae/", "http://127.0.0.1/admin",
        "/wp-login.php", "/cart", "mailto:a@acme.ae", "tel:+971", "javascript:void(0)", "#top",
        "/my-account/orders")))
    outcome = audit.run()
    assert head_requests(audit) == []
    assert "DESIGN_BROKEN_LINKS" not in codes(outcome)


def test_internal_files_and_subdomains_are_checked(audit):
    audit.home(html(body=links("/menu.pdf", "https://shop.acme.ae/", "https://www.acme.ae/x")))
    audit.run()
    assert set(head_requests(audit)) == {
        HOME + "menu.pdf", "https://shop.acme.ae/", "https://www.acme.ae/x"}


def test_a_link_robots_txt_disallows_is_not_requested(audit):
    audit.routes[HOME + "robots.txt"] = page("User-agent: *\nDisallow: /private\n", 200, "text/plain")
    audit.home(html(body=links("/private/page", "/open")))
    audit.run()
    assert head_requests(audit) == [HOME + "open"]


def test_the_link_cap_comes_from_config_and_is_reported(audit, monkeypatch):
    monkeypatch.setattr(design_audit, "DESIGN_LINK_CHECK_MAX_LINKS", 4)
    audit.home(html(body=links(*[f"/p{i}" for i in range(10)])))
    for i in range(10):
        audit.routes[HOME + f"p{i}"] = page("", 404)
    outcome = audit.run()
    assert len(head_requests(audit)) == 4
    assert only(outcome, "DESIGN_BROKEN_LINKS").evidence.startswith("4 broken internal link(s)")
    assert outcome.partial["DESIGN_BROKEN_LINKS"] == "checked 4 of 10 internal links"


def test_the_default_caps_are_fifteen_each():
    assert (config.DESIGN_LINK_CHECK_MAX_LINKS, config.DESIGN_LINK_CHECK_MAX_IMAGES) == (15, 15)


def test_unchecked_links_are_noted_and_nothing_is_claimed_about_them(audit):
    audit.home(html(body=links(*[f"/p{i}" for i in range(20)])))
    for i in range(20):
        audit.routes[HOME + f"p{i}"] = page("", 200)
    outcome = audit.run()
    assert "DESIGN_BROKEN_LINKS" not in codes(outcome)
    assert len(head_requests(audit)) == 15
    assert outcome.partial["DESIGN_BROKEN_LINKS"] == "checked 15 of 20 internal links"


def test_a_failing_link_request_is_not_a_broken_link(audit):
    audit.home(html(body=links("/slow", "/gone")))
    audit.routes[HOME + "slow"] = FetchError("timeout")
    audit.routes[HOME + "gone"] = page("", 404)
    found = only(audit.run(), "DESIGN_BROKEN_LINKS")
    assert found.evidence.startswith("1 broken internal link(s): https://acme.ae/gone")


def test_the_time_budget_stops_the_checks_and_says_so(audit):
    audit.home(html(body=links(*[f"/p{i}" for i in range(10)])))
    for i in range(10):
        audit.routes[HOME + f"p{i}"] = page("", 200)
    outcome = audit.run(settings={"crawl_time_budget_seconds": 8})
    assert 0 < len(head_requests(audit)) < 10
    assert "budget" in outcome.partial["DESIGN_BROKEN_LINKS"]
    assert audit.clock() - 1000 < 8 + 1.25


def test_requests_for_checks_are_polite(audit):
    audit.routes[HOME + "robots.txt"] = page("User-agent: *\nCrawl-delay: 3\n", 200, "text/plain")
    audit.home(html(body=links("/a", "/b", "/c")))
    start = audit.clock()
    audit.run()
    log = [entry for entry in audit.site.log if not entry[0].endswith("/robots.txt")]
    assert len(log) >= 4
    assert log[0][1] - start >= 3.0  # the first request waits too: the crawler's last one is unknown
    assert all(later[1] - earlier[2] >= 3.0 for earlier, later in zip(log, log[1:]))


def test_links_without_a_fetcher_use_only_what_the_crawler_saw(audit):
    audit.home(html(body=links("/dead", "/unknown")))
    audit.add(HOME + "dead", None, status=404, fetch_error="http_status: HTTP 404")
    outcome = audit.run(http=None)
    assert only(outcome, "DESIGN_BROKEN_LINKS").evidence.startswith("1 broken internal link(s)")
    assert "were not checked" in outcome.partial["DESIGN_BROKEN_LINKS"]


def test_links_without_a_fetcher_and_nothing_known_are_not_measured(audit):
    audit.home(html(body=links("/unknown")))
    outcome = audit.run(http=None)
    assert outcome.not_measured["DESIGN_BROKEN_LINKS"] == "no fetcher was given"


def test_a_site_with_no_internal_links_has_no_broken_ones(audit):
    audit.home()
    outcome = audit.run()
    assert "DESIGN_BROKEN_LINKS" not in outcome.not_measured | {c: 1 for c in codes(outcome)}


# --- broken images -----------------------------------------------------------


def pictures(*paths):
    return "".join(f'<img src="{p}" alt="photo">' for p in paths)


def test_an_image_that_answers_4xx_is_broken(audit):
    audit.home(html(body=pictures("/a.jpg", "/b.jpg", "/c.jpg")))
    audit.routes[HOME + "a.jpg"] = page("", 404)
    audit.routes[HOME + "b.jpg"] = page("", 410)
    audit.routes[HOME + "c.jpg"] = page("", 200, "image/jpeg")
    found = only(audit.run(), "DESIGN_BROKEN_IMAGES")
    assert found.evidence.startswith("2 broken image(s): https://acme.ae/a.jpg (HTTP 404, on https://acme.ae/)")
    assert found.email_detail == "2 images fail to load; fixing them improves trust and looks."


@pytest.mark.parametrize("status, fires", [(404, True), (410, True)] + [(c, False) for c in NOT_PROOF])
def test_image_statuses(audit, status, fires):
    audit.home(html(body=pictures("/a.jpg")))
    audit.routes[HOME + "a.jpg"] = page("", status)
    assert ("DESIGN_BROKEN_IMAGES" in codes(audit.run())) is fires


def test_lazy_images_are_checked_and_pixels_data_uris_and_srcset_are_not(audit):
    audit.home(html(body=(
        '<img data-src="/lazy.jpg">'
        '<img src="/pixel.gif" width="1" height="1">'
        '<img src="data:image/png;base64,AAAA">'
        '<img srcset="/s1.jpg 1x, /s2.jpg 2x">')))
    audit.run()
    assert head_requests(audit) == [HOME + "lazy.jpg"]


def test_images_on_other_domains_are_not_requested_and_are_counted(audit):
    audit.home(html(body=pictures("/own.jpg", "https://cdn.example/a.jpg", "https://www.facebook.com/p.png")))
    outcome = audit.run()
    assert head_requests(audit) == [HOME + "own.jpg"]
    assert outcome.partial["DESIGN_BROKEN_IMAGES"] == "2 images on other domains were not checked"


def test_only_off_site_images_means_nothing_to_check(audit):
    audit.home(html(body=pictures("https://cdn.example/a.jpg")))
    outcome = audit.run()
    assert head_requests(audit) == []
    assert "DESIGN_BROKEN_IMAGES" not in codes(outcome) + list(outcome.not_measured)
    assert outcome.partial["DESIGN_BROKEN_IMAGES"] == "1 images on other domains were not checked"


def test_the_image_cap_comes_from_config(audit, monkeypatch):
    monkeypatch.setattr(design_audit, "DESIGN_LINK_CHECK_MAX_IMAGES", 3)
    audit.home(html(body=pictures(*[f"/i{i}.jpg" for i in range(8)])))
    outcome = audit.run()
    assert len(head_requests(audit)) == 3
    assert outcome.partial["DESIGN_BROKEN_IMAGES"] == "checked 3 of 8 images"


def test_the_same_image_on_many_pages_is_checked_once(audit):
    audit.home(html(body=pictures("/logo.png")))
    audit.add(HOME + "about", html(body=pictures("/logo.png")))
    audit.run()
    assert head_requests(audit).count(HOME + "logo.png") == 1


def test_images_without_a_fetcher_are_not_measured(audit):
    audit.home(html(body=pictures("/a.jpg")))
    outcome = audit.run(http=None)
    assert outcome.not_measured["DESIGN_BROKEN_IMAGES"] == "no fetcher was given"


# --- outdated technology -----------------------------------------------------


@pytest.mark.parametrize(
    "src, fires, shown",
    [("/js/jquery-1.12.4.min.js", True, "jQuery 1.12.4"),
     ("/js/jquery-1.7.js", True, "jQuery 1.7"),
     ("/js/jquery-2.2.4.min.js", True, "jQuery 2.2.4"),
     ("https://code.jquery.com/jquery-2.1.0.min.js", True, "jQuery 2.1.0"),
     ("https://ajax.googleapis.com/ajax/libs/jquery/1.11.3/jquery.min.js", True, "jQuery 1.11.3"),
     ("/wp-includes/js/jquery/jquery.min.js?ver=1.12.4", True, "jQuery 1.12.4"),
     ("/js/jquery-3.0.0.min.js", False, None),
     ("/js/jquery-3.6.0.min.js", False, None),
     ("https://ajax.googleapis.com/ajax/libs/jquery/3.5.1/jquery.min.js", False, None),
     ("/js/jquery.min.js", False, None),  # no version: nothing is claimed
     ("/js/jquery.min.js?ver=3.7.1", False, None),
     ("/js/jquery-ui-1.12.1.min.js", False, None),
     ("/js/jquery-migrate-1.4.1.min.js", False, None),
     ("/js/jquery.validate.min.js", False, None),
     ("/js/jquery-latest.js", False, None),
     ("https://cdn.example/jquery/2.1.4/jquery.js", True, "jQuery 2.1.4"),
     ("/blog/wp-includes/js/jquery/jquery.js?ver=1.12.4-wp", True, "jQuery 1.12.4"),
     ("wp-includes/js/jquery/jquery.min.js?ver=2.2.4", True, "jQuery 2.2.4"),
     ("/wp-includes/js/jquery/jquery.min.js?ver=3.7.1", False, None),
     # Query parameters outside WordPress's own file are cache busters, not versions.
     ("/js/jquery.min.js?ver=1.0", False, None),
     ("/js/jquery.min.js?v=1.2.3", False, None),
     ("/js/jquery.min.js?cache=2.0", False, None),
     ("/js/jquery.min.js?theme=1.4", False, None),
     ("/js/jquery.js?ver=1.12.4", False, None),
     ("/wp-content/themes/acme/js/jquery.min.js?ver=1.0.0", False, None),
     ("/wp-content/plugins/x/jquery/jquery.js?ver=1.4.2", False, None),
     # On WordPress's file, only `ver`, and only a version written in full.
     ("/wp-includes/js/jquery/jquery.min.js?v=1.2.3", False, None),
     ("/wp-includes/js/jquery/jquery.min.js?cache=2.0.0", False, None),
     ("/wp-includes/js/jquery/jquery.min.js?ver=1.0", False, None),
     ("/wp-includes/js/jquery/jquery.min.js?ver=1699999999", False, None),
     ("/wp-includes/js/jquery/jquery.min.js?ver=1.12.4&ver=3.7.1", False, None),
     ("/wp-includes/js/jquery/jquery-migrate.min.js?ver=1.4.1", False, None),
     ("/wp-includes/js/jquery/ui/core.min.js?ver=1.11.4", False, None),
     # The file name outranks whatever the query says.
     ("/js/jquery-3.6.0.min.js?ver=1.0.0", False, None),
     ("http://[broken/jquery.js", False, None)],
)
def test_jquery_versions(audit, src, fires, shown):
    audit.home(html(head=f'<script src="{src}"></script>'))
    outcome = audit.run()
    assert ("DESIGN_OUTDATED_TECH" in codes(outcome)) is fires
    if fires:
        assert only(outcome, "DESIGN_OUTDATED_TECH").email_detail == (
            f"Site relies on {shown}, which is outdated; modern code loads faster.")


def test_the_jquery_limit_comes_from_config(audit, monkeypatch):
    monkeypatch.setattr(design_audit, "DESIGN_OLD_JQUERY_BELOW", 4)
    audit.home(html(head='<script src="/js/jquery-3.6.0.min.js"></script>'))
    assert "DESIGN_OUTDATED_TECH" in codes(audit.run())


@pytest.mark.parametrize(
    "body, what",
    [('<object data="/intro.swf" type="application/x-shockwave-flash"></object>', "Flash"),
     ('<embed src="/intro.swf">', "Flash"),
     ('<object classid="clsid:D27CDB6E-AE6D-11cf-96B8-444553540000"><param name="movie" value="a.swf"></object>', "Flash"),
     ("<marquee>Sale!</marquee>", "marquee tags"),
     ("<font color='red'>Hello</font>", "font tags")],
)
def test_old_html(audit, body, what):
    audit.home(html(body=body))
    found = only(audit.run(), "DESIGN_OUTDATED_TECH")
    assert f"relies on {what}," in found.email_detail


def test_an_ordinary_object_is_not_flash(audit):
    audit.home(html(body='<object data="/menu.pdf" type="application/pdf"></object>'))
    assert "DESIGN_OUTDATED_TECH" not in codes(audit.run())


def table(*, th=False, attrs="", inner="<tr><td>x</td></tr>"):
    head = "<tr><th>Name</th></tr>" if th else ""
    return f"<table {attrs}>{head}{inner}</table>"


@pytest.mark.parametrize(
    "body, fires",
    [(table(attrs='cellpadding="0"') * 2, True),
     (table(attrs='width="100%"') * 3, True),
     (table(attrs='border="0"') * 2, True),
     (table(attrs='bgcolor="#fff"') * 2, True),
     (table(inner="<tr><td>" + table() + "</td></tr>"), True),  # one table inside another
     (table(attrs='cellpadding="0"'), False),  # one is not a layout
     (table(th=True, attrs='cellpadding="0"') * 3, False),  # a table with headings is data
     (table() * 3, False),  # plain tables with no sign of layout
     ("", False)],
)
def test_layout_tables(audit, body, fires):
    audit.home(html(body=body))
    outcome = audit.run()
    assert ("DESIGN_OUTDATED_TECH" in codes(outcome)) is fires
    if fires:
        assert "relies on table layouts," in only(outcome, "DESIGN_OUTDATED_TECH").email_detail


def test_the_layout_table_limit_comes_from_config(audit, monkeypatch):
    monkeypatch.setattr(design_audit, "DESIGN_LAYOUT_TABLES_MIN", 1)
    audit.home(html(body=table(attrs='cellpadding="0"')))
    assert "DESIGN_OUTDATED_TECH" in codes(audit.run())


def test_one_finding_lists_everything_old_and_names_the_worst_first(audit):
    audit.home(html(
        head='<script src="/jquery-1.9.1.min.js"></script>',
        body="<marquee>a</marquee><font>b</font><font>c</font>"
             '<embed src="/x.swf">'))
    audit.add(HOME + "about", html(body=table(attrs='cellpadding="0"') * 2))
    outcome = audit.run()
    [found] = [f for f in outcome.findings if f.code == "DESIGN_OUTDATED_TECH"]
    assert found.email_detail.startswith("Site relies on Flash,")
    for part in ("1 Flash object(s) on https://acme.ae/", "jQuery 1.9.1 (https://acme.ae/jquery-1.9.1.min.js) on https://acme.ae/",
                 "1 <marquee> tag(s)", "2 <font> tag(s)", "2 layout table(s) on https://acme.ae/about"):
        assert part in found.evidence, part
    assert found.page_url == HOME


# --- favicon -----------------------------------------------------------------


@pytest.mark.parametrize(
    "link", ['<link rel="icon" href="/f.png">', '<link rel="shortcut icon" href="/f.ico">',
             '<link rel="apple-touch-icon" href="/a.png">', '<LINK REL="ICON" HREF="data:image/png;base64,AA">'],
)
def test_a_favicon_link_means_no_request(audit, link):
    audit.home(html(icon=False, head=link))
    outcome = audit.run()
    assert "DESIGN_NO_FAVICON" not in codes(outcome)
    assert HOME + "favicon.ico" not in audit.site.urls


@pytest.mark.parametrize("bad", ['<link rel="icon" href="">', '<link rel="stylesheet" href="/icon.css">',
                                 '<link rel="icon">'])
def test_a_link_without_an_icon_does_not_count(audit, bad):
    audit.home(html(icon=False, head=bad))
    audit.routes[HOME + "favicon.ico"] = page("", 404)
    assert "DESIGN_NO_FAVICON" in codes(audit.run())


@pytest.mark.parametrize(
    "answer, fires, why",
    [(page("", 200, "image/x-icon"), False, None),
     (page("", 200, "image/vnd.microsoft.icon"), False, None),
     (page("", 200, ""), False, None),
     (page("<html>", 200, "text/html"), True, "returned HTTP 200 (text/html, not an image)"),
     (page("", 404), True, "returned HTTP 404"),
     (page("", 410), True, "returned HTTP 410"),
     (page("", 403), False, "returned HTTP 403"),
     (page("", 500), False, "returned HTTP 500"),
     (FetchError("timeout"), False, "could not be fetched (timeout)")],
)
def test_the_default_favicon_address_is_tried_when_there_is_no_link(audit, answer, fires, why):
    audit.home(html(icon=False))
    audit.routes[HOME + "favicon.ico"] = answer
    outcome = audit.run()
    assert ("DESIGN_NO_FAVICON" in codes(outcome)) is fires
    if fires:
        assert why in only(outcome, "DESIGN_NO_FAVICON").evidence
    elif why:
        assert why in outcome.not_measured["DESIGN_NO_FAVICON"]
    assert head_requests(audit) == [HOME + "favicon.ico"]


def test_a_favicon_that_redirects_to_an_icon_is_found(audit):
    audit.home(html(icon=False))
    audit.routes[HOME + "favicon.ico"] = redirect(HOME + "static/icon.ico")
    audit.routes[HOME + "static/icon.ico"] = page("", 200, "image/x-icon")
    assert "DESIGN_NO_FAVICON" not in codes(audit.run())


def test_a_favicon_robots_txt_disallows_is_not_requested_or_reported(audit):
    audit.routes[HOME + "robots.txt"] = page("User-agent: *\nDisallow: /favicon.ico\n", 200, "text/plain")
    audit.home(html(icon=False))
    outcome = audit.run()
    assert "DESIGN_NO_FAVICON" not in codes(outcome)
    assert "does not allow" in outcome.not_measured["DESIGN_NO_FAVICON"]
    assert HOME + "favicon.ico" not in audit.site.urls


def test_favicon_without_a_fetcher_is_not_measured(audit):
    audit.home(html(icon=False))
    assert audit.run(http=None).not_measured["DESIGN_NO_FAVICON"] == "no fetcher was given"


# --- free email on the site --------------------------------------------------

FREE = "DESIGN_FREE_EMAIL_ON_SITE"


@pytest.mark.parametrize(
    "body, provider",
    [('<footer><a href="mailto:clinic@gmail.com">Mail</a></footer>', "Gmail"),
     ('<a href="mailto:Clinic@GMAIL.com?subject=Hi%20there">Email us</a>', "Gmail"),
     ("<p>Email: dr.khan@yahoo.com</p>", "Yahoo"),
     ("<address>acme@hotmail.com</address>", "Hotmail"),
     ("<p>Contact us at acme@outlook.com</p>", "Outlook"),
     ('<div class="contact-info">acme@rediffmail.com</div>', "Rediffmail"),
     ('<script type="application/ld+json">{"@type":"Dentist","email":"acme@gmail.com"}</script>', "Gmail")],
)
def test_free_email_providers(audit, body, provider):
    audit.home(html(body=body))
    found = only(audit.run(), FREE)
    assert found.email_label == f"{provider} address on a business site"
    assert found.email_detail == "A branded email would build trust."


def test_exactly_the_five_providers_of_section_10_are_reported():
    assert sorted(config.DESIGN_FREE_EMAIL_PROVIDERS) == [
        "gmail.com", "hotmail.com", "outlook.com", "rediffmail.com", "yahoo.com"]


@pytest.mark.parametrize(
    "address",
    ["acme@emirates.net.ae", "acme@eim.ae", "praxis@bluewin.ch", "praxis@gmx.ch", "praxis@gmx.net",
     "acme@googlemail.com", "acme@live.com", "acme@icloud.com", "acme@aol.com", "acme@proton.me",
     "acme@yahoo.co.uk"],
)
def test_an_internet_provider_or_other_mail_service_is_not_reported(audit, address):
    """They are in email_providers.yaml for dedupe (Section 15), not part of this check."""
    audit.home(html(body=f'<footer><a href="mailto:{address}">Mail</a> {address}</footer>'))
    audit.add(HOME + "contact", html(body=f"<p>Email: {address}</p>"))
    outcome = audit.run()
    assert FREE not in codes(outcome) and FREE not in outcome.not_measured


@pytest.mark.parametrize(
    "body",
    ['<a href="mailto:info@acme.ae">Email us</a>', "<p>Email: sales@acme.ae</p>",
     "<p>Email: user@gmail.com.evil.test</p>",  # a different domain
     "<p>logo@2x.png</p>", "<p>Email: name [at] gmail [dot] com</p>",  # not an address as written
     "<p>no email here</p>"],
)
def test_other_addresses_are_not_free_ones(audit, body):
    audit.home(html(body=body))
    assert FREE not in codes(audit.run())


@pytest.mark.parametrize(
    "body",
    [# ordinary page text, including someone else's address
     "<p>a@gmail.com</p>",
     "<p>Our supplier is a@gmail.com</p>",
     "<p>Our supplier's email: a@gmail.com</p>",
     "<article><p>Maria told us to write to a@gmail.com for the recipe.</p></article>",
     '<p>Ask for it: <a href="mailto:a@gmail.com">a@gmail.com</a></p>',
     '<nav><a href="/contact">Contact</a></nav><p>a@gmail.com</p>',
     '<article><footer>Posted by a@gmail.com</footer></article>',
     # testimonials, reviews, comments, quotations and samples, wherever they sit
     '<div class="testimonial"><p>Great clinic! Email: a@gmail.com</p></div>',
     '<section id="reviews"><a href="mailto:a@gmail.com">Email us</a></section>',
     '<ol class="comment-list"><li>Contact me at a@gmail.com</li></ol>',
     "<blockquote>You can contact us at a@gmail.com</blockquote>",
     '<footer><div class="testimonials">Jane, a@gmail.com</div></footer>',
     "<pre>Email: a@gmail.com</pre>",
     '<div itemscope itemtype="https://schema.org/Review">Email: a@gmail.com</div>',
     # examples and placeholders
     '<div class="contact">Enter your address, e.g. a@gmail.com</div>',
     "<footer>For example: a@gmail.com</footer>",
     '<footer><a href="mailto:yourname@gmail.com">yourname@gmail.com</a></footer>',
     "<p>Email: example@gmail.com</p>",
     # structured data about someone else, or unreadable
     '<script type="application/ld+json">{"@type":"Person","email":"a@gmail.com"}</script>',
     '<script type="application/ld+json">{"@type":"Dentist","review":{"author":'
     '{"@type":"Person","email":"a@gmail.com"}}}</script>',
     '<script type="application/ld+json">{"email":"a@gmail.com",}</script>',
     '<script>var x = "a@gmail.com";</script>'],
)
def test_an_address_that_is_not_presented_as_the_contact_does_not_count(audit, body):
    audit.home(html(body=body))
    outcome = audit.run()
    assert FREE not in codes(outcome) and FREE not in outcome.not_measured


@pytest.mark.parametrize(
    "body, says",
    [('<footer><a href="mailto:a@gmail.com">a@gmail.com</a></footer>', "is in the footer of"),
     ('<div class="site-footer">a@gmail.com</div>', "is in the footer of"),
     ("<header>a@gmail.com</header>", "is in the header of"),
     ("<address>Acme, Dubai<br>a@gmail.com</address>", "is in the address block of"),
     ('<section id="contact"><p>a@gmail.com</p></section>', "is in a contact section of"),
     ("<p><strong>Email:</strong> a@gmail.com</p>", "is given as a contact address on"),
     ("<h4>Email</h4><p>a@gmail.com</p>", "is given as a contact address on"),
     ("<table><tr><td>E-mail</td><td>a@gmail.com</td></tr></table>", "is given as a contact address on"),
     ("<p>Phone: 04 000 0000 | Email: a@gmail.com</p>", "is given as a contact address on"),
     ('<p>Email us at <a href="mailto:a@gmail.com">a@gmail.com</a></p>', "is given as a contact address on"),
     ('<a href="mailto:a@gmail.com">Contact us</a>', "is given as a contact address on"),
     ('<script type="application/ld+json">{"@graph":[{"@type":"LocalBusiness",'
      '"contactPoint":{"email":"mailto:a@gmail.com"}}]}</script>',
      "is the business email in the structured data of"),
     # the clearest place is the one named
     ('<p>Email: a@gmail.com</p><footer>a@gmail.com</footer>', "is in the footer of")],
)
def test_an_address_presented_as_the_contact_counts_and_the_evidence_says_where(audit, body, says):
    audit.home(html(body=body))
    assert only(audit.run(), FREE).evidence == f"a@gmail.com {says} https://acme.ae/"


@pytest.mark.parametrize(
    "path, title, heading",
    [("contact", "Acme", "Hello"), ("contact-us/", "Acme", "Hello"), ("en/contactus.html", "Acme", "x"),
     ("kontakt", "Praxis", "Hallo"), ("get-in-touch", "Acme", "x"), ("p7", "Contact Us | Acme", "x"),
     ("p8", "Acme", "Contact us"), ("p9", "Acme - Kontakt", "x")],
)
def test_on_a_contact_page_an_address_in_the_text_counts(audit, path, title, heading):
    audit.home()
    audit.add(HOME + path, f"<html><head><title>{title}</title></head><body><h1>{heading}</h1>"
              "<p>owner@gmail.com</p></body></html>")
    found = only(audit.run(), FREE)
    assert found.page_url == HOME + path
    assert found.evidence == f"owner@gmail.com is on the contact page {HOME}{path}"


@pytest.mark.parametrize(
    "path, title", [("contact-lenses", "Contact Lenses | Acme"), ("about", "About - Acme"),
                    ("blog/contact-sports-injuries", "Contact sports injuries")],
)
def test_a_page_that_only_mentions_contact_is_not_a_contact_page(audit, path, title):
    audit.home()
    audit.add(HOME + path, f"<html><head><title>{title}</title></head><body><h1>{title}</h1>"
              "<p>owner@gmail.com</p></body></html>")
    assert FREE not in codes(audit.run())


def test_a_testimonial_or_example_on_a_contact_page_still_does_not_count(audit):
    audit.home()
    audit.add(HOME + "contact", html(
        body='<blockquote>a@gmail.com</blockquote><p>e.g. b@gmail.com</p>'
             '<div class="reviews">c@gmail.com</div>'))
    assert FREE not in codes(audit.run())


def test_the_clearest_address_names_the_provider_and_others_are_listed(audit):
    audit.home(html(body="<p>Email: a@yahoo.com</p>"))
    audit.add(HOME + "contact", html(body="<p>b@gmail.com c@acme.ae d@hotmail.com</p>"))
    found = only(audit.run(), FREE)
    assert found.email_label.startswith("Gmail")
    assert found.evidence == (f"b@gmail.com is on the contact page {HOME}contact; "
                              "also found: d@hotmail.com, a@yahoo.com")


# --- screenshots, out of the PageSpeed answer ----------------------------------


def files(audit):
    """Every file under data/screenshots/<audit id>, temporary ones included."""
    folder = audit.data_dir / "screenshots" / audit.audit_id
    return {p.name: p.read_bytes() for p in folder.glob("*") if p.is_file()}


def paths(audit):
    row = audit.row()
    return row["screenshot_desktop_path"], row["screenshot_mobile_path"]


def both(label, **changes):
    return psi(
        mobile={"screenshot": picture(label + " mobile"), **changes},
        desktop={"screenshot": picture(label + " desktop"), **changes},
    )


def test_both_screenshots_are_saved_relative_to_the_data_folder(audit):
    audit.home()
    audit.psi = both("new")
    outcome = audit.run()
    assert outcome.screenshots == {
        "desktop": f"screenshots/{audit.audit_id}/desktop.jpg",
        "mobile": f"screenshots/{audit.audit_id}/mobile.jpg",
    }
    assert outcome.screenshot_errors == {}
    assert files(audit) == {"desktop.jpg": JPG + b"new desktop", "mobile.jpg": JPG + b"new mobile"}
    assert paths(audit) == (outcome.screenshots["desktop"], outcome.screenshots["mobile"])


def test_the_full_page_picture_is_kept_beside_the_first_screen(audit):
    audit.home()
    audit.psi = psi(mobile={"full_screenshot": picture("whole page", "webp")})
    outcome = audit.run()
    assert files(audit)["mobile-full.webp"] == WEBP + b"whole page"
    assert outcome.screenshots["mobile"].endswith("/mobile.jpg")  # the row names the first screen
    assert "desktop-full.webp" not in files(audit)


def test_a_png_is_kept_as_a_png(audit):
    audit.home()
    audit.psi = psi(mobile={"screenshot": picture("m", "png")})
    assert audit.run().screenshots["mobile"].endswith("/mobile.png")
    assert files(audit)["mobile.png"] == PNG + b"m"


@pytest.mark.parametrize("device", ["mobile", "desktop"])
def test_one_failed_pagespeed_run_leaves_the_other_screenshot(audit, device):
    audit.home()
    report = both("new")
    del report.results[device]
    report.errors[device] = "PageSpeed did not answer in time"
    audit.psi = report
    outcome = audit.run()
    other = {"mobile": "desktop", "desktop": "mobile"}[device]
    assert outcome.screenshots[device] is None and outcome.screenshots[other]
    assert outcome.screenshot_errors == {device: "PageSpeed did not answer in time"}
    assert list(files(audit)) == [f"{other}.jpg"]
    assert audit.row()[f"screenshot_{device}_path"] is None


@pytest.mark.parametrize(
    "report, why",
    [(None, "PageSpeed was not run"), (failed_psi("PageSpeed returned HTTP 500"), "PageSpeed returned HTTP 500")],
    ids=["not run", "failed"],
)
def test_without_pagespeed_there_is_no_screenshot_and_the_audit_goes_on(audit, report, why):
    audit.home(html(viewport=False))
    audit.psi = report
    outcome = audit.run()
    assert outcome.screenshots == {"desktop": None, "mobile": None}
    assert outcome.screenshot_errors == {"desktop": why, "mobile": why}
    assert files(audit) == {} and paths(audit) == (None, None)
    assert codes(outcome) == ["DESIGN_NO_VIEWPORT"]


def test_an_answer_without_a_picture_gives_none_and_keeps_its_numbers(audit):
    audit.home()
    audit.psi = psi(mobile={"screenshot": None, "performance": 20})
    outcome = audit.run()
    assert outcome.screenshots["mobile"] is None
    assert outcome.screenshot_errors == {"mobile": "PageSpeed sent no screenshot"}
    assert "DESIGN_SLOW_MOBILE" in codes(outcome)


def test_a_rerun_without_a_picture_removes_the_old_one_so_it_cannot_mislead(audit):
    audit.home()
    audit.psi = both("old", full_screenshot=picture("whole", "webp"))
    audit.run()
    audit.psi = psi(mobile={"screenshot": None}, desktop={"screenshot": picture("new", "png")})
    audit.run()
    assert files(audit) == {"desktop.png": PNG + b"new"}
    assert paths(audit) == (f"screenshots/{audit.audit_id}/desktop.png", None)


@pytest.mark.parametrize(
    "trigger",
    ["BEFORE INSERT ON findings", "BEFORE UPDATE ON audits", "BEFORE DELETE ON findings"],
)
def test_a_failed_save_leaves_the_earlier_screenshots_exactly_as_they_were(audit, trigger):
    audit.home(html(viewport=False))
    audit.psi = both("old", full_screenshot=picture("old whole", "webp"))
    audit.run()
    before, row, on_disk = audit.stored(), audit.row(), files(audit)
    assert len(on_disk) == 4
    audit.sql(f"CREATE TRIGGER refuse {trigger} BEGIN SELECT RAISE(ABORT, 'no'); END")
    audit.psi = both("new", full_screenshot=picture("new whole", "webp"))
    with pytest.raises(sqlite3.Error):
        audit.run()
    assert files(audit) == on_disk  # not replaced, and no temporary file left
    assert audit.row() == row and audit.stored() == before


def test_a_first_run_that_cannot_be_saved_leaves_no_file_at_all(audit):
    audit.home(html(viewport=False))
    audit.sql("CREATE TRIGGER refuse BEFORE INSERT ON findings BEGIN SELECT RAISE(ABORT, 'no'); END")
    with pytest.raises(sqlite3.Error):
        audit.run()
    assert files(audit) == {} and paths(audit) == (None, None)


def test_the_row_names_no_picture_while_the_files_are_put_in_place(audit, monkeypatch):
    audit.home()
    audit.psi = both("old")
    audit.run()
    seen = []
    real = screenshot.Staged.publish

    def publish(self):
        seen.append(paths(audit))
        real(self)

    monkeypatch.setattr(screenshot.Staged, "publish", publish)
    audit.psi = both("new")
    audit.run()
    assert seen == [(None, None), (None, None)]
    assert all(paths(audit))


def test_no_file_has_its_final_name_until_the_findings_are_committed(audit, monkeypatch):
    audit.home(html(viewport=False))
    real_store, real_publish = design_audit._store, screenshot.Staged.publish
    seen = {}

    def store(conn, *args):
        seen["before the save"] = sorted(files(audit))
        real_store(conn, *args)
        seen["after the save"] = sorted(files(audit))

    def publish(self):
        # A separate connection: it sees only what is committed.
        seen.setdefault("committed at first rename", len(audit.stored()))
        real_publish(self)

    monkeypatch.setattr(design_audit, "_store", store)
    monkeypatch.setattr(screenshot.Staged, "publish", publish)
    audit.run()
    for moment in ("before the save", "after the save"):
        assert len(seen[moment]) == 2 and all(n.endswith(".part") for n in seen[moment]), moment
    assert seen["committed at first rename"] == 1
    assert sorted(files(audit)) == ["desktop.jpg", "mobile.jpg"]


def test_an_unexpected_error_while_writing_a_picture_leaves_no_temporary_file(audit, monkeypatch):
    real = design_audit.stage

    def stage(data_dir, audit_id, device, image, **kwargs):
        if device == "mobile":
            raise RuntimeError("odd")
        return real(data_dir, audit_id, device, image, **kwargs)

    monkeypatch.setattr(design_audit, "stage", stage)
    audit.home(html(viewport=False))
    outcome = audit.run()
    assert outcome.screenshot_errors == {"mobile": "the mobile screenshot could not be saved (RuntimeError)"}
    assert sorted(files(audit)) == ["desktop.jpg"]
    assert [row["code"] for row in audit.stored()] == ["DESIGN_NO_VIEWPORT"]


def test_an_interrupted_run_leaves_no_temporary_file(audit, monkeypatch):
    def interrupted(*args):
        raise KeyboardInterrupt

    monkeypatch.setattr(design_audit, "_store", interrupted)
    audit.home()
    with pytest.raises(KeyboardInterrupt):
        audit.run()
    assert files(audit) == {}


# --- the PageSpeed key is never kept -----------------------------------------


@pytest.mark.parametrize("status", [200, 403])
def test_a_key_quoted_back_by_google_is_in_no_log_reason_or_stored_value(audit, caplog, status):
    key = "AIzaDummy+Key/0123=456&789"
    message = (f"Permission denied: Consumer 'api_key:{key}' has been suspended. "
               "See ?key=AIzaDummy%2BKey%2F0123%3D456%26789")
    google = httpx.MockTransport(lambda r: httpx.Response(status, json={"error": {"message": message}}))
    audit.home(html(viewport=False))
    with caplog.at_level("DEBUG"):
        outcome = audit.run(psi=None, pagespeed=PageSpeedClient(key, transport=google))
    assert "Consumer 'api_key:[redacted]' has been suspended" in outcome.not_measured["DESIGN_SLOW_MOBILE"]
    kept = [caplog.text, repr(outcome), repr(audit.stored()), repr(audit.row())]
    kept += [p.read_bytes().decode("latin-1") for p in audit.data_dir.rglob("*") if p.is_file()]
    for text in kept:
        assert "AIzaDummy" not in text and "456%26789" not in text


def test_a_file_that_cannot_be_renamed_into_place_is_not_named(audit, monkeypatch):
    audit.home(html(viewport=False))
    audit.psi = both("old")
    audit.run()
    real = screenshot.os.replace

    def replace_(source, target):
        if Path(target).name == "mobile.jpg":
            raise PermissionError(13, "Access is denied")
        real(source, target)

    monkeypatch.setattr(screenshot.os, "replace", replace_)
    audit.psi = both("new")
    outcome = audit.run()
    assert outcome.screenshots["mobile"] is None
    assert "could not be saved (Access is denied)" in outcome.screenshot_errors["mobile"]
    assert files(audit) == {"desktop.jpg": JPG + b"new desktop"}
    assert paths(audit) == (outcome.screenshots["desktop"], None)
    assert "DESIGN_NO_VIEWPORT" in [row["code"] for row in audit.stored()]


def test_a_picture_that_cannot_be_written_is_a_missing_screenshot(audit, monkeypatch):
    def full_disk(*args, **kwargs):
        raise OSError(28, "No space left on device")

    monkeypatch.setattr(Path, "write_bytes", full_disk)
    audit.home(html(viewport=False))
    outcome = audit.run()
    assert outcome.screenshots == {"desktop": None, "mobile": None}
    assert "could not be saved (No space left on device)" in outcome.screenshot_errors["desktop"]
    assert files(audit) == {} and paths(audit) == (None, None)
    assert "DESIGN_NO_VIEWPORT" in [row["code"] for row in audit.stored()]


def test_if_the_paths_cannot_be_recorded_the_findings_stay_and_no_row_names_a_file(audit):
    audit.sql(
        "CREATE TRIGGER refuse BEFORE UPDATE OF screenshot_desktop_path ON audits "
        "WHEN NEW.screenshot_desktop_path IS NOT NULL BEGIN SELECT RAISE(ABORT, 'no'); END"
    )
    audit.home(html(viewport=False))
    outcome = audit.run()
    assert outcome.screenshots == {"desktop": None, "mobile": None}
    assert outcome.screenshot_errors["desktop"] == "the screenshot could not be recorded"
    assert paths(audit) == (None, None)
    assert [row["code"] for row in audit.stored()] == ["DESIGN_NO_VIEWPORT"]


# --- PageSpeed must be about this site ---------------------------------------


@pytest.mark.parametrize(
    "final_urls, why",
    [(("https://parked.example/",), "ended up on parked.example"),
     (("https://acme.ae.evil.test/",), "ended up on acme.ae.evil.test"),
     (("https://notacme.ae/",), "ended up on notacme.ae"),
     (("https://acme.com/",), "ended up on acme.com"),
     ((HOME, "https://other.ae/"), "ended up on other.ae"),
     (("chrome-error://chromewebdata/",), "ended up on chromewebdata"),
     ((), "did not say which page it measured")],
)
def test_a_pagespeed_run_that_ended_up_elsewhere_is_not_measured(audit, final_urls, why):
    audit.home()
    bad = {"performance": 1, "seo": 1, "lcp_seconds": 30.0, "cls": 2.0, "final_urls": final_urls,
           "images": ((HOME + "huge.jpg", 9_000_000),), "full_screenshot": picture("w", "webp")}
    audit.psi = psi(mobile=bad, desktop=bad)
    outcome = audit.run()
    assert outcome.findings == []
    for code in [*PSI_CODES, PSI_SEO]:
        assert why in outcome.not_measured[code], code
    assert outcome.pagespeed == {"mobile": None, "desktop": None}
    assert audit.row()["pagespeed_mobile"] is None
    assert files(audit) == {} and paths(audit) == (None, None)


@pytest.mark.parametrize(
    "final",
    ["http://[broken/", "https://[::1", "https://acme.ae:port/", "https://acme.ae:99999999/",
     "http://acme.ae]/"],
)
def test_a_final_address_that_cannot_be_read_is_not_measured_and_nothing_crashes(audit, final):
    audit.home(html(viewport=False))
    audit.psi = psi(mobile={"performance": 1, "final_urls": (final,)},
                    desktop={"performance": 1, "final_urls": (HOME, final)})
    outcome = audit.run()
    assert codes(outcome) == ["DESIGN_NO_VIEWPORT"] and outcome.failed_checks == []
    assert outcome.not_measured["DESIGN_SLOW_MOBILE"] == (
        "PageSpeed named a final address that cannot be read")
    assert outcome.pagespeed == {"mobile": None, "desktop": None}
    assert files(audit) == {}


@pytest.mark.parametrize(
    "final", ["https://www.acme.ae/", "http://acme.ae/home", "https://m.acme.ae/", "https://ACME.ae/"]
)
def test_the_same_site_under_another_address_is_accepted(audit, final):
    audit.home()
    audit.psi = psi(mobile={"performance": 20, "final_urls": (final,)})
    outcome = audit.run()
    assert "DESIGN_SLOW_MOBILE" in codes(outcome) and outcome.screenshots["mobile"]


def test_only_the_run_that_ended_up_elsewhere_is_dropped(audit):
    audit.home()
    audit.psi = psi(mobile={"performance": 20, "final_urls": ("https://parked.example/",)},
                    desktop={"performance": 20})
    outcome = audit.run()
    assert codes(outcome) == ["DESIGN_SLOW_DESKTOP"]
    assert outcome.screenshots["mobile"] is None and outcome.screenshots["desktop"]


def test_the_client_reads_where_lighthouse_ended_up(audit):
    answer = json.loads((SAVED / "psi_mobile_bad.json").read_text(encoding="utf-8"))
    for key in ("finalDisplayedUrl", "finalUrl", "mainDocumentUrl"):
        answer["lighthouseResult"][key] = "https://parked.example/"
    google = httpx.MockTransport(lambda r: httpx.Response(200, json=answer))
    client = PageSpeedClient("a-test-key", transport=google)
    audit.home()
    outcome = audit.run(psi=None, pagespeed=client)
    assert outcome.findings == []
    assert "ended up on parked.example" in outcome.not_measured["DESIGN_SLOW_MOBILE"]
    assert files(audit) == {}


# --- storing: re-runs, isolation, rollback -------------------------------------


def test_running_twice_does_not_duplicate_findings(audit):
    audit.home(html(viewport=False, year=2019))
    audit.psi = psi(mobile={"performance": 20, "seo": 50})
    first = audit.run()
    audit.run()
    audit.run()
    rows = audit.stored()
    assert sorted(r["code"] for r in rows) == sorted(codes(first))
    assert len(rows) == len(set(r["code"] for r in rows)) == 4


def test_a_second_run_drops_findings_that_no_longer_apply(audit):
    audit.home(html(viewport=False))
    audit.psi = psi(mobile={"seo": 50})
    assert {r["code"] for r in audit.stored()} == set()
    audit.run()
    assert {r["code"] for r in audit.stored()} == {"DESIGN_NO_VIEWPORT", PSI_SEO}
    audit.sql("DELETE FROM pages")
    audit.home()
    audit.psi = psi()
    audit.run()
    assert audit.stored() == []


def test_a_rerun_with_pagespeed_down_clears_the_psi_findings_and_scores(audit):
    audit.home()
    audit.psi = psi(mobile={"performance": 20, "seo": 50})
    audit.run()
    assert audit.row()["pagespeed_mobile"] == 20
    audit.psi = failed_psi()
    outcome = audit.run()
    assert audit.stored() == []
    assert audit.row()["pagespeed_mobile"] is None
    assert PSI_SEO in outcome.not_measured


def test_a_second_run_leaves_other_findings_and_other_audits_alone(audit):
    audit.home(html(viewport=False))
    other = str(uuid.uuid4())
    audit.sql(
        "INSERT INTO audits (id, input_url, domain, region, created_at, updated_at)"
        " VALUES (?, 'x.com', 'x.com', 'uae', ?, ?)", [other, utc_now(), utc_now()],
    )
    for audit_id, category, code in [
        (audit.audit_id, "seo", "SEO_MISSING_TITLE"),  # B2's
        (other, "design", "DESIGN_NO_VIEWPORT"),  # another audit's
        (other, "seo", PSI_SEO),
    ]:
        audit.sql(
            "INSERT INTO findings (id, audit_id, category, code, severity, page_url, evidence,"
            " email_label, email_detail, created_at) VALUES (?, ?, ?, ?, 'high', 'u', 'e', 'l', 'd', ?)",
            [str(uuid.uuid4()), audit_id, category, code, utc_now()],
        )
    audit.run()
    audit.run()
    rows = audit.sql("SELECT audit_id, code FROM findings ORDER BY audit_id, code")
    assert sorted(r["code"] for r in rows if r["audit_id"] == audit.audit_id) == [
        "DESIGN_NO_VIEWPORT", "SEO_MISSING_TITLE"]
    assert sorted(r["code"] for r in rows if r["audit_id"] == other) == ["DESIGN_NO_VIEWPORT", PSI_SEO]


def test_the_audits_status_and_error_are_not_touched(audit):
    audit.home(html(viewport=False))
    audit.sql("UPDATE audits SET status = 'analyzing', error = 'kept'")
    audit.run()
    row = audit.row()
    assert (row["status"], row["error"]) == ("analyzing", "kept")


def test_a_failed_save_keeps_the_old_findings_scores_and_screenshots(audit):
    audit.home(html(viewport=False))
    audit.psi = psi(mobile={"performance": 20})
    audit.run()
    before, row = audit.stored(), audit.row()
    audit.sql("CREATE TRIGGER refuse BEFORE INSERT ON findings BEGIN SELECT RAISE(ABORT, 'no'); END")
    audit.psi = psi(mobile={"performance": 90})
    with pytest.raises(sqlite3.Error):
        audit.run()
    assert audit.stored() == before
    assert audit.row()["pagespeed_mobile"] == row["pagespeed_mobile"] == 20  # rolled back with it


@pytest.mark.parametrize("code", DESIGN)
def test_every_check_can_crash_without_taking_the_others_down(audit, monkeypatch, code):
    audit.home(html(viewport=False))
    audit.psi = psi(mobile={"performance": 20})

    def broken(ctx):
        raise RuntimeError("boom")

    monkeypatch.setitem(design_audit.CHECKS, code, broken)
    outcome = audit.run()
    assert outcome.failed_checks == [code]
    expected = {"DESIGN_NO_VIEWPORT", "DESIGN_SLOW_MOBILE"} - {code}
    assert set(codes(outcome)) == expected
    assert {r["code"] for r in audit.stored()} == expected


def test_a_template_that_asks_for_an_unknown_value_fails_only_its_check(audit, monkeypatch):
    texts = load_finding_texts()
    texts["DESIGN_NO_VIEWPORT"] = texts["DESIGN_NO_VIEWPORT"].model_copy(
        update={"email_detail": "Homepage has {nonsense}."})
    monkeypatch.setattr(design_audit, "load_finding_texts", lambda: texts)
    audit.home(html(viewport=False, year=2010))
    outcome = audit.run()
    assert outcome.failed_checks == ["DESIGN_NO_VIEWPORT"]
    assert codes(outcome) == ["DESIGN_OLD_COPYRIGHT"]


def test_a_page_that_cannot_be_parsed_is_left_out(audit, monkeypatch):
    audit.home()
    audit.add(HOME + "odd", html())
    real = design_audit._parse

    def parse(text, url):
        if url.endswith("/odd"):
            raise RuntimeError("cannot parse")
        return real(text, url)

    monkeypatch.setattr(design_audit, "_parse", parse)
    assert audit.run().pages_checked == [HOME]


def test_a_broken_text_file_stops_the_audit_with_a_config_error(audit, monkeypatch, tmp_path):
    bad = tmp_path / "finding_texts.yaml"
    bad.write_text("", encoding="utf-8")
    monkeypatch.setattr(design_audit, "load_finding_texts", lambda: load_finding_texts(bad))
    audit.home(html(viewport=False))
    with pytest.raises(ConfigError):
        audit.run()
    assert audit.stored() == []


def test_the_thresholds_are_read_from_config(audit, monkeypatch):
    audit.home()
    audit.psi = psi(mobile={"performance": 60})
    assert audit.run().findings == []
    monkeypatch.setattr(design_audit, "DESIGN_SLOW_MIN_SCORE", 70)
    assert codes(audit.run()) == ["DESIGN_SLOW_MOBILE"]


def test_the_psi_request_runs_alongside_the_rest(audit):
    """PageSpeed starts first and is joined at the end, so a slow Google doesn't add up."""
    events = []

    class Slow:
        def measure(self, url):
            events.append("psi started")
            return psi()

    audit.home()
    audit.run(psi=None, pagespeed=Slow())
    assert events == ["psi started"]


def test_a_pagespeed_client_that_raises_does_not_stop_the_audit(audit):
    class Broken:
        def measure(self, url):
            raise RuntimeError("boom")

    audit.home(html(viewport=False))
    outcome = audit.run(psi=None, pagespeed=Broken())
    assert codes(outcome) == ["DESIGN_NO_VIEWPORT"]
    assert outcome.not_measured["DESIGN_SLOW_MOBILE"] == "PageSpeed failed"


def test_with_no_final_url_pagespeed_is_not_measured(audit):
    audit.sql("UPDATE audits SET final_url = NULL")
    audit.home()
    calls = []

    class Spy:
        def measure(self, url):
            calls.append(url)

    outcome = audit.run(psi=None, pagespeed=Spy())
    assert calls == []
    assert outcome.not_measured["DESIGN_SLOW_MOBILE"] == "the audit has no final URL"


# --- shortened addresses in evidence -------------------------------------------


def test_a_long_address_with_non_ascii_letters_is_cut_between_characters_with_a_real_ellipsis(audit):
    path = "/bücher/مرحبا/" + "éèü" * 40 + ".jpg"
    long_url = HOME.rstrip("/") + path
    audit.home(html(body=f'<img src="{long_url}">'))
    audit.psi = psi(mobile={"images": ((long_url, 900 * 1024),)})
    found = only(audit.run(), "DESIGN_HEAVY_IMAGES")
    shown = found.evidence
    assert "…" in shown and "�" not in shown
    assert shown.encode("utf-8").decode("utf-8") == shown
    start = shown.index(HOME + "b")  # the address itself, not the page it is on
    piece = shown[start: shown.index("…") + 1]
    assert long_url.startswith(piece[:-1]) and len(piece) <= 91  # whole characters, then the ellipsis


# --- evidence figures never contradict their limit -------------------------------


@pytest.mark.parametrize(
    "lcp, shown",
    [(4.04, "4.04s (poor above 4s)"), (4.01, "4.01s (poor above 4s)"), (4.5, "4.5s (poor above 4s)"),
     (5.23, "5.2s (poor above 4s)"), (4.0004, "4.0004s (poor above 4s)")],
)
def test_the_lcp_is_shown_with_enough_digits_to_be_over_the_limit(audit, lcp, shown):
    audit.home()
    audit.psi = psi(mobile={"lcp_seconds": lcp})
    found = only(audit.run(), "DESIGN_POOR_LCP")
    assert shown in found.evidence
    assert found.email_detail.startswith(f"Main content takes {shown.split('s ')[0]}s")


@pytest.mark.parametrize(
    "cls, shown",
    [(0.254, "0.254 (flagged above 0.25)"), (0.2501, "0.2501 (flagged above 0.25)"),
     (0.26, "0.26 (flagged above 0.25)"), (0.4, "0.40 (flagged above 0.25)")],
)
def test_the_layout_shift_is_shown_with_enough_digits_to_be_over_the_limit(audit, cls, shown):
    audit.home()
    audit.psi = psi(mobile={"cls": cls})
    assert shown in only(audit.run(), "DESIGN_LAYOUT_SHIFT").evidence


def test_an_image_just_over_the_limit_is_never_shown_as_at_the_limit(audit):
    audit.home()
    audit.psi = psi(mobile={"images": ((HOME + "a.jpg", 500 * 1024 + 1),)})
    assert "a.jpg (501 KB)" in only(audit.run(), "DESIGN_HEAVY_IMAGES").evidence


def test_the_largest_size_wins_for_an_image_listed_twice(audit):
    for sizes in ((100, 600), (600, 100)):
        audit.home()
        audit.psi = psi(mobile={"images": ((HOME + "a.jpg", sizes[0] * 1024), (HOME + "a.jpg", sizes[1] * 1024))})
        found = only(audit.run(), "DESIGN_HEAVY_IMAGES")
        assert "a.jpg (600 KB)" in found.evidence and found.evidence.startswith("1 image(s)")


# --- shortened addresses never end inside a %XX escape ---------------------------

ESCAPED = "https://acme.ae/b%C3%BCcher/%D9%85%D8%B1%D8%AD%D8%A8%D8%A7/%E4%B8%AD%E6%96%87/photo%20one.jpg"


@pytest.mark.parametrize("limit", range(1, len(ESCAPED)))
def test_a_cut_address_never_ends_inside_an_escape_or_a_letter(limit):
    shown = seo_audit._short(ESCAPED, limit)
    body = shown[:-1] if shown.endswith("\u2026") else shown
    assert not re.search(r"%[0-9A-Fa-f]?$", body), shown
    run = re.search(r"(?:%[0-9A-Fa-f]{2})+$", body)
    if run:  # what is left of an escaped letter decodes whole
        bytes.fromhex(run.group(0).replace("%", "")).decode("utf-8")
    assert ESCAPED.startswith(body)


def test_an_address_that_fits_is_left_alone_and_a_plain_cut_is_unchanged():
    assert seo_audit._short(ESCAPED, 500) == ESCAPED
    assert seo_audit._short("https://acme.ae/abcdefghij", 12) == "https://acme\u2026"
    assert seo_audit._short("100% sure about this", 5) == "100%\u2026"  # a bare % is not an escape


def test_an_escape_cut_in_the_middle_is_cut_earlier():
    url = "https://a.test/x%C3%BCy"
    assert seo_audit._short(url, len("https://a.test/x%C")) == "https://a.test/x\u2026"
    assert seo_audit._short(url, len("https://a.test/x%C3")) == "https://a.test/x\u2026"  # half a letter
    assert seo_audit._short(url, len("https://a.test/x%C3%BC")) == "https://a.test/x%C3%BC\u2026"


# --- the audit id in a file path ---------------------------------------------------

@pytest.mark.parametrize("bad", ["../x", "..", "a/b", "a\\b", "", "x" * 65, "a.b", "a b", "/abs", "C:\\x",
                                 "ok/../../x", "x\x00y", "ünï"])
def test_an_audit_id_that_could_leave_the_data_folder_is_refused(tmp_path, bad):
    with pytest.raises(ValueError):
        screenshot.safe_audit_id(bad)
    for call in (lambda: screenshot.screenshot_path(bad, "desktop", "jpg"),
                 lambda: screenshot.stage(tmp_path, bad, "desktop", picture("x")),
                 lambda: screenshot.remove_screenshots(tmp_path, bad, "desktop")):
        with pytest.raises(ValueError):
            call()
    assert not list(tmp_path.rglob("*.jpg*"))


@pytest.mark.parametrize("good", [str(uuid.uuid4()), "abc", "A_b-9"])
def test_ordinary_audit_ids_are_fine(good):
    assert screenshot.safe_audit_id(good) == good


@pytest.mark.parametrize("device, extension", [("../mobile", "jpg"), ("mobile", "exe"), ("mobile", "../x")])
def test_the_device_and_image_type_in_a_path_are_checked_too(device, extension):
    with pytest.raises(ValueError):
        screenshot.screenshot_path("abc", device, extension)


def test_an_audit_with_an_unsafe_id_never_writes_a_file(audit, tmp_path):
    evil = "../../escape"
    audit.sql(
        "INSERT INTO audits (id, input_url, domain, final_url, region, created_at, updated_at)"
        " VALUES (?, 'acme.ae', 'acme.ae', ?, 'uae', ?, ?)", [evil, HOME, utc_now(), utc_now()],
    )
    audit.audit_id = evil
    with pytest.raises(ValueError, match="not safe"):
        audit.run()
    assert not [p for p in tmp_path.rglob("*") if p.suffix == ".jpg"]
    assert not (tmp_path / "escape").exists() and not (tmp_path.parent / "escape").exists()


# --- gaps the reviewer listed ----------------------------------------------------


@pytest.mark.parametrize("footer, fires", [("© 2027 Acme", False), ("© 2028 Acme", False), ("© 2099 Acme", False)])
def test_a_copyright_year_in_the_future_is_never_old(audit, footer, fires):
    audit.home(html(footer_text=footer))
    assert ("DESIGN_OLD_COPYRIGHT" in codes(audit.run())) is fires


def test_a_future_year_does_not_hide_an_old_one(audit):
    audit.home(html(footer_text="© 2099 Acme · © 2010 Acme Dental"))
    assert "DESIGN_OLD_COPYRIGHT" in codes(audit.run())


def test_a_failed_audit_update_keeps_everything_as_it_was(audit):
    audit.home(html(viewport=False))
    audit.psi = psi(mobile={"performance": 20})
    audit.run()
    before, row = audit.stored(), audit.row()
    audit.sql("CREATE TRIGGER refuse_update BEFORE UPDATE ON audits BEGIN SELECT RAISE(ABORT, 'no'); END")
    audit.psi = psi(mobile={"performance": 90})
    audit.home(html())
    with pytest.raises(sqlite3.Error):
        audit.run()
    assert audit.stored() == before  # the delete and the insert were undone with it
    assert audit.row() == row


def test_an_audit_that_vanishes_during_the_run_stores_nothing(audit):
    audit.home(html(viewport=False))

    class Deleting:
        def measure(self, url):
            audit.sql("PRAGMA foreign_keys = OFF")
            audit.sql("DELETE FROM audits WHERE id = ?", [audit.audit_id])
            return psi()

    with pytest.raises(sqlite3.Error, match="disappeared|FOREIGN KEY"):
        audit.run(psi=None, pagespeed=Deleting())
    assert audit.sql("SELECT * FROM findings") == []


@pytest.mark.parametrize("code", ["DESIGN_SLOW_MOBILE"])
def test_a_boolean_pagespeed_score_is_not_measured_through_the_client(audit, code):
    bad = {"lighthouseResult": {"categories": {"performance": {"score": True}}, "audits": {}}}
    client = PageSpeedClient("a-test-key", transport=httpx.MockTransport(lambda r: httpx.Response(200, json=bad)))
    audit.home()
    outcome = audit.run(psi=None, pagespeed=client)
    assert code in outcome.not_measured and outcome.findings == []
    assert audit.row()["pagespeed_mobile"] is None


# --- the optional singular texts are validated like the others --------------------


@pytest.mark.parametrize(
    "field, value, message",
    [("email_detail_one", "{count} link leads to {minutes} pages.", "email_detail_one uses {minutes}"),
     ("email_label_one", "Broken {oops link", "email_label_one has a stray brace"),
     ("email_label_one", "Link", "the label must be"),
     ("email_label_one", "Broken: link", "colon"),
     ("email_detail_one", "{count} link leads to a page that is missing and has been for a very long time.",
      "the detail must be")],
)
def test_singular_texts_get_the_same_validation(tmp_path, field, value, message):
    base = {"email_label": "Broken links found", "email_detail": "{count} links lead to missing pages."}
    base[field] = value
    path = tmp_path / "finding_texts.yaml"
    body = "".join(f"    {k}: '{v}'\n" for k, v in base.items())
    path.write_text(f"findings:\n  DESIGN_BROKEN_LINKS:\n{body}", encoding="utf-8")
    with pytest.raises(ConfigError, match=re.escape(message)):
        load_finding_texts(path)


def test_the_singular_text_is_used_only_for_exactly_one():
    texts = load_finding_texts()
    for code in ("DESIGN_BROKEN_LINKS", "DESIGN_BROKEN_IMAGES", "DESIGN_MIXED_CONTENT", "DESIGN_HEAVY_IMAGES"):
        assert texts[code].email_detail_one and "{count}" in texts[code].email_detail_one
    assert seo_audit._render(texts, "DESIGN_BROKEN_LINKS", {"count": 0})[0] == "Broken links found"
    assert seo_audit._render(texts, "DESIGN_BROKEN_LINKS", {"count": 1})[0] == "Broken link found"
    assert seo_audit._render(texts, "DESIGN_BROKEN_LINKS", {"count": 2})[0] == "Broken links found"
