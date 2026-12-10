"""SEO audit (spec Sections 3, 11 and 17): turn an audit's stored pages into findings.

What it reads, and what it ignores:

- Only pages stored with content: no `fetch_error`, not `blocked`, a readable HTML file.
  Duplicates and failed pages have no file, so they are never looked at.
- A page the crawler could not measure (a JavaScript shell, `word_count` NULL) says nothing
  about what is *missing* from it, because a script may add it. Those pages are left out of
  every "is missing" check, and used only for `SEO_NOINDEX_HOMEPAGE`, where a tag that is
  present is proof. TinyFish's cleaned text is never read.
- `robots.txt` and `sitemap.xml` are not stored by the crawler, so this audit asks for them
  itself, with the crawler's politeness rules: the same honest fetcher, a gap of at least
  one second (more if robots.txt asks), no request robots.txt disallows, and the crawl time
  budget. A file that could not be fetched properly is "not measured", never a finding.

Every finding carries evidence taken from the stored page, and fixed English label and
detail texts from `config_files/finding_texts.yaml`. There is at most one finding per code;
when several pages are affected, the evidence names them. One check that fails is logged and
skipped, and the others still run (spec Section 17).

Ticket B3 owns `SEO_PSI_SEO_SCORE`: it fetches the PageSpeed score and calls
`psi_seo_finding()` below. This audit never creates or deletes that code.
"""

import logging
import re
import sqlite3
import time
import uuid
from contextlib import closing
from dataclasses import dataclass, field
from pathlib import Path
from urllib.parse import urlsplit

from bs4 import BeautifulSoup
from protego import Protego

from app.config import (
    FINDING_SEVERITIES,
    SEO_ALT_MISSING_MAX_PERCENT,
    SEO_EMAIL_QUOTE_MAX_CHARS,
    SEO_EMAIL_QUOTE_MAX_WORDS,
    SEO_EVIDENCE_QUOTE_MAX_CHARS,
    SEO_FILE_MAX_REDIRECTS,
    SEO_KEYWORDS_MAX_TERMS,
    SEO_MAX_SITEMAPS_CHECKED,
    SEO_PSI_SEO_MIN_SCORE,
    SEO_THIN_CONTENT_MIN_WORDS,
    SEO_TITLE_BROAD_MIN_SEPARATORS,
    SEO_TITLE_MAX_LENGTH,
    SEO_TITLE_MIN_LENGTH,
    SEO_TITLE_SEPARATOR_PATTERN,
    SEO_UNSPACED_LANGUAGES,
    SECONDS_BETWEEN_REQUESTS,
    FindingText,
    Region,
    Settings,
    load_finding_texts,
)
from app.db import DATA_DIR, DB_PATH, connect, utc_now
from app.services import link_ranker
from app.services.crawler import product_token
from app.services.fetcher import FetchError, PageFetcher
from app.services.page_parser import Link
from app.services.urls import absolute_url, host_of, is_local_or_ip, is_social, strip_www

logger = logging.getLogger("app.seo_audit")

_SEPARATORS = re.compile(SEO_TITLE_SEPARATOR_PATTERN)
_SOURCE_ATTRIBUTES = ("src", "data-src", "srcset", "data-srcset", "data-lazy-src")
_NOT_FOUND = (404, 410)
_PLACEHOLDER = re.compile(r"\{(\w+)\}")


# --- results ---------------------------------------------------------------


@dataclass(frozen=True)
class SeoFinding:
    code: str
    severity: str
    page_url: str
    evidence: str
    email_label: str
    email_detail: str


@dataclass
class SeoAuditResult:
    findings: list[SeoFinding] = field(default_factory=list)
    # Checks that raised an error: logged, and skipped.
    failed_checks: list[str] = field(default_factory=list)
    # code -> why the check could not be made. Nothing is reported for these, never a guess.
    not_measured: dict[str, str] = field(default_factory=dict)
    # The pages that were looked at (stored with content).
    pages_checked: list[str] = field(default_factory=list)


class _NotMeasured(Exception):
    """A check that cannot be made on what was stored. The message says why."""


# --- text ------------------------------------------------------------------


_TRAILING_ESCAPES = re.compile(r"(?:%[0-9A-Fa-f]{2})+$")
_PARTIAL_ESCAPE = re.compile(r"%[0-9A-Fa-f]?$")


