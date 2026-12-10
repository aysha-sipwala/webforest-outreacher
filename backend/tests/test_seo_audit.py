"""Ticket B2: the SEO audit. Saved HTML only; nothing here opens a connection."""

import itertools
import re
import sqlite3
import uuid
from contextlib import closing
from pathlib import Path

import pytest

from app.config import (
    FINDING_SEVERITIES,
    FINDING_TEXT_FIELDS,
    SEO_SEVERITIES,
    ConfigError,
    Settings,
    load_finding_texts,
    load_regions,
)
from app.db import connect, run_migrations, utc_now
from app.services import seo_audit
from app.services.fetcher import FetchError
from app.services.page_parser import parse_page
from app.services.seo_audit import psi_seo_finding, run_seo_audit
from crawl_support import Clock, FakeSite, no_network, page, redirect  # noqa: F401

pytestmark = pytest.mark.usefixtures("no_network")

HOME = "https://acme.ae/"
REGIONS = load_regions()
SAVED = Path(__file__).parent / "fixtures" / "seo"

PSI = "SEO_PSI_SEO_SCORE"
OWNED = [code for code in SEO_SEVERITIES if code != PSI]


def saved(name):
    return (SAVED / name).read_text(encoding="utf-8")


_numbers = itertools.count(1)
_UNIQUE = object()


def html(
    title=_UNIQUE,
    *,
    description="A short description of the page.",
    h1=("Welcome",),
    canonical=True,
    og=("title", "image"),
    schema=True,
    keywords=None,
    robots=None,
    googlebot=None,
    images="",
    lang="en",
    words=300,
    head="",
):
    """A page that has nothing to report, unless an argument says otherwise.

    Without a `title`, every page gets its own, as real pages do.
    """
    if title is _UNIQUE:
        title = f"A perfectly good page title {next(_numbers)}"
    parts = ['<!doctype html>', f'<html lang="{lang}">', "<head>", '<meta charset="utf-8">']
    if title is not None:
        parts.append(f"<title>{title}</title>")
    if description is not None:
        parts.append(f'<meta name="description" content="{description}">')
    if canonical:
        parts.append('<link rel="canonical" href="https://acme.ae/">')
    for name in og:
        parts.append(f'<meta property="og:{name}" content="https://acme.ae/{name}">')
    if schema:
        parts.append('<script type="application/ld+json">{"@type": "Organization"}</script>')
    if keywords is not None:
        parts.append(f'<meta name="keywords" content="{keywords}">')
    if robots is not None:
        parts.append(f'<meta name="robots" content="{robots}">')
    if googlebot is not None:
        parts.append(f'<meta name="googlebot" content="{googlebot}">')
    parts += [head, "</head>", "<body>"]
    parts += [f"<h1>{text}</h1>" for text in h1]
    parts.append(images)
    spoken = sum(len(text.split()) for text in h1)
    parts.append("<p>" + " ".join(f"word{i}" for i in range(max(0, words - spoken))) + "</p>")
    parts += ["</body>", "</html>"]
    return "\n".join(parts)


def imgs(with_alt=0, without_alt=0, extra=""):
    return (
        "".join(f'<img src="/a{i}.jpg" alt="A photo {i}">' for i in range(with_alt))
        + "".join(f'<img src="/n{i}.jpg">' for i in range(without_alt))
        + extra
    )


def text_file(text, status=200):
    return page(text, status, "text/plain")


ROBOTS_OK = text_file("User-agent: *\nAllow: /\n")
SITEMAP_OK = text_file('<?xml version="1.0"?><urlset></urlset>')


class Audit:
    """One audit in a temporary database, with stored pages and a fake website."""

    def __init__(self, tmp_path):
        self.data_dir = tmp_path / "data"
        self.db_path = self.data_dir / "app.db"
        run_migrations(self.db_path)
        self.clock = Clock()
        self.audit_id = str(uuid.uuid4())
        self.routes = {HOME + "robots.txt": ROBOTS_OK, HOME + "sitemap.xml": SITEMAP_OK}
        self.site = FakeSite(self.routes, self.clock)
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

    def add(self, url, text=None, *, via="httpx", blocked=False, fetch_error=None,
            measured=True, db_title=None):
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
            " VALUES (?, ?, ?, 200, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
            [page_id, self.audit_id, url,
             db_title or (facts.title if facts else None),
             facts.meta_description if facts else None,
             facts.h1_count if shown else None, facts.word_count if shown else None,
             via, int(blocked), path, utc_now(), fetch_error],
        )
        return path

    def home(self, text, **kwargs):
        return self.add(HOME, text, **kwargs)

    def run(self, region="uae", http="site", **settings):
        settings.setdefault("app_name", "TestApp")
        return run_seo_audit(
            self.audit_id,
            REGIONS[region],
            Settings(_env_file=None, **settings),
            http=self.site if http == "site" else http,
            db_path=self.db_path,
            data_dir=self.data_dir,
            clock=self.clock,
            sleep=self.clock.sleep,
        )

    def stored(self):
        return self.sql("SELECT * FROM findings WHERE audit_id = ? ORDER BY code", [self.audit_id])


@pytest.fixture
def audit(tmp_path):
    return Audit(tmp_path)


def codes(result):
    return [f.code for f in result.findings]


def only(result, code):
    [found] = [f for f in result.findings if f.code == code]
    return found


# --- the page builder itself ------------------------------------------------


def test_the_baseline_page_has_nothing_to_report(audit):
    audit.home(html())
    result = audit.run()

    assert result.findings == []
    assert result.failed_checks == []
    assert result.not_measured == {}
    assert result.pages_checked == [HOME]
    assert audit.stored() == []


def test_the_saved_clean_page_has_nothing_to_report(audit):
    audit.home(saved("clean.html"))
    assert audit.run().findings == []


@pytest.mark.parametrize("words", [1, 249, 250, 251])
def test_the_builder_makes_exactly_the_requested_word_count(words):
    assert parse_page(html(words=words), HOME).word_count == words


# --- every check: fires, with evidence and texts ----------------------------


def _no_sitemap(audit):
    del audit.routes[HOME + "sitemap.xml"]


def _no_robots(audit):
    del audit.routes[HOME + "robots.txt"]


def _twin(audit):
    audit.home(html("Same Title For Two Pages"))
    audit.add(HOME + "services", html("Same Title For Two Pages"))


# code -> (what to store or change, what the evidence must say)
FIRES = {
    "SEO_MISSING_TITLE": (lambda a: a.home(html(None)), f"{HOME} has no <title> tag"),
    "SEO_BAD_TITLE_LENGTH": (lambda a: a.home(html("Dentist")), '"Dentist" on'),
    "SEO_DUPLICATE_TITLES": (_twin, '2 pages share the title "Same Title For Two Pages"'),
    "SEO_MISSING_META_DESC": (lambda a: a.home(html(description=None)), "No <meta"),
    "SEO_NO_H1": (lambda a: a.home(html(h1=())), "No <h1> heading"),
    "SEO_MULTIPLE_H1": (
        lambda a: a.home(html(h1=("First heading", "Second heading"))),
        '2 <h1> headings on https://acme.ae/: "First heading", "Second heading"',
    ),
    "SEO_MISSING_ALT": (
        lambda a: a.home(html(images=imgs(with_alt=6, without_alt=4))),
        "4 of 10 images (40%) have no alt text",
    ),
    "SEO_NO_SITEMAP": (_no_sitemap, "https://acme.ae/sitemap.xml returned HTTP 404"),
    "SEO_NO_ROBOTS": (_no_robots, "https://acme.ae/robots.txt returned HTTP 404"),
    "SEO_NOINDEX_HOMEPAGE": (
        lambda a: a.home(html(robots="noindex, nofollow")),
        'content="noindex, nofollow"',
    ),
    "SEO_NO_CANONICAL": (lambda a: a.home(html(canonical=False)), '<link rel="canonical">'),
    "SEO_NO_SCHEMA": (lambda a: a.home(html(schema=False)), "No JSON-LD or schema.org markup"),
    "SEO_NO_OG_TAGS": (lambda a: a.home(html(og=())), "No og:title and og:image meta tag"),
    "SEO_THIN_CONTENT": (
        lambda a: a.home(html(words=100)), f"{HOME} has 100 visible words (fewer than 250)"
    ),
    "SEO_META_KEYWORDS_STUFFED": (
        lambda a: a.home(html(keywords=", ".join(f"term{i}" for i in range(12)))),
        "lists 12 terms (starting term0, term1, term2)",
    ),
    "SEO_TITLE_TOO_BROAD": (
        lambda a: a.home(html("Implants, Botox | Laser & Skin")),
        'Homepage title "Implants, Botox | Laser & Skin" has 3 separators',
    ),
}


def test_every_check_of_section_11_has_a_test_here():
    assert sorted(FIRES) == sorted(OWNED)
    assert sorted(seo_audit.CHECKS) == sorted(OWNED)


@pytest.mark.parametrize("code", OWNED)
def test_each_check_fires_alone_with_evidence_and_texts(audit, code):
    setup, expected_evidence = FIRES[code]
    setup(audit)
    result = audit.run()

    assert codes(result) == [code]  # and none of the other 15 checks
    found = result.findings[0]
    assert expected_evidence in found.evidence
    assert found.page_url in found.evidence  # Section 3: the page, and what was measured
    assert found.severity == SEO_SEVERITIES[code]
    assert 2 <= len(found.email_label.split()) <= 6
    assert ":" not in found.email_label
    assert 1 <= len(found.email_detail.split()) <= 15
    assert found.email_detail.endswith(".")
    assert "{" not in found.email_label + found.email_detail
    # Stored as asked: the category, and every column of the finding.
    [row] = audit.stored()
    assert (row["category"], row["code"], row["severity"], row["page_url"]) == (
        "seo", code, found.severity, found.page_url
    )
    assert (row["evidence"], row["email_label"], row["email_detail"]) == (
        found.evidence, found.email_label, found.email_detail
    )