def _whole_escapes(text: str) -> str:
    """Never end in the middle of an address's %XX escape, or of a letter written as several."""
    last = text.split()[-1] if text.split() else ""
    if "/" not in last:
        return text  # prose such as "100%" is not an address
    text = _PARTIAL_ESCAPE.sub("", text)
    run = _TRAILING_ESCAPES.search(text)
    if run:
        data = bytes.fromhex(run.group(0).replace("%", ""))
        try:
            data.decode("utf-8")
        except UnicodeDecodeError as exc:
            if exc.end == len(data) and "unexpected end" in exc.reason:
                text = text[: run.start() + 3 * exc.start]  # the letter's last bytes are missing
    return text


def _short(text: str, max_chars: int, max_words: int | None = None) -> str:
    """The start of `text`, with an ellipsis if anything was cut."""
    words = text.split()
    cut = False
    if max_words is not None and len(words) > max_words:
        words, cut = words[:max_words], True
    text = " ".join(words)
    if len(text) > max_chars:
        text, cut = _whole_escapes(text[:max_chars].rstrip()), True
    return text + ("…" if cut else "")


def _quote(text: str) -> str:
    """For evidence: the site's own words, in their own language, in quotes."""
    return f'"{_short(text, SEO_EVIDENCE_QUOTE_MAX_CHARS)}"'


def _email_quote(text: str) -> str:
    return _short(text, SEO_EMAIL_QUOTE_MAX_CHARS, SEO_EMAIL_QUOTE_MAX_WORDS)


def _render(texts: dict[str, FindingText], code: str, values: dict) -> tuple[str, str]:
    """The email label and detail for a code. Raises if a template needs a missing value."""
    template = texts[code]
    one = values.get("count") == 1  # "1 link leads", not "1 links lead"
    label_text = (one and template.email_label_one) or template.email_label
    detail_text = (one and template.email_detail_one) or template.email_detail
    label = _PLACEHOLDER.sub(lambda m: str(values[m[1]]), label_text)
    detail = _PLACEHOLDER.sub(lambda m: str(values[m[1]]), detail_text)
    return label, detail


def _make(texts: dict[str, FindingText], code: str, page_url: str, evidence: str, **values):
    label, detail = _render(texts, code, values)
    return SeoFinding(code, FINDING_SEVERITIES[code], page_url, evidence, label, detail)


def psi_seo_finding(
    score: int | None, page_url: str, strategy: str | None = None
) -> SeoFinding | None:
    """Hook for ticket B3: the finding for a PageSpeed SEO score, or None.

    B3 owns the PageSpeed request. A score of None means "not measured" (spec Section 17):
    nothing is reported then. B3 stores the result itself, and this audit leaves
    `SEO_PSI_SEO_SCORE` rows alone when it re-runs. `strategy` ("mobile" or "desktop") says
    which run the score came from, and is added to the evidence.
    """
    if score is None or score >= SEO_PSI_SEO_MIN_SCORE:
        return None
    texts = load_finding_texts()
    evidence = f"PageSpeed Insights SEO score for {page_url}: {score}/100"
    if strategy:
        evidence += f" ({strategy})"
    return _make(texts, "SEO_PSI_SEO_SCORE", page_url, evidence, score=score)


# --- one stored page, read ---------------------------------------------------


@dataclass
class _Doc:
    """The tags the checks look at. Built once per page."""

    title: str | None  # None: no <title> tag at all
    meta_description: str | None
    robots: tuple[str, str] | None  # (tag content, the matching directive) for a noindex
    h1_texts: list[str]
    h1_without_text: int  # <h1> tags with nothing readable in them (empty, a drawing, a bare logo)
    images: int
    images_without_alt: int
    canonical: str | None
    og_title: bool
    og_image: bool
    has_schema: bool
    keywords: list[str]
    language: str


def _clean(text: str | None) -> str:
    return " ".join((text or "").split())


def _meta(soup, attribute: str, name: str) -> list[str]:
    values = []
    for tag in soup.find_all("meta"):
        if _clean(tag.get(attribute)).lower() == name and tag.get("content") is not None:
            values.append(_clean(tag["content"]))
    return values