def test_the_texts_use_the_real_values(audit):
    audit.home(html("Dentist"))
    found = audit.run().findings[0]
    assert found.evidence == (
        'Title "Dentist" on https://acme.ae/ is 7 characters long (recommended 15-65)'
    )
    assert found.email_label == "Page title length"
    assert found.email_detail == "Homepage title is 7 characters; 15-65 displays best in search."


def test_the_severities_are_those_of_the_spec():
    assert SEO_SEVERITIES == {
        "SEO_MISSING_TITLE": "high", "SEO_BAD_TITLE_LENGTH": "low",
        "SEO_DUPLICATE_TITLES": "medium", "SEO_MISSING_META_DESC": "medium",
        "SEO_NO_H1": "medium", "SEO_MULTIPLE_H1": "low", "SEO_MISSING_ALT": "medium",
        "SEO_NO_SITEMAP": "medium", "SEO_NO_ROBOTS": "low", "SEO_NOINDEX_HOMEPAGE": "high",
        "SEO_NO_CANONICAL": "low", "SEO_NO_SCHEMA": "medium", "SEO_NO_OG_TAGS": "low",
        "SEO_THIN_CONTENT": "medium", "SEO_META_KEYWORDS_STUFFED": "low",
        "SEO_TITLE_TOO_BROAD": "medium", "SEO_PSI_SEO_SCORE": "medium",
    }


# --- titles ----------------------------------------------------------------


def test_a_missing_title_tag_and_an_empty_one_are_both_reported(audit):
    audit.home(html("   "))
    found = audit.run().findings[0]
    assert (found.code, found.severity) == ("SEO_MISSING_TITLE", "high")
    assert found.evidence == f"{HOME} has an empty <title> tag"
    assert found.email_detail == "Homepage has no title tag; a clear one helps search listings."


def test_a_key_page_without_a_title_is_reported_with_its_own_address(audit):
    audit.home(html())
    audit.add(HOME + "about-us", html(None))
    found = audit.run().findings[0]
    assert (found.code, found.page_url) == ("SEO_MISSING_TITLE", HOME + "about-us")
    assert found.email_detail.startswith("Page /about-us has no title tag")


def test_a_page_that_is_not_a_key_page_may_lack_a_title(audit):
    audit.home(html())
    audit.add(HOME + "blog/some-post", html(None))
    assert audit.run().findings == []


def test_the_homepage_comes_first_when_several_pages_lack_a_title(audit):
    audit.add(HOME + "contact", html(None))
    audit.add(HOME + "about", html(None))
    audit.home(html(None))
    found = audit.run().findings[0]
    assert found.page_url == HOME
    assert f"; also on 2 other page(s): {HOME}contact, {HOME}about" in found.evidence


@pytest.mark.parametrize(
    "length, fires", [(14, True), (15, False), (16, False), (64, False), (65, False), (66, True)]
)
def test_title_length_boundaries(audit, length, fires):
    audit.home(html("x" * length))
    result = audit.run()
    assert (codes(result) == ["SEO_BAD_TITLE_LENGTH"]) is fires
    if fires:
        assert f"is {length} characters long" in result.findings[0].evidence


def test_title_length_counts_characters_not_bytes(audit):
    audit.home(html("ü" * 15))  # 15 characters, 30 bytes
    assert audit.run().findings == []


def test_a_long_title_is_shortened_in_the_evidence_but_not_its_length(audit):
    audit.home(html("word " * 100))
    found = audit.run().findings[0]
    assert "is 499 characters long" in found.evidence
    assert "\u2026" in found.evidence
    assert len(found.evidence) < 250


def test_a_missing_title_is_not_also_a_length_problem(audit):
    audit.home(html(None))
    assert codes(audit.run()) == ["SEO_MISSING_TITLE"]


def test_the_title_length_is_taken_from_the_first_page_that_is_wrong(audit):
    audit.home(html())
    audit.add(HOME + "about", html("Hi"))
    found = audit.run().findings[0]
    assert found.page_url == HOME + "about"
    assert found.email_detail == "Page /about title is 2 characters; 15-65 displays best in search."


def test_duplicate_titles_name_every_page(audit):
    audit.home(html("Dental Clinic in Dubai"))
    audit.add(HOME + "services", html("Dental Clinic in Dubai"))
    audit.add(HOME + "blog/x", html("DENTAL CLINIC IN DUBAI"))  # the case doesn't matter
    audit.add(HOME + "blog/y", html("A different title for this page"))
    found = audit.run().findings[0]
    assert found.code == "SEO_DUPLICATE_TITLES"
    assert found.page_url == HOME
    assert found.evidence == (
        f'3 pages share the title "Dental Clinic in Dubai": {HOME}, {HOME}services, {HOME}blog/x'
    )
    assert found.email_detail == "3 pages share one title; unique titles help each rank."


def test_distinct_titles_and_a_single_page_are_not_duplicates(audit):
    audit.home(html("Dental Clinic in Dubai"))
    assert audit.run().findings == []
    audit.add(HOME + "services", html("Dental Services in Dubai"))
    assert audit.run().findings == []


def test_pages_without_titles_do_not_count_as_sharing_one(audit):
    audit.home(html(None))
    audit.add(HOME + "blog/x", html(None))
    assert "SEO_DUPLICATE_TITLES" not in codes(audit.run())


def test_the_biggest_group_of_repeated_titles_is_reported(audit):
    audit.home(html("Alpha page title here"))
    audit.add(HOME + "a", html("Alpha page title here"))
    audit.add(HOME + "b", html("Beta page title here"))
    audit.add(HOME + "c", html("Beta page title here"))
    audit.add(HOME + "d", html("Beta page title here"))
    found = audit.run().findings[0]
    assert found.evidence.startswith('3 pages share the title "Beta page title here"')
    assert found.evidence.endswith("; 1 other title(s) are also repeated")


# --- homepage tags -----------------------------------------------------------


def test_meta_description_missing_or_empty_fires_and_present_does_not(audit):
    for description, fires in [(None, True), ("", True), ("   ", True), ("Some text.", False)]:
        audit.sql("DELETE FROM pages")
        audit.home(html(description=description))
        assert (codes(audit.run()) == ["SEO_MISSING_META_DESC"]) is fires, description


def test_meta_description_is_found_whatever_the_case_of_its_name(audit):
    audit.home(html(description=None, head='<META NAME="Description" CONTENT="Hello there">'))
    assert audit.run().findings == []


@pytest.mark.parametrize(
    "headings, expected",
    [((), ["SEO_NO_H1"]), (("One",), []), (("One", "Two"), ["SEO_MULTIPLE_H1"]),
     (("One", "Two", "Three"), ["SEO_MULTIPLE_H1"])],
)
def test_h1_counts(audit, headings, expected):
    audit.home(html(h1=headings))
    assert codes(audit.run()) == expected


def test_an_empty_h1_next_to_a_real_one_is_not_a_second_heading(audit):
    audit.home(html(h1=("", "The real one")))
    assert audit.run().findings == []


NO_TEXT_H1 = {
    "empty": "",
    "blanks": "  ",
    "svg only": '<svg viewBox="0 0 10 10"><path d="M0 0h10v10z"/></svg>',
    "svg with a title": '<svg><title>Acme</title><path d="M0 0h10"/></svg>',
    "logo without alt": '<img src="/logo.png">',
    "logo with blank alt": '<img src="/logo.png" alt="  ">',
    "empty link": '<a href="/"></a>',
}


@pytest.mark.parametrize("heading", NO_TEXT_H1.values(), ids=NO_TEXT_H1)
def test_an_h1_without_readable_text_is_not_reported_as_a_missing_h1(audit, heading):
    # Photos with alt text keep a bare logo (1 of 4 images) under the alt-text limit.
    audit.home(html(h1=(heading,), images=imgs(with_alt=3)))
    result = audit.run()
    assert result.findings == []  # neither "No H1" nor "several H1"
    assert result.failed_checks == []
    assert "1 <h1> tag(s) with no readable text" in result.not_measured["SEO_NO_H1"]
    assert audit.stored() == []


def test_several_h1_tags_without_text_are_not_several_headings(audit):
    audit.home(html(h1=("", '<img src="/logo.png">', "<svg></svg>"), images=imgs(with_alt=3)))
    result = audit.run()
    assert result.findings == []
    assert "3 <h1> tag(s) with no readable text" in result.not_measured["SEO_NO_H1"]


def test_a_page_with_no_h1_at_all_is_still_reported(audit):
    audit.home(html(h1=(), images="<h2>Only a subheading</h2>"))
    result = audit.run()
    assert codes(result) == ["SEO_NO_H1"]
    assert "SEO_NO_H1" not in result.not_measured


def test_an_h1_without_text_on_another_page_does_not_matter(audit):
    audit.home(html(h1=()))
    audit.add(HOME + "about", html(h1=("",)))
    assert codes(audit.run()) == ["SEO_NO_H1"]  # only the homepage is judged


def test_an_h1_inside_noscript_does_not_count(audit):
    audit.home(html(h1=(), images="<noscript><h1>Only without scripts</h1></noscript>"))
    assert codes(audit.run()) == ["SEO_NO_H1"]


def test_an_h1_made_of_a_logo_with_alt_text_counts(audit):
    audit.home(html(h1=(), images='<h1><img src="/logo.png" alt="Acme Dental"></h1>'))
    assert audit.run().findings == []