def _tiny(value: str | None) -> bool:
    match = re.match(r"\s*(\d+)", value or "")
    return bool(match) and int(match[1]) <= 1


def _counts_as_image(img) -> bool:
    """Not a tracking pixel, a decoration, or a placeholder without a source."""
    if _clean(img.get("role")).lower() in ("presentation", "none"):
        return False
    if _clean(img.get("aria-hidden")).lower() == "true":
        return False
    if _tiny(img.get("width")) or _tiny(img.get("height")):
        return False
    return any(_clean(img.get(a)) for a in _SOURCE_ATTRIBUTES)


def _parse(html: str) -> _Doc:
    soup = BeautifulSoup(html, "lxml")

    title_tag = next((t for t in soup.find_all("title") if not t.find_parent("svg")), None)
    title = _clean(title_tag.get_text()) if title_tag else None
    descriptions = _meta(soup, "name", "description")
    description = next((d for d in descriptions if d), None)

    robots = None
    for agent in ("robots", "googlebot"):
        for content in _meta(soup, "name", agent):
            tokens = {t for t in re.split(r"[\s,]+", content.lower()) if t}
            # "none" means "noindex, nofollow".
            hit = next((t for t in ("noindex", "none") if t in tokens), None)
            if hit and robots is None:
                robots = (content, hit)

    canonical = None
    for link in soup.find_all("link", href=True):
        rel = link.get("rel") or []
        rel = rel.split() if isinstance(rel, str) else rel
        if "canonical" in [r.lower() for r in rel] and _clean(link["href"]):
            canonical = _clean(link["href"])
            break

    def has_og(prop: str) -> bool:
        for attribute in ("property", "name"):
            if any(_meta(soup, attribute, prop)):
                return True
        return False

    has_schema = any(
        _clean(s.get_text()) and _clean(s.get("type")).lower() == "application/ld+json"
        for s in soup.find_all("script")
    )
    has_schema = (
        has_schema
        or any("schema.org" in (t.get("itemtype") or "").lower() for t in soup.find_all(itemtype=True))
        or any("schema.org" in (t.get("vocab") or "").lower() for t in soup.find_all(vocab=True))
    )

    keywords = []
    for content in _meta(soup, "name", "keywords"):
        keywords = [t.strip() for t in re.split(r"[,;]", content) if t.strip()]
        if keywords:
            break

    # What a visitor without JavaScript sees: no scripts, templates, drawings or <noscript>.
    for tag in soup(["script", "style", "template", "svg", "noscript"]):
        tag.decompose()
    h1_texts = []
    h1_without_text = 0
    for h1 in soup.find_all("h1"):
        text = _clean(h1.get_text(" ")) or next(
            (a for img in h1.find_all("img") if (a := _clean(img.get("alt")))), ""
        )
        if text:
            h1_texts.append(text)
        else:
            h1_without_text += 1
    images = [img for img in soup.find_all("img") if _counts_as_image(img)]
    without_alt = [img for img in images if not _clean(img.get("alt"))]

    html_tag = soup.find("html")
    return _Doc(
        title=title,
        meta_description=description,
        robots=robots,
        h1_texts=h1_texts,
        h1_without_text=h1_without_text,
        images=len(images),
        images_without_alt=len(without_alt),
        canonical=canonical,
        og_title=has_og("og:title"),
        og_image=has_og("og:image"),
        has_schema=has_schema,
        keywords=keywords,
        language=_clean(html_tag.get("lang") if html_tag else "").lower(),
    )


@dataclass
class _Page:
    url: str
    word_count: int | None
    measured: bool  # the whole page was read, so a missing tag is really missing
    doc: _Doc


def _eligible(row: sqlite3.Row) -> bool:
    """Stored with content. A duplicate, a failure or a bot check has no file."""
    return not row["blocked"] and not row["fetch_error"] and bool(row["raw_html_path"])