def test_many_h1_evidence_lists_the_first_three(audit):
    audit.home(html(h1=("A1", "B2", "C3", "D4", "E5")))
    found = audit.run().findings[0]
    assert found.evidence == '5 <h1> headings on https://acme.ae/: "A1", "B2", "C3" and 2 more'
    assert found.email_detail == "Homepage has 5 H1 headings; a single clear one sharpens its topic."


@pytest.mark.parametrize(
    "robots, googlebot, fires",
    [("noindex", None, True), ("NOINDEX,follow", None, True), ("nofollow, noindex", None, True),
     ("none", None, True), (None, "noindex", True), ("index, follow", None, False),
     ("max-image-preview:large", None, False), ("noindexed", None, False), (None, None, False)],
)
def test_noindex_detection(audit, robots, googlebot, fires):
    audit.home(html(robots=robots, googlebot=googlebot))
    result = audit.run()
    assert (codes(result) == ["SEO_NOINDEX_HOMEPAGE"]) is fires
    if fires:
        assert result.findings[0].severity == "high"
        assert result.findings[0].email_label == "Homepage hidden from Google"


def test_noindex_on_another_page_is_not_a_homepage_finding(audit):
    audit.home(html())
    audit.add(HOME + "thank-you", html(robots="noindex"))
    assert audit.run().findings == []


def test_canonical_found_missing_or_empty(audit):
    audit.home(html(canonical=False, head='<link rel="Canonical" href="https://acme.ae/">'))
    assert audit.run().findings == []
    audit.sql("DELETE FROM pages")
    audit.home(html(canonical=False, head='<link rel="canonical" href=" ">'))
    assert codes(audit.run()) == ["SEO_NO_CANONICAL"]
    audit.sql("DELETE FROM pages")
    audit.home(html(canonical=False, head='<link rel="stylesheet" href="/canonical.css">'))
    assert codes(audit.run()) == ["SEO_NO_CANONICAL"]


@pytest.mark.parametrize(
    "markup, fires",
    [("", True),
     ('<script type="application/ld+json">   </script>', True),  # nothing in it
     ('<script type="application/ld+json">{"@type": "LocalBusiness"}</script>', False),
     ('<div itemscope itemtype="https://schema.org/LocalBusiness"></div>', False),
     ('<div vocab="https://schema.org/" typeof="Organization"></div>', False),
     ('<div itemscope itemtype="https://example.com/Thing"></div>', True),
     ('<script type="text/javascript">var schema = 1;</script>', True)],
)
def test_schema_markup_detection(audit, markup, fires):
    audit.home(html(schema=False, head=markup))
    assert (codes(audit.run()) == ["SEO_NO_SCHEMA"]) is fires


def test_schema_on_another_crawled_page_counts(audit):
    audit.home(html(schema=False))
    audit.add(HOME + "contact", html(schema=True))
    assert audit.run().findings == []


def test_schema_evidence_says_how_many_pages_were_read(audit):
    audit.home(html(schema=False))
    audit.add(HOME + "contact", html(schema=False))
    audit.add(HOME + "about", html(schema=False))
    found = audit.run().findings[0]
    assert found.evidence == (
        "No JSON-LD or schema.org markup on https://acme.ae/ or 2 other page(s) read"
    )


@pytest.mark.parametrize(
    "present, missing",
    [((), "title and image"), (("title",), "image"), (("image",), "title"),
     (("title", "image"), None)],
)
def test_open_graph_title_and_image(audit, present, missing):
    audit.home(html(og=present))
    result = audit.run()
    if missing is None:
        assert result.findings == []
    else:
        found = result.findings[0]
        assert found.code == "SEO_NO_OG_TAGS"
        assert found.email_detail == (
            f"No Open Graph {missing}; adding tags makes shared links look better."
        )


def test_open_graph_tags_written_with_name_instead_of_property_count(audit):
    audit.home(
        html(og=(), head='<meta name="og:title" content="Acme"><meta name="og:image" content="/i.png">')
    )
    assert audit.run().findings == []


def test_an_open_graph_tag_without_content_does_not_count(audit):
    audit.home(html(og=("title",), head='<meta property="og:image" content="">'))
    assert "image" in audit.run().findings[0].evidence


@pytest.mark.parametrize("words, fires", [(0, True), (249, True), (250, False), (251, False)])
def test_thin_content_boundaries(audit, words, fires):
    audit.home(html(words=words, h1=("Welcome",)) if words else html(words=0, h1=("Welcome",)))
    result = audit.run()
    # The h1 itself is a visible word, so the page always has at least one.
    shown = parse_page(html(words=words, h1=("Welcome",)), HOME).word_count
    assert (codes(result) == ["SEO_THIN_CONTENT"]) is fires
    if fires:
        assert f"has {shown} visible words" in result.findings[0].evidence


@pytest.mark.parametrize("terms, fires", [(1, False), (10, False), (11, True), (30, True)])
def test_meta_keywords_boundaries(audit, terms, fires):
    audit.home(html(keywords=", ".join(f"term{i}" for i in range(terms))))
    result = audit.run()
    assert (codes(result) == ["SEO_META_KEYWORDS_STUFFED"]) is fires
    if fires:
        assert result.findings[0].email_detail == (
            f"Meta keywords lists {terms} terms; Google ignores it, so content matters more."
        )


def test_keywords_separated_by_semicolons_and_blanks_are_counted_properly(audit):
    audit.home(html(keywords="a;b;c;d;e;f;g;h;i;j;;; ,"))  # ten terms and some empty ones
    assert audit.run().findings == []
    audit.sql("DELETE FROM pages")
    audit.home(html(keywords="a;b;c;d;e;f;g;h;i;j;k"))
    assert codes(audit.run()) == ["SEO_META_KEYWORDS_STUFFED"]


@pytest.mark.parametrize(
    "title, separators",
    [("Dental Clinic", 0),
     ("Dental Clinic | Dubai", 1),
     ("Implants, Botox | Laser", 2),
     ("Implants, Botox | Laser & Skin", 3),
     ("Implants, Botox | Laser & Skin - Dubai", 4),
     ("Implants \u2013 Botox \u2014 Laser Clinic", 2),  # en and em dash, with spaces
     ("The e-commerce well-known state-of-the-art shop", 0),  # hyphens inside words
     ("Over 1,000 happy patients in Dubai", 0),  # a comma inside a number
     ("Room 5, Floor 3, Block 2, Dubai", 3),  # a comma next to a number is still a comma
     ("Implants,Botox,Laser,Skin Clinic", 3)],
)
def test_title_separators_are_counted(audit, title, separators):
    audit.home(html(title))
    result = audit.run()
    broad = [f for f in result.findings if f.code == "SEO_TITLE_TOO_BROAD"]
    assert bool(broad) is (separators >= 3)
    if broad:
        assert f"has {separators} separators" in broad[0].evidence
        assert f"{separators + 1} or more topics" in broad[0].evidence


def test_title_too_broad_is_only_about_the_homepage(audit):
    audit.home(html())
    audit.add(HOME + "about", html("Implants, Botox | Laser & Skin"))
    assert audit.run().findings == []


# --- images ----------------------------------------------------------------


@pytest.mark.parametrize(
    "with_alt, without_alt, fires",
    [(0, 0, False), (10, 0, False), (7, 3, False), (6, 4, True), (0, 1, True), (1, 1, True),
     (70, 30, False), (69, 31, True)],  # 30% is fine, 31% is not
)
def test_alt_text_boundaries(audit, with_alt, without_alt, fires):
    audit.home(html(images=imgs(with_alt, without_alt)))
    result = audit.run()
    assert (codes(result) == ["SEO_MISSING_ALT"]) is fires
    if fires:
        total = with_alt + without_alt
        assert f"{without_alt} of {total} images" in result.findings[0].evidence


def test_a_blank_alt_counts_as_no_alt_text(audit):
    audit.home(html(images='<img src="/a.jpg" alt=""><img src="/b.jpg" alt="  ">'))
    assert codes(audit.run()) == ["SEO_MISSING_ALT"]


def test_decorative_pixel_and_placeholder_images_are_not_counted(audit):
    ignored = (
        '<img src="/a.jpg" role="presentation">'
        '<img src="/b.jpg" aria-hidden="true">'
        '<img src="/pixel.gif" width="1" height="1">'
        '<img class="placeholder">'
        '<noscript><img src="/fallback.jpg"></noscript>'
    )
    audit.home(html(images=imgs(with_alt=2, extra=ignored)))
    assert audit.run().findings == []


def test_lazy_loaded_images_are_counted(audit):
    audit.home(html(images='<img data-src="/a.jpg"><img data-src="/b.jpg">'))
    assert codes(audit.run()) == ["SEO_MISSING_ALT"]


def test_alt_text_is_judged_across_all_the_pages_read(audit):
    audit.home(html(images=imgs(with_alt=5)))
    audit.add(HOME + "gallery", html(images=imgs(without_alt=4)))
    found = audit.run().findings[0]
    assert found.page_url == HOME + "gallery"  # where most are missing
    assert found.evidence == (
        "4 of 9 images (44%) have no alt text, across 2 page(s); "
        f"most on {HOME}gallery (4 of 4)"
    )
    assert found.email_detail == "44% of images lack alt text; adding it helps image search."