def _load_pages(
    conn: sqlite3.Connection, audit_id: str, data_dir: Path
) -> tuple[_Page | None, list[_Page], str | None]:
    """(homepage, all usable pages with the homepage first, the audit's final URL)."""
    audit = conn.execute("SELECT final_url FROM audits WHERE id = ?", [audit_id]).fetchone()
    if audit is None:
        raise ValueError(f"No audit with id {audit_id!r}")
    rows = conn.execute(
        "SELECT * FROM pages WHERE audit_id = ? ORDER BY created_at, rowid", [audit_id]
    ).fetchall()
    final_url = audit["final_url"]
    home_row = next((r for r in rows if r["url"] == final_url), None)
    if home_row is None and rows and not final_url:
        home_row = rows[0]

    pages: list[_Page] = []
    home = None
    for row in rows:
        if not _eligible(row):
            continue
        try:
            html = (data_dir / row["raw_html_path"]).read_text(encoding="utf-8", errors="replace")
            doc = _parse(html)
        except Exception:
            logger.warning("Could not read the stored page %s", row["url"], exc_info=True)
            continue
        measured = row["fetched_via"] == "httpx" and row["word_count"] is not None
        page = _Page(row["url"], row["word_count"], measured, doc)
        if home_row is not None and row["id"] == home_row["id"]:
            home = page
            pages.insert(0, page)
        else:
            pages.append(page)
    return home, pages, final_url


# --- robots.txt and sitemaps -------------------------------------------------


@dataclass(frozen=True)
class _Fetched:
    url: str
    status: int | None  # None: no answer worth reading (see `note`)
    note: str = ""
    text: str = ""


@dataclass(frozen=True)
class _SiteFiles:
    robots: _Fetched
    sitemaps: tuple[_Fetched, ...]  # as far as they were looked at
    sitemaps_note: str  # why the sitemap could not be checked, if it could not
    # Sitemaps robots.txt names that were not looked at (another domain, over the limit...).
    # Any of them might exist, so without a sitemap found, nothing can be said about missing.
    unchecked: tuple[str, ...] = ()


def _is_sitemap(found: _Fetched) -> bool:
    """A 200 or 206 has content. A 204 says there is nothing, which is not a sitemap."""
    return found.status is not None and 200 <= found.status < 300 and found.status != 204


class _FileFetcher:
    """Gets robots.txt and sitemaps the way the crawler fetches pages (spec Section 3)."""

    def __init__(self, final_url, http, agent, time_budget, clock, sleep) -> None:
        parts = urlsplit(final_url)
        self.origin = f"{parts.scheme}://{parts.netloc}"
        self.domain = strip_www(host_of(final_url))
        self.http = http
        self.agent = agent
        self.clock = clock
        self.sleep = sleep
        self.delay = SECONDS_BETWEEN_REQUESTS
        self.time_budget = time_budget
        self.deadline = clock() + time_budget
        # Unknown when the crawler's own last request was, so even the first one waits.
        self.last_request: float | None = None

    def _wait(self) -> float:
        if self.last_request is None:
            return self.delay
        return max(0.0, self.last_request + self.delay - self.clock())

    def _same_domain(self, host: str) -> bool:
        bare = strip_www(host)
        return bare == self.domain or bare.endswith("." + self.domain)

    def _refusal(self, url: str) -> str | None:
        host = host_of(url)
        if is_social(host) or is_local_or_ip(host):
            return f"it leads to {host}, which is never fetched"
        if not self._same_domain(host):
            return f"it leads to another domain ({strip_www(host)})"
        if link_ranker.is_closed_area(url):  # not should_skip: that refuses .txt and .xml
            return f"it leads to {url}, which is never fetched"
        return None

    def fetch(self, url: str) -> _Fetched:
        """One file, following redirects by hand and checking every hop."""
        start = url
        for _ in range(SEO_FILE_MAX_REDIRECTS + 1):
            if refusal := self._refusal(url):
                return _Fetched(start, None, f"{start} redirected, but {refusal}")
            wait = self._wait()
            if self.clock() + wait >= self.deadline:
                return _Fetched(start, None, f"no time left in the {self.time_budget}s budget")
            if wait:
                self.sleep(wait)
            try:
                response = self.http.fetch_text(url)
            except FetchError as exc:
                return _Fetched(start, None, f"{start} could not be fetched ({exc.kind})")
            finally:
                self.last_request = self.clock()
            if response.redirect_to is None:
                return _Fetched(start, response.status or 0, text=response.text)
            target = absolute_url(url, response.redirect_to)
            if target is None:
                return _Fetched(start, None, f"{start} redirects to an unusable address")
            url = target
        return _Fetched(
            start, None, f"{start} redirects more than {SEO_FILE_MAX_REDIRECTS} times (or in a loop)"
        )

    def probe(self) -> _SiteFiles:
        robots = self.fetch(f"{self.origin}/robots.txt")
        status = robots.status
        if status is None or status == 429 or status >= 500:
            # Without its rules we can't tell what we may fetch: stay out (as the crawler does).
            why = robots.note or f"robots.txt returned HTTP {status}, so its rules are unknown"
            return _SiteFiles(robots, (), why)
        rules = Protego.parse(robots.text if 200 <= status < 300 else "")
        if asked := rules.crawl_delay(self.agent):
            self.delay = max(self.delay, float(asked))
        if self.delay > self.time_budget:
            return _SiteFiles(robots, (), f"robots.txt asks for {self.delay:g}s between requests")

        default = f"{self.origin}/sitemap.xml"
        declared_urls: list[str] = []
        unchecked: list[str] = []
        for declared in rules.sitemaps:
            url = absolute_url(f"{self.origin}/robots.txt", declared)
            if url is None:
                unchecked.append(
                    f"robots.txt names the sitemap {_short(declared, 60)}, an unusable address"
                )
            elif url == default or url in declared_urls:
                continue
            elif refusal := self._refusal(url):
                unchecked.append(
                    f"robots.txt names the sitemap {url}, which was not checked: {refusal}"
                )
            else:
                declared_urls.append(url)
        # SEO_MAX_SITEMAPS_CHECKED files in all, and /sitemap.xml is always one of them.
        room = max(SEO_MAX_SITEMAPS_CHECKED - 1, 0)
        for url in declared_urls[room:]:
            unchecked.append(
                f"robots.txt names the sitemap {url}, which was not checked "
                f"(only {SEO_MAX_SITEMAPS_CHECKED} sitemap files are looked at)"
            )
        candidates = declared_urls[:room] + [default]

        looked_at: list[_Fetched] = []
        for url in candidates:
            if not rules.can_fetch(url, self.agent):
                looked_at.append(_Fetched(url, None, f"robots.txt does not allow fetching {url}"))
                continue
            found = self.fetch(url)
            looked_at.append(found)
            if _is_sitemap(found):
                break
        return _SiteFiles(robots, tuple(looked_at), "", tuple(unchecked))