@pytest.mark.parametrize("via, measured", [("tinyfish", True), ("httpx", False)])
def test_images_on_unmeasured_pages_do_not_count_towards_alt_text(audit, via, measured):
    audit.home(html(images=imgs(with_alt=7, without_alt=3)))  # 3 of 10: fine
    audit.add(HOME + "gallery", html(images=imgs(without_alt=50)), via=via, measured=measured)
    assert audit.run().findings == []
    # And when the measured pages are over the limit, the numbers leave the other page out.
    audit.sql("DELETE FROM pages")
    audit.home(html(images=imgs(with_alt=6, without_alt=4)))
    audit.add(HOME + "gallery", html(images=imgs(with_alt=50)), via=via, measured=measured)
    found = only(audit.run(), "SEO_MISSING_ALT")
    assert found.evidence == (
        f"4 of 10 images (40%) have no alt text, across 1 page(s); most on {HOME} (4 of 10)"
    )


def test_alt_text_is_not_judged_when_no_page_was_read_in_full(audit):
    audit.home(html(images=imgs(without_alt=5)), via="tinyfish")
    result = audit.run()
    assert "SEO_MISSING_ALT" not in codes(result)
    assert "SEO_MISSING_ALT" in result.not_measured


def test_alt_text_exactly_at_the_limit_across_pages_is_fine(audit):
    audit.home(html(images=imgs(with_alt=4, without_alt=1)))
    audit.add(HOME + "gallery", html(images=imgs(with_alt=3, without_alt=2)))  # 3 of 10: 30%
    assert audit.run().findings == []
    audit.add(HOME + "team", html(images=imgs(with_alt=0, without_alt=1)))  # 4 of 11: over
    assert codes(audit.run()) == ["SEO_MISSING_ALT"]


# --- robots.txt and sitemap --------------------------------------------------


def test_robots_and_sitemap_present_means_no_finding(audit):
    audit.home(html())
    result = audit.run()
    assert result.findings == []
    assert audit.site.urls == [HOME + "robots.txt", HOME + "sitemap.xml"]


@pytest.mark.parametrize("status", [404, 410])
def test_a_missing_robots_file_is_reported(audit, status):
    audit.home(html())
    audit.routes[HOME + "robots.txt"] = text_file("gone", status)
    result = audit.run()
    assert codes(result) == ["SEO_NO_ROBOTS"]
    assert result.findings[0].evidence == f"{HOME}robots.txt returned HTTP {status}"
    assert result.findings[0].page_url == HOME + "robots.txt"
    assert result.findings[0].email_detail == (
        "No robots.txt was found; adding one guides search engine crawlers."
    )


@pytest.mark.parametrize("status", [401, 403, 429, 500, 503])
def test_a_robots_file_that_cannot_be_read_is_not_reported_as_missing(audit, status):
    audit.home(html())
    audit.routes[HOME + "robots.txt"] = text_file("no", status)
    result = audit.run()
    assert result.findings == []
    assert f"HTTP {status}" in result.not_measured["SEO_NO_ROBOTS"]


@pytest.mark.parametrize("status", [429, 500, 502, 503, 504])
def test_a_robots_file_that_is_busy_or_broken_stops_the_sitemap_check(audit, status):
    audit.home(html())
    audit.routes[HOME + "robots.txt"] = text_file("try later", status)
    del audit.routes[HOME + "sitemap.xml"]  # a request for it would answer 404: "missing"
    result = audit.run()
    assert result.findings == []
    assert audit.site.urls == [HOME + "robots.txt"]  # no sitemap was requested
    assert f"robots.txt returned HTTP {status}, so its rules are unknown" in (
        result.not_measured["SEO_NO_SITEMAP"]
    )
    assert f"HTTP {status}" in result.not_measured["SEO_NO_ROBOTS"]


def test_a_failed_request_for_robots_is_not_reported_as_missing(audit):
    audit.home(html())
    audit.routes[HOME + "robots.txt"] = FetchError("timeout", "slow")
    result = audit.run()
    assert result.findings == []
    assert "timeout" in result.not_measured["SEO_NO_ROBOTS"]
    assert "SEO_NO_SITEMAP" in result.not_measured  # its rules are unknown, so stay out
    assert audit.site.urls == [HOME + "robots.txt"]


def test_a_missing_sitemap_is_reported(audit):
    audit.home(html())
    audit.routes[HOME + "sitemap.xml"] = text_file("gone", 404)
    result = audit.run()
    assert codes(result) == ["SEO_NO_SITEMAP"]
    assert result.findings[0].evidence == f"{HOME}sitemap.xml returned HTTP 404"
    assert result.findings[0].page_url == HOME + "sitemap.xml"
    assert result.findings[0].email_detail == (
        "No sitemap file was found; one helps Google discover every page."
    )


@pytest.mark.parametrize("status", [401, 403, 429, 500, 503])
def test_a_sitemap_that_cannot_be_read_is_not_reported_as_missing(audit, status):
    audit.home(html())
    audit.routes[HOME + "sitemap.xml"] = text_file("no", status)
    result = audit.run()
    assert result.findings == []
    assert f"HTTP {status}" in result.not_measured["SEO_NO_SITEMAP"]


def test_the_sitemap_named_in_robots_txt_is_the_one_that_is_checked(audit):
    audit.home(html())
    audit.routes[HOME + "robots.txt"] = text_file(f"User-agent: *\nSitemap: {HOME}my-map.xml\n")
    audit.routes[HOME + "my-map.xml"] = SITEMAP_OK
    result = audit.run()
    assert result.findings == []
    assert audit.site.urls == [HOME + "robots.txt", HOME + "my-map.xml"]  # no need for the rest


def test_a_missing_declared_sitemap_is_reported_with_every_address_tried(audit):
    audit.home(html())
    audit.routes[HOME + "robots.txt"] = text_file(f"User-agent: *\nSitemap: {HOME}my-map.xml\n")
    del audit.routes[HOME + "sitemap.xml"]
    result = audit.run()
    found = only(result, "SEO_NO_SITEMAP")
    assert found.page_url == HOME + "my-map.xml"
    assert found.evidence == (
        f"{HOME}my-map.xml returned HTTP 404; {HOME}sitemap.xml returned HTTP 404"
    )


def test_a_default_sitemap_makes_up_for_a_dead_declared_one(audit):
    audit.home(html())
    audit.routes[HOME + "robots.txt"] = text_file(f"User-agent: *\nSitemap: {HOME}old.xml\n")
    assert audit.run().findings == []  # old.xml is a 404, but /sitemap.xml is there
    del audit.routes[HOME + "sitemap.xml"]
    assert codes(audit.run()) == ["SEO_NO_SITEMAP"]


def test_a_sitemap_on_another_domain_is_never_requested(audit):
    audit.home(html())
    audit.routes[HOME + "robots.txt"] = text_file(
        "User-agent: *\nSitemap: https://cdn.other.com/sitemap.xml\nSitemap: https://www.facebook.com/s.xml\n"
    )
    result = audit.run()
    assert audit.site.urls == [HOME + "robots.txt", HOME + "sitemap.xml"]
    assert result.findings == []


def test_a_sitemap_robots_txt_disallows_is_not_requested_or_reported(audit):
    audit.home(html())
    audit.routes[HOME + "robots.txt"] = text_file("User-agent: *\nDisallow: /sitemap.xml\n")
    result = audit.run()
    assert audit.site.urls == [HOME + "robots.txt"]
    assert result.findings == []
    assert "does not allow" in result.not_measured["SEO_NO_SITEMAP"]


def test_a_relative_sitemap_address_is_resolved(audit):
    audit.home(html())
    audit.routes[HOME + "robots.txt"] = text_file("User-agent: *\nSitemap: /maps/all.xml\n")
    audit.routes[HOME + "maps/all.xml"] = SITEMAP_OK
    assert audit.run().findings == []
    assert audit.site.urls[-1] == HOME + "maps/all.xml"


def declare(audit, *sitemaps):
    audit.routes[HOME + "robots.txt"] = text_file(
        "User-agent: *\n" + "".join(f"Sitemap: {s}\n" for s in sitemaps)
    )


def sitemap_requests(audit):
    return [u for u in audit.site.urls if u != HOME + "robots.txt"]


def test_three_sitemap_files_are_looked_at_in_all_the_default_one_included(audit):
    audit.home(html())
    declare(audit, *(f"{HOME}map{i}.xml" for i in range(6)))
    del audit.routes[HOME + "sitemap.xml"]
    result = audit.run()
    assert sitemap_requests(audit) == [HOME + "map0.xml", HOME + "map1.xml", HOME + "sitemap.xml"]
    # Four named sitemaps were never looked at, and one of them may well exist.
    assert result.findings == []
    assert "map2.xml, which was not checked (only 3 sitemap files are looked at)" in (
        result.not_measured["SEO_NO_SITEMAP"]
    )
    assert "map5.xml" in result.not_measured["SEO_NO_SITEMAP"]


def test_two_declared_sitemaps_and_the_default_are_all_looked_at(audit):
    audit.home(html())
    declare(audit, f"{HOME}map0.xml", f"{HOME}map1.xml")
    del audit.routes[HOME + "sitemap.xml"]
    found = only(audit.run(), "SEO_NO_SITEMAP")  # every file named was looked at: really missing
    assert sitemap_requests(audit) == [HOME + "map0.xml", HOME + "map1.xml", HOME + "sitemap.xml"]
    assert found.evidence == (
        f"{HOME}map0.xml returned HTTP 404; {HOME}map1.xml returned HTTP 404; "
        f"{HOME}sitemap.xml returned HTTP 404"
    )


def test_the_default_sitemap_is_looked_at_even_when_three_are_named(audit):
    audit.home(html())
    declare(audit, *(f"{HOME}map{i}.xml" for i in range(3)))
    result = audit.run()  # /sitemap.xml exists
    assert sitemap_requests(audit) == [HOME + "map0.xml", HOME + "map1.xml", HOME + "sitemap.xml"]
    assert result.findings == []
    assert result.not_measured == {}  # found one, so the rest does not matter