# --- the checks --------------------------------------------------------------


class _Context:
    def __init__(self, texts, home, pages, region: Region, fetch_files) -> None:
        self.texts = texts
        self.home = home
        self.pages = pages
        self._fetch_files = fetch_files
        self._files: _SiteFiles | None = None
        keywords = region.page_keywords
        # The pages named like the ones the crawler looks for first: About, Team, Contact...
        self.key_pages = [
            p
            for p in pages
            if p is not home
            and link_ranker.rank(Link(p.url), keywords) in (link_ranker.IMPRINT, link_ranker.KEYWORD)
        ]
        self.title_pages = ([home] if home else []) + self.key_pages

    def make(self, code: str, page_url: str, evidence: str, **values) -> SeoFinding:
        return _make(self.texts, code, page_url, evidence, **values)

    def where(self, page: _Page) -> str:
        if page is self.home:
            return "Homepage"
        return "Page " + _short(urlsplit(page.url).path or "/", 30)

    def home_measured(self) -> _Page:
        """The homepage, when it was read in full. Otherwise the check is not made."""
        if self.home is None:
            raise _NotMeasured("no readable homepage was stored")
        if not self.home.measured:
            raise _NotMeasured("the homepage needs JavaScript, so its contents were not measured")
        return self.home

    def files(self) -> _SiteFiles:
        if self._files is None:
            self._files = self._fetch_files()
        return self._files


def _also(pages: list[_Page]) -> str:
    """For evidence: the other affected pages, after the first."""
    if len(pages) < 2:
        return ""
    names = ", ".join(p.url for p in pages[1:4])
    more = f" and {len(pages) - 4} more" if len(pages) > 4 else ""
    return f"; also on {len(pages) - 1} other page(s): {names}{more}"


def _measured(ctx: _Context) -> list[_Page]:
    pages = [p for p in ctx.title_pages if p.measured]
    if not pages:
        raise _NotMeasured("no page was read in full")
    return pages