def test_a_sitemap_named_in_robots_that_is_also_the_default_is_fetched_once(audit):
    audit.home(html())
    declare(audit, HOME + "sitemap.xml", HOME + "sitemap.xml")
    del audit.routes[HOME + "sitemap.xml"]
    found = only(audit.run(), "SEO_NO_SITEMAP")
    assert sitemap_requests(audit) == [HOME + "sitemap.xml"]
    assert found.evidence == f"{HOME}sitemap.xml returned HTTP 404"


# A sitemap that robots.txt names but we may not fetch might exist: no "missing" claim.
UNFETCHABLE = [
    "https://cdn.other.com/sitemap.xml",
    "https://d1234.cloudfront.net/acme/sitemap_index.xml",
    "https://www.facebook.com/sitemap.xml",
    "http://127.0.0.1/sitemap.xml",
    "https://evil-acme.ae/sitemap.xml",  # looks like the site, is not
    "https://acme.ae.evil.com/sitemap.xml",
    "https://acme.ae/wp-admin/sitemap.xml",  # a closed area of the site
]


@pytest.mark.parametrize("declared", UNFETCHABLE)
def test_an_unfetchable_declared_sitemap_makes_a_missing_default_not_measured(audit, declared):
    audit.home(html())
    declare(audit, declared)
    del audit.routes[HOME + "sitemap.xml"]  # a 404 here proves nothing about the declared one
    result = audit.run()
    assert result.findings == []
    assert audit.stored() == []
    assert declared in result.not_measured["SEO_NO_SITEMAP"]
    assert sitemap_requests(audit) == [HOME + "sitemap.xml"]  # the declared one was never asked


def test_a_cdn_hosted_sitemap_with_a_default_that_is_missing_gives_no_finding(audit):
    audit.home(html())
    declare(audit, "https://assets.example-cdn.net/acme/sitemap.xml")
    audit.routes[HOME + "sitemap.xml"] = text_file("Not found", 404)
    result = audit.run()
    assert result.findings == []
    assert result.not_measured["SEO_NO_SITEMAP"] == (
        "robots.txt names the sitemap https://assets.example-cdn.net/acme/sitemap.xml, "
        "which was not checked: it leads to another domain (assets.example-cdn.net)"
    )


def test_a_default_sitemap_that_exists_settles_it_whatever_robots_names(audit):
    audit.home(html())
    declare(audit, "https://cdn.other.com/sitemap.xml")
    result = audit.run()  # /sitemap.xml is there
    assert result.findings == []
    assert "SEO_NO_SITEMAP" not in result.not_measured


def test_one_dead_and_one_unfetchable_declared_sitemap_are_still_not_measured(audit):
    audit.home(html())
    declare(audit, f"{HOME}old.xml", "https://cdn.other.com/sitemap.xml")
    del audit.routes[HOME + "sitemap.xml"]
    result = audit.run()
    assert result.findings == []
    assert "cdn.other.com" in result.not_measured["SEO_NO_SITEMAP"]


def test_a_declared_sitemap_that_redirects_somewhere_we_never_go_is_not_measured(audit):
    audit.home(html())
    declare(audit, f"{HOME}map.xml")
    audit.routes[HOME + "map.xml"] = redirect("https://cdn.other.com/map.xml")
    del audit.routes[HOME + "sitemap.xml"]
    result = audit.run()
    assert result.findings == []
    assert "another domain" in result.not_measured["SEO_NO_SITEMAP"]
    assert "https://cdn.other.com/map.xml" not in audit.site.urls


def test_a_declared_sitemap_on_a_subdomain_of_the_site_is_looked_at(audit):
    audit.home(html())
    declare(audit, "https://cdn.acme.ae/sitemap.xml", "https://www.acme.ae/map.xml")
    audit.routes["https://cdn.acme.ae/sitemap.xml"] = text_file("Gone", 404)
    audit.routes["https://www.acme.ae/map.xml"] = text_file("Gone", 404)
    del audit.routes[HOME + "sitemap.xml"]
    found = only(audit.run(), "SEO_NO_SITEMAP")
    assert sitemap_requests(audit) == [
        "https://cdn.acme.ae/sitemap.xml", "https://www.acme.ae/map.xml", HOME + "sitemap.xml"
    ]
    assert found.page_url == "https://cdn.acme.ae/sitemap.xml"


@pytest.mark.parametrize(
    "status, finding, note",
    [(200, False, None), (206, False, None),  # content, so it exists
     (204, False, "HTTP 204"),  # "no content": not a sitemap, and not proof of a missing one
     (404, True, None), (410, True, None)],
)
def test_sitemap_statuses(audit, status, finding, note):
    audit.home(html())
    audit.routes[HOME + "sitemap.xml"] = text_file("" if status == 204 else "<urlset/>", status)
    result = audit.run()
    assert (codes(result) == ["SEO_NO_SITEMAP"]) is finding
    if note:
        assert note in result.not_measured["SEO_NO_SITEMAP"]
    else:
        assert "SEO_NO_SITEMAP" not in result.not_measured


def test_a_204_declared_sitemap_does_not_hide_a_real_default_one(audit):
    audit.home(html())
    declare(audit, f"{HOME}map.xml")
    audit.routes[HOME + "map.xml"] = text_file("", 204)
    assert audit.run().findings == []  # /sitemap.xml is there
    assert sitemap_requests(audit) == [HOME + "map.xml", HOME + "sitemap.xml"]


def test_a_206_declared_sitemap_ends_the_search(audit):
    audit.home(html())
    declare(audit, f"{HOME}map.xml")
    audit.routes[HOME + "map.xml"] = text_file("<urlset/>", 206)
    assert audit.run().findings == []
    assert sitemap_requests(audit) == [HOME + "map.xml"]


def test_robots_that_moved_within_the_site_is_followed(audit):
    audit.home(html())
    audit.routes[HOME + "robots.txt"] = redirect(HOME + "static/robots.txt")
    audit.routes[HOME + "static/robots.txt"] = ROBOTS_OK
    assert audit.run().findings == []


@pytest.mark.parametrize(
    "target",
    ["https://other-site.com/robots.txt", "https://www.facebook.com/robots.txt",
     "http://127.0.0.1/robots.txt", "https://acme.ae/wp-login.php"],
)
def test_robots_redirected_somewhere_we_never_go_is_not_followed(audit, target):
    audit.home(html())
    audit.routes[HOME + "robots.txt"] = redirect(target)
    result = audit.run()
    assert result.findings == []
    assert "SEO_NO_ROBOTS" in result.not_measured
    assert audit.site.urls == [HOME + "robots.txt"]  # the target was never requested


def test_a_redirect_loop_is_not_reported_as_missing(audit):
    audit.home(html())
    audit.routes[HOME + "robots.txt"] = redirect(HOME + "robots.txt")
    result = audit.run()
    assert "loop" in result.not_measured["SEO_NO_ROBOTS"]
    assert result.findings == []
    assert len(audit.site.urls) == 6  # the first request and five redirects, then it stops


def chain(audit, first, hops, end):
    """`first` redirects `hops` times, then `end` answers."""
    urls = [first] + [f"{HOME}hop{i}" for i in range(1, hops + 1)]
    for here, there in zip(urls, urls[1:]):
        audit.routes[here] = redirect(there)
    audit.routes[urls[-1]] = end


def test_five_redirects_are_followed_and_the_sixth_is_not(audit):
    audit.home(html())
    chain(audit, HOME + "robots.txt", 5, ROBOTS_OK)
    result = audit.run()
    assert result.findings == [] and result.not_measured == {}  # it got there

    audit.routes.clear()
    audit.routes[HOME + "sitemap.xml"] = SITEMAP_OK
    chain(audit, HOME + "robots.txt", 6, text_file("User-agent: *\n", 404))
    audit.site.log.clear()
    result = audit.run()
    assert result.findings == []  # a 404 at the end of a chain too long to follow proves nothing
    assert "more than 5 times" in result.not_measured["SEO_NO_ROBOTS"]
    assert "SEO_NO_SITEMAP" in result.not_measured  # no rules, so stay out
    assert len(audit.site.urls) == 6
    assert HOME + "hop6" not in audit.site.urls  # never requested


def test_a_sitemap_that_redirects_too_often_is_not_reported_as_missing(audit):
    audit.home(html())
    del audit.routes[HOME + "sitemap.xml"]
    chain(audit, HOME + "sitemap.xml", 6, text_file("Gone", 404))
    result = audit.run()
    assert result.findings == []
    assert "more than 5 times" in result.not_measured["SEO_NO_SITEMAP"]


def test_a_sitemap_that_redirects_five_times_is_found(audit):
    audit.home(html())
    chain(audit, HOME + "sitemap.xml", 5, SITEMAP_OK)
    result = audit.run()
    assert result.findings == [] and "SEO_NO_SITEMAP" not in result.not_measured


@pytest.mark.parametrize(
    "target",
    ["https://evil-acme.ae/robots.txt",  # ends in the site's name, but is another domain
     "https://acme.ae.evil.com/robots.txt",  # starts with it
     "https://notacme.ae/robots.txt",
     "https://acme.ae@evil.com/robots.txt",  # the host is evil.com
     "https://ACME.AE.evil.com/robots.txt"],
)
def test_a_redirect_to_a_lookalike_domain_is_refused(audit, target):
    audit.home(html())
    audit.routes[HOME + "robots.txt"] = redirect(target)
    result = audit.run()
    assert result.findings == []
    note = result.not_measured["SEO_NO_ROBOTS"]
    assert "another domain" in note or "unusable address" in note  # a login in the URL is refused
    assert audit.site.urls == [HOME + "robots.txt"]


@pytest.mark.parametrize(
    "target", ["https://www.acme.ae/robots.txt", "https://cdn.acme.ae/robots.txt"]
)
def test_a_redirect_to_the_sites_own_subdomain_is_followed(audit, target):
    audit.home(html())
    audit.routes[HOME + "robots.txt"] = redirect(target)
    audit.routes[target] = ROBOTS_OK
    result = audit.run()
    assert result.findings == []
    assert "SEO_NO_ROBOTS" not in result.not_measured
    assert target in audit.site.urls


def test_a_declared_sitemap_that_redirects_to_a_lookalike_is_not_followed(audit):
    audit.home(html())
    declare(audit, f"{HOME}map.xml")
    audit.routes[HOME + "map.xml"] = redirect("https://evil-acme.ae/map.xml")
    del audit.routes[HOME + "sitemap.xml"]
    result = audit.run()
    assert result.findings == []
    assert "another domain (evil-acme.ae)" in result.not_measured["SEO_NO_SITEMAP"]
    assert "https://evil-acme.ae/map.xml" not in audit.site.urls


def test_without_a_fetcher_the_two_file_checks_are_not_measured(audit):
    audit.home(html())
    result = audit.run(http=None)
    assert result.findings == []
    assert result.not_measured == {
        "SEO_NO_SITEMAP": "no fetcher was given",
        "SEO_NO_ROBOTS": "no fetcher was given",
    }


def test_requests_for_the_files_are_polite(audit):
    audit.home(html())
    audit.routes[HOME + "robots.txt"] = text_file(
        f"User-agent: *\nCrawl-delay: 4\nSitemap: {HOME}map.xml\n"
    )
    audit.routes[HOME + "map.xml"] = SITEMAP_OK
    start = audit.clock()
    audit.run()
    (_, first_start, first_end), (_, second_start, _) = audit.site.log
    assert first_start - start >= 1.0  # the crawler's own last request may be just behind us
    assert second_start - first_end >= 4.0  # Crawl-delay, honoured in full


def test_requests_are_at_least_a_second_apart_without_a_crawl_delay(audit):
    audit.home(html())
    audit.routes[HOME + "robots.txt"] = text_file(f"User-agent: *\nSitemap: {HOME}map.xml\n")
    audit.run()
    log = audit.site.log
    assert len(log) == 3
    assert all(later[1] - earlier[2] >= 1.0 for earlier, later in zip(log, log[1:]))


@pytest.mark.parametrize("delay", ["0", "0.5", "0.9", "1"])
def test_a_crawl_delay_under_a_second_never_lowers_the_one_second_gap(audit, delay):
    audit.home(html())
    audit.routes[HOME + "robots.txt"] = text_file(
        f"User-agent: *\nCrawl-delay: {delay}\nSitemap: {HOME}map.xml\nSitemap: {HOME}map2.xml\n"
    )
    start = audit.clock()
    audit.run()
    log = audit.site.log
    assert len(log) == 4  # robots.txt, map.xml, map2.xml, sitemap.xml
    assert log[0][1] - start >= 1.0
    assert all(later[1] - earlier[2] >= 1.0 for earlier, later in zip(log, log[1:]))


def test_a_crawl_delay_for_another_robot_is_not_ours(audit):
    audit.home(html())
    audit.routes[HOME + "robots.txt"] = text_file(
        f"User-agent: SomeoneElse\nCrawl-delay: 20\n\nUser-agent: *\nSitemap: {HOME}map.xml\n"
    )
    audit.run()
    (_, _, first_end), (_, second_start, _) = audit.site.log[:2]
    assert 1.0 <= second_start - first_end < 20


def test_a_crawl_delay_longer_than_the_time_budget_skips_the_sitemap(audit):
    audit.home(html())
    audit.routes[HOME + "robots.txt"] = text_file("User-agent: *\nCrawl-delay: 100\n")
    result = audit.run(crawl_time_budget_seconds=90)
    assert audit.site.urls == [HOME + "robots.txt"]
    assert "100s between requests" in result.not_measured["SEO_NO_SITEMAP"]
    assert "SEO_NO_ROBOTS" not in result.not_measured  # robots.txt itself was read


def test_the_time_budget_stops_the_requests(audit):
    audit.home(html())
    result = audit.run(crawl_time_budget_seconds=1)  # the first request would need a 1s wait
    assert audit.site.urls == []
    assert "no time left" in result.not_measured["SEO_NO_ROBOTS"]
    assert result.findings == []


# --- pages that are ignored --------------------------------------------------


def test_blocked_failed_and_duplicate_pages_are_ignored(audit):
    audit.home(html())
    bad = html(None, h1=(), description=None)
    audit.add(HOME + "about", bad, blocked=True)  # a file, but a bot check: still ignored
    audit.add(HOME + "contact", bad, fetch_error="http_status: HTTP 500")
    audit.add(HOME + "team", None, fetch_error="blocked: HTTP 403", blocked=True)
    audit.add(HOME + "our-story", None, fetch_error="not_html: application/pdf")
    audit.add(HOME + "impressum", None, fetch_error=f"duplicate_content: same HTML as {HOME}",
              db_title="A perfectly good page title")
    result = audit.run()
    assert result.findings == []  # no missing title, no duplicate titles
    assert result.pages_checked == [HOME]


def test_a_page_whose_file_is_gone_is_left_out_without_a_crash(audit):
    audit.home(html())
    path = audit.add(HOME + "about", html(None))
    (audit.data_dir / path).unlink()
    result = audit.run()
    assert result.findings == []
    assert result.pages_checked == [HOME]


def test_the_homepage_is_the_audits_final_url_not_the_first_row(audit):
    audit.add(HOME + "about", html(h1=()))  # stored first, but it is not the homepage
    audit.home(html())
    assert audit.run().findings == []  # the missing H1 is on a key page: not a homepage check


def test_an_audit_without_stored_pages_reports_nothing(audit):
    result = audit.run()
    assert result.findings == []
    assert result.failed_checks == []
    assert result.pages_checked == []
    for code in ("SEO_MISSING_META_DESC", "SEO_NO_H1", "SEO_NOINDEX_HOMEPAGE", "SEO_THIN_CONTENT"):
        assert result.not_measured[code] == "no readable homepage was stored"
    assert audit.stored() == []


def test_an_unknown_audit_is_refused(audit):
    with pytest.raises(ValueError, match="No audit"):
        run_seo_audit("nope", REGIONS["uae"], Settings(_env_file=None), http=None,
                      db_path=audit.db_path, data_dir=audit.data_dir)


# --- JavaScript pages ----------------------------------------------------------


SHELL = '<html><head><script src="/app.js"></script></head><body><div id="root"></div></body></html>'


def test_a_javascript_homepage_gets_no_missing_tag_findings(audit):
    audit.home(SHELL, via="tinyfish", measured=False)
    result = audit.run()
    assert result.findings == []  # a script may well add all of it
    for code in ("SEO_MISSING_TITLE", "SEO_NO_H1", "SEO_THIN_CONTENT", "SEO_NO_SCHEMA",
                 "SEO_NO_OG_TAGS", "SEO_NO_CANONICAL", "SEO_MISSING_META_DESC",
                 "SEO_MISSING_ALT", "SEO_BAD_TITLE_LENGTH"):
        assert code in result.not_measured or code in (
            "SEO_MISSING_TITLE", "SEO_BAD_TITLE_LENGTH", "SEO_MISSING_ALT"
        )
    assert "JavaScript" in result.not_measured["SEO_NO_H1"]
    assert result.failed_checks == []


def test_an_unrendered_shell_fetched_by_httpx_is_also_not_judged(audit):
    audit.home(SHELL, measured=False)  # word_count NULL: nobody could render it
    assert audit.run().findings == []


def test_a_noindex_in_a_javascript_homepage_is_still_reported(audit):
    shell = SHELL.replace("<head>", '<head><meta name="robots" content="noindex">')
    audit.home(shell, via="tinyfish", measured=False)
    assert codes(audit.run()) == ["SEO_NOINDEX_HOMEPAGE"]


def test_javascript_pages_do_not_count_towards_duplicate_titles(audit):
    audit.home(html("Same Title For Every Route"))
    audit.add(HOME + "services", html("Same Title For Every Route"), via="tinyfish", measured=False)
    audit.add(HOME + "contact", html("Same Title For Every Route"), measured=False)
    assert audit.run().findings == []


def test_a_key_javascript_page_without_a_title_is_not_reported(audit):
    audit.home(html())
    audit.add(HOME + "about", html(None), via="tinyfish", measured=False)
    assert audit.run().findings == []


def test_text_in_languages_without_spaces_is_not_judged_thin(audit):
    audit.home(html(lang="zh-CN", words=10))
    result = audit.run()
    assert result.findings == []
    assert "no spaces between words" in result.not_measured["SEO_THIN_CONTENT"]


# --- other languages ---------------------------------------------------------


def test_a_swiss_german_page_gets_english_texts_and_keeps_its_own_words(audit):
    audit.home(saved("german.html"))
    result = audit.run(region="ch") if False else audit.run()
    by_code = {f.code: f for f in result.findings}
    assert sorted(by_code) == sorted([
        "SEO_BAD_TITLE_LENGTH", "SEO_TITLE_TOO_BROAD", "SEO_MISSING_META_DESC",
        "SEO_MISSING_ALT", "SEO_NO_CANONICAL", "SEO_NO_SCHEMA", "SEO_NO_OG_TAGS",
        "SEO_THIN_CONTENT",
    ])
    title = "Zahnärzte Zürich – Praxis für Zahnmedizin & Implantate, Kieferorthopädie | Müller AG"
    assert f'"{title}"' in by_code["SEO_BAD_TITLE_LENGTH"].evidence
    assert "is 84 characters long" in by_code["SEO_BAD_TITLE_LENGTH"].evidence
    assert by_code["SEO_TITLE_TOO_BROAD"].email_detail == (
        'Title "Zahnärzte Zürich – Praxis für\u2026" mixes many topics; one clear focus ranks better.'
    )
    # Everything else the recipient reads is plain English.
    for code, found in by_code.items():
        if code != "SEO_TITLE_TOO_BROAD":
            assert found.email_label.isascii() and found.email_detail.isascii(), code