def _missing_title(ctx):
    pages = _measured(ctx)
    bad = [p for p in pages if not p.doc.title]
    if not bad:
        return None
    first = bad[0]
    state = "has an empty <title> tag" if first.doc.title == "" else "has no <title> tag"
    return ctx.make(
        "SEO_MISSING_TITLE", first.url, f"{first.url} {state}{_also(bad)}", where=ctx.where(first)
    )


def _bad_title_length(ctx):
    pages = [p for p in _measured(ctx) if p.doc.title]
    bad = [
        p for p in pages
        if not SEO_TITLE_MIN_LENGTH <= len(p.doc.title) <= SEO_TITLE_MAX_LENGTH
    ]
    if not bad:
        return None
    first = bad[0]
    length = len(first.doc.title)
    evidence = (
        f"Title {_quote(first.doc.title)} on {first.url} is {length} characters long "
        f"(recommended {SEO_TITLE_MIN_LENGTH}-{SEO_TITLE_MAX_LENGTH}){_also(bad)}"
    )
    return ctx.make(
        "SEO_BAD_TITLE_LENGTH", first.url, evidence, where=ctx.where(first), length=length,
        min_length=SEO_TITLE_MIN_LENGTH, max_length=SEO_TITLE_MAX_LENGTH,
    )


def _duplicate_titles(ctx):
    pages = [p for p in ctx.pages if p.measured and p.doc.title]
    if not ctx.pages:
        raise _NotMeasured("no page was stored")
    groups: dict[str, list[_Page]] = {}
    for page in pages:
        groups.setdefault(page.doc.title.casefold(), []).append(page)
    shared = [g for g in groups.values() if len(g) >= 2]
    if not shared:
        return None
    group = max(shared, key=len)  # the first of equals, so the homepage's group wins a tie
    names = ", ".join(p.url for p in group[:4])
    more = f" and {len(group) - 4} more" if len(group) > 4 else ""
    others = f"; {len(shared) - 1} other title(s) are also repeated" if len(shared) > 1 else ""
    evidence = f"{len(group)} pages share the title {_quote(group[0].doc.title)}: {names}{more}{others}"
    return ctx.make("SEO_DUPLICATE_TITLES", group[0].url, evidence, count=len(group))


def _missing_meta_desc(ctx):
    home = ctx.home_measured()
    if home.doc.meta_description:
        return None
    return ctx.make(
        "SEO_MISSING_META_DESC", home.url, f'No <meta name="description"> text on {home.url}'
    )


def _no_h1(ctx):
    home = ctx.home_measured()
    if home.doc.h1_texts:
        return None
    if home.doc.h1_without_text:
        # There is a heading, so "no H1" would be false; one with no text is another problem,
        # with no finding code of its own (spec Section 11), so it is left unreported.
        raise _NotMeasured(
            f"the homepage has {home.doc.h1_without_text} <h1> tag(s) with no readable text"
        )
    return ctx.make("SEO_NO_H1", home.url, f"No <h1> heading on {home.url}")


def _multiple_h1(ctx):
    home = ctx.home_measured()
    found = home.doc.h1_texts
    if len(found) <= 1:
        return None
    shown = ", ".join(_quote(t) for t in found[:3])
    more = f" and {len(found) - 3} more" if len(found) > 3 else ""
    evidence = f"{len(found)} <h1> headings on {home.url}: {shown}{more}"
    return ctx.make("SEO_MULTIPLE_H1", home.url, evidence, count=len(found))


def _missing_alt(ctx):
    pages = [p for p in ctx.pages if p.measured]
    if not pages:
        raise _NotMeasured("no page was read in full")
    total = sum(p.doc.images for p in pages)
    missing = sum(p.doc.images_without_alt for p in pages)
    if total == 0 or missing * 100 <= SEO_ALT_MISSING_MAX_PERCENT * total:
        return None
    worst = max(pages, key=lambda p: p.doc.images_without_alt)  # the first of equals
    percent = round(100 * missing / total)
    evidence = (
        f"{missing} of {total} images ({percent}%) have no alt text, across {len(pages)} "
        f"page(s); most on {worst.url} ({worst.doc.images_without_alt} of {worst.doc.images})"
    )
    return ctx.make("SEO_MISSING_ALT", worst.url, evidence, percent=percent)


def _no_sitemap(ctx):
    files = ctx.files()
    if files.sitemaps_note:
        raise _NotMeasured(files.sitemaps_note)
    if any(_is_sitemap(f) for f in files.sitemaps):
        return None
    unclear = [f for f in files.sitemaps if f.status not in _NOT_FOUND]
    if unclear or files.unchecked:
        raise _NotMeasured(
            "; ".join(
                [f.note or f"{f.url} returned HTTP {f.status}" for f in unclear]
                + list(files.unchecked)
            )
        )
    evidence = "; ".join(f"{f.url} returned HTTP {f.status}" for f in files.sitemaps)
    return ctx.make("SEO_NO_SITEMAP", files.sitemaps[0].url, evidence)


def _no_robots(ctx):
    robots = ctx.files().robots
    if robots.status is None:
        raise _NotMeasured(robots.note)
    if robots.status not in _NOT_FOUND:
        if 200 <= robots.status < 300:
            return None
        raise _NotMeasured(f"{robots.url} returned HTTP {robots.status}")
    return ctx.make("SEO_NO_ROBOTS", robots.url, f"{robots.url} returned HTTP {robots.status}")


def _noindex_homepage(ctx):
    if ctx.home is None:
        raise _NotMeasured("no readable homepage was stored")
    if ctx.home.doc.robots is None:
        return None
    content, _ = ctx.home.doc.robots
    return ctx.make(
        "SEO_NOINDEX_HOMEPAGE", ctx.home.url,
        f'{ctx.home.url} has a robots meta tag with content="{_short(content, 80)}"',
    )


def _no_canonical(ctx):
    home = ctx.home_measured()
    if home.doc.canonical:
        return None
    return ctx.make("SEO_NO_CANONICAL", home.url, f'No <link rel="canonical"> on {home.url}')


def _no_schema(ctx):
    home = ctx.home_measured()
    pages = [p for p in ctx.pages if p.measured]
    if any(p.doc.has_schema for p in pages):
        return None
    evidence = (
        f"No JSON-LD or schema.org markup on {home.url}"
        + (f" or {len(pages) - 1} other page(s) read" if len(pages) > 1 else "")
    )
    return ctx.make("SEO_NO_SCHEMA", home.url, evidence)


def _no_og_tags(ctx):
    home = ctx.home_measured()
    missing = [name for name, there in (("title", home.doc.og_title), ("image", home.doc.og_image))
               if not there]
    if not missing:
        return None
    tags = " and ".join(f"og:{m}" for m in missing)
    return ctx.make(
        "SEO_NO_OG_TAGS", home.url, f"No {tags} meta tag on {home.url}", missing=" and ".join(missing)
    )


def _thin_content(ctx):
    home = ctx.home_measured()
    if re.split(r"[-_]", home.doc.language)[0] in SEO_UNSPACED_LANGUAGES:
        raise _NotMeasured(f"the page is in '{home.doc.language}', which has no spaces between words")
    if home.word_count >= SEO_THIN_CONTENT_MIN_WORDS:
        return None
    evidence = (
        f"{home.url} has {home.word_count} visible words (fewer than {SEO_THIN_CONTENT_MIN_WORDS})"
    )
    return ctx.make("SEO_THIN_CONTENT", home.url, evidence, words=home.word_count)


def _meta_keywords_stuffed(ctx):
    home = ctx.home_measured()
    terms = home.doc.keywords
    if len(terms) <= SEO_KEYWORDS_MAX_TERMS:
        return None
    shown = ", ".join(_short(t, 25) for t in terms[:3])
    evidence = f'<meta name="keywords"> on {home.url} lists {len(terms)} terms (starting {shown})'
    return ctx.make("SEO_META_KEYWORDS_STUFFED", home.url, evidence, count=len(terms))


def _title_too_broad(ctx):
    home = ctx.home_measured()
    title = home.doc.title
    if not title:
        return None
    separators = len(_SEPARATORS.findall(title))
    if separators < SEO_TITLE_BROAD_MIN_SEPARATORS:
        return None
    evidence = (
        f"Homepage title {_quote(title)} has {separators} separators, so it names "
        f"{separators + 1} or more topics ({home.url})"
    )
    return ctx.make("SEO_TITLE_TOO_BROAD", home.url, evidence, title=_email_quote(title))