def test_an_arabic_page_is_judged_and_its_text_is_kept(audit):
    audit.home(saved("arabic.html"))
    by_code = {f.code: f for f in audit.run().findings}
    assert "SEO_NO_H1" in by_code and "SEO_THIN_CONTENT" in by_code
    assert "SEO_BAD_TITLE_LENGTH" not in by_code  # 24 characters
    assert by_code["SEO_THIN_CONTENT"].evidence.endswith("14 visible words (fewer than 250)")


def test_a_title_in_arabic_is_quoted_whole_in_the_evidence(audit):
    audit.home(html("عيادة"))
    found = audit.run().findings[0]
    assert found.evidence.startswith('Title "عيادة" on')
    assert "is 5 characters long" in found.evidence


def test_the_saved_bare_page_has_every_problem_it_looks_like_it_has(audit):
    audit.home(saved("bare.html"))
    result = audit.run()
    assert sorted(codes(result)) == sorted([
        "SEO_MISSING_TITLE", "SEO_MISSING_META_DESC", "SEO_NO_H1", "SEO_MISSING_ALT",
        "SEO_NO_CANONICAL", "SEO_NO_SCHEMA", "SEO_NO_OG_TAGS", "SEO_THIN_CONTENT",
        "SEO_META_KEYWORDS_STUFFED",
    ])
    assert "2 of 3 images (67%)" in only(result, "SEO_MISSING_ALT").evidence


def test_the_saved_messy_page(audit):
    audit.home(saved("messy.html"))
    result = audit.run()
    assert sorted(codes(result)) == sorted(
        ["SEO_MULTIPLE_H1", "SEO_TITLE_TOO_BROAD", "SEO_THIN_CONTENT"]
    )
    assert only(result, "SEO_TITLE_TOO_BROAD").email_detail == (
        'Title "Dental Implants, Botox | Laser\u2026" mixes many topics; '
        "one clear focus ranks better."
    )


# --- the email texts ---------------------------------------------------------


def test_a_very_long_quoted_title_still_gives_a_short_detail(audit):
    title = ", ".join(f"topic{i}" for i in range(40))
    audit.home(html(title))
    found = only(audit.run(), "SEO_TITLE_TOO_BROAD")
    assert len(found.email_detail.split()) <= 15
    assert found.email_detail == (
        'Title "topic0, topic1, topic2, topic3, topic4,\u2026" mixes many topics; '
        "one clear focus ranks better."
    )
    assert len(found.evidence) < 300


def broad_title(*parts):
    return ",".join(parts)  # three commas: three separators, and no spaces to split words on


@pytest.mark.parametrize(
    "sizes, cut",
    [((10, 10, 10, 7), False),  # 40 characters: whole
     ((10, 10, 10, 8), True)],  # 41: cut to 40, then an ellipsis
)
def test_the_quote_in_the_email_detail_stops_at_forty_characters(audit, sizes, cut):
    title = broad_title(*("abcdefghij"[:n] for n in sizes))
    audit.home(html(title))
    found = only(audit.run(), "SEO_TITLE_TOO_BROAD")
    quoted = found.email_detail.split('"')[1]
    assert quoted == (title[:40] + "…" if cut else title)
    assert len(quoted.rstrip("…")) <= 40
    assert title in found.evidence  # the evidence keeps the whole title (up to 120 characters)


def test_the_quote_in_the_email_detail_stops_at_five_words(audit):
    audit.home(html("one two three four five six, seven | eight & nine"))
    found = only(audit.run(), "SEO_TITLE_TOO_BROAD")
    assert found.email_detail.split('"')[1] == "one two three four five…"


def test_the_quote_in_the_evidence_stops_at_120_characters(audit):
    audit.home(html(broad_title("a" * 60, "b" * 4, "c" * 60, "d")))  # 128 characters
    found = only(audit.run(), "SEO_TITLE_TOO_BROAD")
    quoted = found.evidence.split('"')[1]
    assert quoted == ("a" * 60 + ",bbbb," + "c" * 54)[:120].rstrip() + "…"
    assert len(quoted) == 121


def test_one_character_words_in_a_title_cannot_push_the_detail_over_the_limit(audit):
    audit.home(html(" ".join("a" for _ in range(30)) + " | b, c & d"))
    found = only(audit.run(), "SEO_TITLE_TOO_BROAD")
    assert len(found.email_detail.split()) <= 15


def test_no_text_uses_a_value_that_was_not_measured(audit):
    audit.home(html(None, description=None, h1=(), canonical=False, schema=False, og=(),
                    words=10))
    del audit.routes[HOME + "robots.txt"]
    for found in audit.run().findings:
        text = found.email_label + found.email_detail
        assert "{" not in text and "None" not in text, found


# --- one check failing -------------------------------------------------------


def test_a_check_that_crashes_is_skipped_and_the_others_still_run(audit, monkeypatch, caplog):
    def broken(ctx):
        raise RuntimeError("boom")

    monkeypatch.setitem(seo_audit.CHECKS, "SEO_NO_H1", broken)
    audit.home(html(None, h1=(), description=None))
    result = audit.run()

    assert result.failed_checks == ["SEO_NO_H1"]
    assert sorted(codes(result)) == ["SEO_MISSING_META_DESC", "SEO_MISSING_TITLE"]
    assert [r["code"] for r in audit.stored()] == ["SEO_MISSING_META_DESC", "SEO_MISSING_TITLE"]
    assert "SEO check SEO_NO_H1 failed" in caplog.text


def test_every_check_can_crash_without_taking_the_others_down(audit, monkeypatch):
    audit.home(html(None, h1=(), description=None, canonical=False))
    del audit.routes[HOME + "robots.txt"]
    expected = sorted(codes(audit.run()))
    assert len(expected) == 5

    def broken(ctx):
        raise RuntimeError("boom")

    for crashing in OWNED:
        with monkeypatch.context() as m:
            m.setitem(seo_audit.CHECKS, crashing, broken)
            result = audit.run()
        assert result.failed_checks == [crashing]
        assert sorted(codes(result)) == sorted(c for c in expected if c != crashing)


def test_a_crash_while_fetching_robots_only_loses_the_two_file_checks(audit):
    audit.home(html(None))
    audit.routes[HOME + "robots.txt"] = ValueError("not a fetch error")
    result = audit.run()
    assert sorted(result.failed_checks) == ["SEO_NO_ROBOTS", "SEO_NO_SITEMAP"]
    assert codes(result) == ["SEO_MISSING_TITLE"]


def test_a_template_that_asks_for_an_unknown_value_fails_only_its_check(audit, monkeypatch):
    texts = load_finding_texts()
    texts["SEO_NO_H1"] = texts["SEO_NO_H1"].model_copy(
        update={"email_detail": "Homepage has {nonsense} headings."}
    )
    monkeypatch.setattr(seo_audit, "load_finding_texts", lambda: texts)
    audit.home(html(None, h1=()))
    result = audit.run()
    assert result.failed_checks == ["SEO_NO_H1"]
    assert codes(result) == ["SEO_MISSING_TITLE"]


def test_a_page_that_cannot_be_parsed_is_left_out(audit, monkeypatch):
    audit.home(html())
    audit.add(HOME + "about", html(None))
    real = seo_audit._parse

    def parse(text):
        if "<title>" not in text:  # only the page without a title
            raise ValueError("cannot parse")
        return real(text)

    monkeypatch.setattr(seo_audit, "_parse", parse)
    result = audit.run()
    assert result.findings == []
    assert result.pages_checked == [HOME]


# --- running it again --------------------------------------------------------


def test_running_twice_does_not_duplicate_findings(audit):
    audit.home(html(None, h1=(), description=None))
    first = audit.run()
    ids = {r["id"] for r in audit.stored()}
    second = audit.run()

    assert codes(first) == codes(second)
    assert len(audit.stored()) == len(first.findings) == 3
    assert not ids & {r["id"] for r in audit.stored()}  # replaced, not added to


def test_a_second_run_drops_findings_that_no_longer_apply(audit):
    path = audit.home(html(None, h1=(), description=None))
    assert len(audit.run().findings) == 3
    (audit.data_dir / path).write_text(html(), encoding="utf-8")
    result = audit.run()
    assert result.findings == []
    assert audit.stored() == []


def test_a_second_run_leaves_other_findings_alone(audit):
    audit.home(html(None))
    other = audit.audit_id[:0] + str(uuid.uuid4())
    audit.sql(
        "INSERT INTO audits (id, input_url, domain, region, created_at, updated_at)"
        " VALUES (?, 'x.com', 'x.com', 'uae', ?, ?)",
        [other, utc_now(), utc_now()],
    )
    for audit_id, category, code in [
        (audit.audit_id, "design", "DESIGN_NO_VIEWPORT"),  # design: ticket B3's
        (audit.audit_id, "seo", PSI),  # the PageSpeed finding: ticket B3's
        (other, "seo", "SEO_MISSING_TITLE"),  # another audit's
    ]:
        audit.sql(
            "INSERT INTO findings (id, audit_id, category, code, severity, page_url, evidence,"
            " email_label, email_detail, created_at) VALUES (?, ?, ?, ?, 'high', 'u', 'e', 'l', 'd', ?)",
            [str(uuid.uuid4()), audit_id, category, code, utc_now()],
        )
    audit.run()
    audit.run()
    rows = audit.sql("SELECT audit_id, code FROM findings ORDER BY audit_id, code")
    mine = sorted(r["code"] for r in rows if r["audit_id"] == audit.audit_id)
    assert mine == sorted(["DESIGN_NO_VIEWPORT", PSI, "SEO_MISSING_TITLE"])
    assert [r["code"] for r in rows if r["audit_id"] == other] == ["SEO_MISSING_TITLE"]