# In the order of spec Section 11. SEO_PSI_SEO_SCORE is ticket B3's.
CHECKS = {
    "SEO_MISSING_TITLE": _missing_title,
    "SEO_BAD_TITLE_LENGTH": _bad_title_length,
    "SEO_DUPLICATE_TITLES": _duplicate_titles,
    "SEO_MISSING_META_DESC": _missing_meta_desc,
    "SEO_NO_H1": _no_h1,
    "SEO_MULTIPLE_H1": _multiple_h1,
    "SEO_MISSING_ALT": _missing_alt,
    "SEO_NO_SITEMAP": _no_sitemap,
    "SEO_NO_ROBOTS": _no_robots,
    "SEO_NOINDEX_HOMEPAGE": _noindex_homepage,
    "SEO_NO_CANONICAL": _no_canonical,
    "SEO_NO_SCHEMA": _no_schema,
    "SEO_NO_OG_TAGS": _no_og_tags,
    "SEO_THIN_CONTENT": _thin_content,
    "SEO_META_KEYWORDS_STUFFED": _meta_keywords_stuffed,
    "SEO_TITLE_TOO_BROAD": _title_too_broad,
}


# --- storing -----------------------------------------------------------------


def _store(conn: sqlite3.Connection, audit_id: str, findings: list[SeoFinding]) -> None:
    """Replace this audit's findings for the codes this audit owns, in one transaction.

    Findings has no unique key, so a re-run deletes first. Design findings and
    `SEO_PSI_SEO_SCORE` (ticket B3) are not touched.
    """
    codes = list(CHECKS)
    marks = ", ".join("?" * len(codes))
    now = utc_now()
    try:
        conn.execute(
            f"DELETE FROM findings WHERE audit_id = ? AND category = 'seo' AND code IN ({marks})",
            [audit_id, *codes],
        )
        conn.executemany(
            "INSERT INTO findings (id, audit_id, category, code, severity, page_url, evidence, "
            "email_label, email_detail, created_at) VALUES (?, ?, 'seo', ?, ?, ?, ?, ?, ?, ?)",
            [
                (str(uuid.uuid4()), audit_id, f.code, f.severity, f.page_url, f.evidence,
                 f.email_label, f.email_detail, now)
                for f in findings
            ],
        )
        conn.commit()
    except Exception:
        conn.rollback()
        raise


def run_seo_audit(
    audit_id: str,
    region: Region,
    settings: Settings,
    *,
    http: PageFetcher | None,
    db_path: Path = DB_PATH,
    data_dir: Path = DATA_DIR,
    clock=time.monotonic,
    sleep=time.sleep,
) -> SeoAuditResult:
    """Run every SEO check on an audit's stored pages and store the findings.

    Does not touch the audit's status or error: the caller (B6) owns those. Running it again
    replaces the audit's earlier SEO findings. `http` is the crawler's fetcher, used only for
    robots.txt and sitemaps; with None those two checks are "not measured". Raises ValueError
    for an unknown audit, ConfigError if finding_texts.yaml is unusable, and sqlite3.Error if
    the findings cannot be stored; B6 must catch these (spec Section 17).
    """
    texts = load_finding_texts()
    with closing(connect(db_path)) as conn:
        home, pages, final_url = _load_pages(conn, audit_id, data_dir)

    def fetch_files() -> _SiteFiles:
        if http is None:
            raise _NotMeasured("no fetcher was given")
        if not final_url:
            raise _NotMeasured("the audit has no final URL")
        agent = product_token(settings.app_name)
        return _FileFetcher(
            final_url, http, agent, settings.crawl_time_budget_seconds, clock, sleep
        ).probe()

    ctx = _Context(texts, home, pages, region, fetch_files)
    result = SeoAuditResult(pages_checked=[p.url for p in pages])
    for code, check in CHECKS.items():
        try:
            finding = check(ctx)
        except _NotMeasured as why:
            result.not_measured[code] = str(why)
            logger.info("%s not measured for audit %s: %s", code, audit_id, why)
            continue
        except Exception:
            # One broken check must not stop the others (spec Section 17).
            logger.exception("SEO check %s failed for audit %s", code, audit_id)
            result.failed_checks.append(code)
            continue
        if finding is not None:
            result.findings.append(finding)

    with closing(connect(db_path)) as conn:
        _store(conn, audit_id, result.findings)
    return result