def test_a_failed_save_keeps_the_old_findings(audit, monkeypatch):
    audit.home(html(None))
    audit.run()
    before = audit.stored()
    audit.sql("CREATE TRIGGER refuse BEFORE INSERT ON findings BEGIN SELECT RAISE(ABORT, 'no'); END")
    with pytest.raises(sqlite3.Error):
        audit.run()
    assert audit.stored() == before  # the delete was rolled back with the failed insert


def test_deleting_the_audit_removes_its_findings(audit):
    audit.home(html(None))
    audit.run()
    with closing(connect(audit.db_path)) as conn:
        conn.execute("DELETE FROM audits WHERE id = ?", [audit.audit_id])
        conn.commit()
    assert audit.stored() == []


# --- the hook for ticket B3 --------------------------------------------------


@pytest.mark.parametrize("score, fires", [(None, False), (100, False), (80, False), (79, True), (0, True)])
def test_the_pagespeed_seo_hook(score, fires):
    found = psi_seo_finding(score, HOME)
    assert (found is not None) is fires
    if fires:
        assert found.code == PSI and found.severity == "medium" and found.page_url == HOME
        assert found.evidence == f"PageSpeed Insights SEO score for {HOME}: {score}/100"
        assert found.email_label == "Low Google SEO score"
        assert found.email_detail == (
            f"PageSpeed rates SEO at {score}/100; fixing the basics lifts rankings."
        )


def test_this_audit_never_makes_the_pagespeed_finding(audit):
    audit.home(html(None))
    assert PSI not in codes(audit.run())
    assert PSI not in seo_audit.CHECKS


# --- the text file in config_files -------------------------------------------


def test_every_finding_code_has_its_two_texts():
    texts = load_finding_texts()
    assert sorted(texts) == sorted(FINDING_SEVERITIES)  # SEO and design
    for code, text in texts.items():
        assert 2 <= len(text.email_label.split()) <= 6, code
        assert ":" not in text.email_label, code
        assert len(text.email_detail.split()) <= 15, code


def _yaml(tmp_path, body):
    path = tmp_path / "finding_texts.yaml"
    path.write_text(body, encoding="utf-8")
    return path


GOOD = "findings:\n  X:\n    email_label: 'Two words'\n    email_detail: 'One short sentence.'\n"


def test_a_good_text_file_loads(tmp_path):
    assert load_finding_texts(_yaml(tmp_path, GOOD))["X"].email_label == "Two words"


@pytest.mark.parametrize(
    "label, detail, complaint",
    [("One", "Fine.", "label must be 2-6 words"),
     ("one two three four five six seven", "Fine.", "label must be 2-6 words"),
     ("Has colon:", "Fine.", "colon"),
     ("Two words", " ".join(["w"] * 16), "detail must be 1-15 words"),
     ("Two words", "", "detail must be 1-15 words")],
)
def test_a_bad_text_is_refused_with_a_clear_message(tmp_path, label, detail, complaint):
    body = f"findings:\n  X:\n    email_label: '{label}'\n    email_detail: '{detail}'\n"
    with pytest.raises(ConfigError, match=complaint):
        load_finding_texts(_yaml(tmp_path, body))


def _text(code, label="Two words", detail="One short sentence."):
    return f"findings:\n  {code}:\n    email_label: '{label}'\n    email_detail: '{detail}'\n"


@pytest.mark.parametrize(
    "code, label, detail",
    [("SEO_MISSING_ALT", "Alt text {percent}", "{percent}% of images lack alt text."),
     ("SEO_BAD_TITLE_LENGTH", "Title length", "{where} is {length}; {min_length}-{max_length} is best."),
     ("SEO_NO_SITEMAP", "No sitemap found", "No sitemap file was found."),  # none needed
     ("SEO_PSI_SEO_SCORE", "Low SEO score", "PageSpeed rates SEO at {score}/100.")],
)
def test_placeholders_a_code_provides_are_accepted(tmp_path, code, label, detail):
    assert code in load_finding_texts(_yaml(tmp_path, _text(code, label, detail)))


@pytest.mark.parametrize(
    "code, field, value, bad",
    [("SEO_NO_H1", "email_detail", "Homepage has {count} headings.", "{count}"),
     ("SEO_NO_SITEMAP", "email_label", "Sitemap {where}", "{where}"),
     ("SEO_MULTIPLE_H1", "email_detail", "Homepage has {percent} headings.", "{percent}"),
     ("SEO_MISSING_ALT", "email_detail", "{count}% of images lack alt text.", "{count}"),
     ("SEO_MISSING_TITLE", "email_detail", "{WHERE} has no title.", "{WHERE}"),  # names are exact
     ("SEO_MISSING_TITLE", "email_detail", "{nonsense} has no title.", "{nonsense}"),
     ("SEO_MISSING_TITLE", "email_detail", "{0} has no title.", "{0}"),
     ("SEO_NO_ROBOTS", "email_detail", "No file at {url}.", "{url}"),
     ("SEO_MADE_UP_CODE", "email_detail", "Found {count}.", "{count}")],  # not a code of ours
)
def test_a_placeholder_the_code_does_not_provide_is_refused(tmp_path, code, field, value, bad):
    label, detail = ("Two words", value) if field == "email_detail" else (value, "One sentence.")
    with pytest.raises(ConfigError) as caught:
        load_finding_texts(_yaml(tmp_path, _text(code, label, detail)))
    message = str(caught.value)
    assert "\n" not in message and "Traceback" not in message
    assert message.startswith("Invalid config file finding_texts.yaml:")
    assert f"{code} {field} uses {bad}, which {code} does not provide" in message
    assert message.endswith("in app/config_files/finding_texts.yaml.")


def test_the_message_lists_what_the_code_does_provide(tmp_path):
    body = _text("SEO_BAD_TITLE_LENGTH", detail="{what} is {length}.")
    with pytest.raises(ConfigError, match=r"it provides \{where\}, \{length\}, \{min_length\}, \{max_length\}"):
        load_finding_texts(_yaml(tmp_path, body))
    with pytest.raises(ConfigError, match=r"it provides no values"):
        load_finding_texts(_yaml(tmp_path, _text("SEO_NO_H1", detail="Has {count}.")))


@pytest.mark.parametrize(
    "detail", ["Homepage has {count headings.", "Homepage has count} headings.", "Has {} headings.",
               "Has { count } headings.", "Has {{count}} headings."],
)
def test_a_stray_brace_is_refused(tmp_path, detail):
    with pytest.raises(ConfigError, match="SEO_MULTIPLE_H1 email_detail "):
        load_finding_texts(_yaml(tmp_path, _text("SEO_MULTIPLE_H1", detail=detail)))


def test_the_placeholders_the_texts_may_use_are_exactly_what_the_checks_fill_in(
    audit, monkeypatch
):
    """The allowed names (config) and the values the audit passes (code) cannot drift apart."""
    passed = {}
    real = seo_audit._make

    def spy(texts, code, page_url, evidence, **values):
        passed[code] = tuple(values)
        return real(texts, code, page_url, evidence, **values)

    monkeypatch.setattr(seo_audit, "_make", spy)
    for code, (setup, _) in FIRES.items():
        audit.sql("DELETE FROM pages")
        audit.routes[HOME + "robots.txt"] = ROBOTS_OK
        audit.routes[HOME + "sitemap.xml"] = SITEMAP_OK
        setup(audit)
        assert code in codes(audit.run())
    psi_seo_finding(10, HOME)
    assert sorted(passed) == sorted(SEO_SEVERITIES)
    for code, names in passed.items():
        assert sorted(names) == sorted(FINDING_TEXT_FIELDS.get(code, ())), code
    assert set(FINDING_TEXT_FIELDS) <= set(FINDING_SEVERITIES)


def test_the_shipped_texts_only_use_values_their_code_provides():
    for code, text in load_finding_texts().items():
        for name in re.findall(r"\{(\w+)\}", text.email_label + text.email_detail):
            assert name in FINDING_TEXT_FIELDS.get(code, ()), (code, name)


@pytest.mark.parametrize(
    "body",
    ["", "findings: {}\n", "findings:\n  X:\n    email_label: 'Two words'\n",
     GOOD + "    colour: red\n", "texts: {}\n", "findings: [unclosed\n"],
)
def test_a_broken_text_file_is_a_config_error(tmp_path, body):
    with pytest.raises(ConfigError, match="finding_texts.yaml"):
        load_finding_texts(_yaml(tmp_path, body))


def test_a_broken_text_file_stops_the_audit_with_a_config_error(audit, monkeypatch, tmp_path):
    monkeypatch.setattr(
        seo_audit, "load_finding_texts", lambda: load_finding_texts(_yaml(tmp_path, ""))
    )
    audit.home(html(None))
    with pytest.raises(ConfigError):
        audit.run()
    assert audit.stored() == []


def test_the_thresholds_are_read_from_config(audit, monkeypatch):
    monkeypatch.setattr(seo_audit, "SEO_THIN_CONTENT_MIN_WORDS", 400)
    audit.home(html(words=300))
    assert codes(audit.run()) == ["SEO_THIN_CONTENT"]
