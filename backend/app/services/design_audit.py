"""Design audit (spec Sections 3, 10, 14.1 and 17): findings about how the site looks and works.

What it reads and does, in short:

- The pages B1 stored, like the SEO audit: only pages stored with content, never a failed,
  blocked or duplicate one. A "missing X" finding (no viewport, no favicon) needs a page that
  was read in full; a page the crawler could not measure (a JavaScript shell) says nothing
  about what is missing from it. Things that are *there* (old jQuery, http:// files on an
  https page, a free email address, a stale copyright year) are proof on any stored page.
- PageSpeed Insights (`pagespeed.py`), for the speed, layout-shift and image-size
  checks, and for the PSI SEO score, which becomes `SEO_PSI_SEO_SCORE` through B2's hook.
  Without a score, those findings are "not measured", never guessed. A run that ended up on
  another domain is not about this site, and counts as not measured.
- A few requests to the site itself, all through `SiteRequester`: the http:// version of the
  homepage, /favicon.ico, and HEAD requests for links and images (capped). Same rules as the
  crawler: robots.txt, one second between requests, nothing off the site, one time budget.
- Two screenshots of the homepage (desktop and mobile), taken out of the PageSpeed answer
  (`screenshot.py`). No answer, or no picture in it, means no screenshot; the audit goes on.
  No browser runs here.

There is at most one finding per code. Re-running replaces this audit's design findings and its
`SEO_PSI_SEO_SCORE` finding, in one transaction, and nothing else. One check that fails is
logged and skipped (spec Section 17). The audit's status and error are the caller's (B6).
"""

import logging
import re
import sqlite3
import time
import uuid
from concurrent.futures import ThreadPoolExecutor
from contextlib import closing
from dataclasses import dataclass, field
from datetime import UTC, date, datetime
from pathlib import Path
from urllib.parse import parse_qs, unquote, urlsplit

from bs4 import BeautifulSoup

from app.config import (
    DESIGN_COPYRIGHT_MAX_AGE_YEARS,
    DESIGN_COPYRIGHT_MIN_YEAR,
    DESIGN_FREE_EMAIL_PROVIDERS,
    DESIGN_HEAVY_IMAGE_BYTES,
    DESIGN_LAYOUT_SHIFT_MAX,
    DESIGN_LAYOUT_TABLES_MIN,
    DESIGN_LINK_CHECK_MAX_IMAGES,
    DESIGN_LINK_CHECK_MAX_LINKS,
    DESIGN_BROKEN_STATUSES,
    DESIGN_OLD_JQUERY_BELOW,
    DESIGN_POOR_LCP_SECONDS,
    DESIGN_SEVERITIES,
    DESIGN_SLOW_MIN_SCORE,
    FindingText,
    Region,
    Settings,
    load_finding_texts,
)
from app.db import DATA_DIR, DB_PATH, connect, utc_now
from app.services import contact_emails
from app.services.crawler import product_token
from app.services.fetcher import PageFetcher
from app.services.page_parser import Link, parse_page
from app.services.pagespeed import (
    PageSpeedClient,
    PsiReport,
    PsiStrategyResult,
    safe_traceback,
)
from app.services.screenshot import (
    DEVICES,
    Staged,
    remove_screenshots,
    safe_audit_id,
    stage,
)
from app.services.seo_audit import SeoFinding, _make, _NotMeasured, _short, psi_seo_finding
from app.services.site_requests import SiteRequester, Unchecked, is_same_site, site_refusal
from app.services.urls import absolute_url, host_of, page_key, strip_www

logger = logging.getLogger("app.design_audit")

PSI_SEO = "SEO_PSI_SEO_SCORE"

_COPYRIGHT_SIGN = re.compile(r"©|\(c\)|copyright", re.IGNORECASE)
_YEAR = re.compile(r"(?<!\d)((?:19|20)\d{2})(?!\d)")
_JQUERY_FILE = re.compile(r"^jquery[-.](\d+)\.(\d+)(?:\.(\d+))?(?:\.min)?\.js$")
_JQUERY_PLAIN = re.compile(r"^jquery(?:\.min)?\.js$")
_JQUERY_PATH = re.compile(r"/jquery/(\d+)\.(\d+)(?:\.(\d+))?/")
# WordPress's own copy, and the form it writes the version in ("1.12.4", "1.12.4-wp").
_WP_JQUERY = re.compile(r"/wp-includes/js/jquery/jquery(?:\.min)?\.js$")
_WP_VERSION = re.compile(r"(\d+)\.(\d+)\.(\d+)(?:-wp)?")
_ICON_RELS = {"icon", "apple-touch-icon", "apple-touch-icon-precomposed"}
# Tags whose address is loaded as part of the page (an <a> only links, so it doesn't count).
_ASSET_ATTRIBUTES = (
    ("img", "src"), ("img", "data-src"), ("script", "src"), ("iframe", "src"),
    ("source", "src"), ("audio", "src"), ("video", "src"), ("video", "poster"),
    ("embed", "src"), ("object", "data"), ("track", "src"),
)
_ASSET_LINK_RELS = {"stylesheet", "icon", "preload", "prefetch", "modulepreload",
                    "apple-touch-icon"}
_LAYOUT_TABLE_ATTRIBUTES = ("cellpadding", "cellspacing", "bgcolor", "width")
DEVICES_PSI = ("mobile", "desktop")


# --- results -----------------------------------------------------------------


@dataclass
class DesignAuditResult:
    # The design findings, and SEO_PSI_SEO_SCORE when PageSpeed's SEO score is low.
    findings: list[SeoFinding] = field(default_factory=list)
    failed_checks: list[str] = field(default_factory=list)  # raised an error: logged, skipped
    # code -> why it could not be checked. Nothing is reported for these, never a guess.
    not_measured: dict[str, str] = field(default_factory=dict)
    # code -> what part was checked, when a check had to stop early (the cap, the time budget)
    partial: dict[str, str] = field(default_factory=dict)
    pages_checked: list[str] = field(default_factory=list)
    pagespeed: dict[str, int | None] = field(default_factory=dict)  # mobile, desktop
    screenshots: dict[str, str | None] = field(default_factory=dict)  # path under data/, or None
    screenshot_errors: dict[str, str] = field(default_factory=dict)


# --- one stored page, read ---------------------------------------------------


@dataclass
class _Doc:
    has_viewport: bool
    has_icon_link: bool
    http_assets: list[str]
    footer_texts: list[str]
    jquery: list[tuple[str, int, str]]  # (version, major, script address)
    flash: int
    marquee: int
    font: int
    layout_tables: int
    emails: list[tuple[str, int]]  # (address, where it is: see contact_emails)
    is_contact_page: bool
    links: tuple[Link, ...]
    images: list[str]


def _version(match: re.Match) -> tuple[str, int]:
    parts = [p for p in match.groups() if p is not None]
    return ".".join(parts), int(parts[0])


def _jquery_version(src: str) -> tuple[str, int] | None:
    """The jQuery version a script's address states, or None if it is not certain.

    Trusted: the file name (jquery-3.6.0.min.js), a /jquery/3.6.0/ folder, and `ver=` on
    WordPress's own /wp-includes/js/jquery/ file. No other query parameter is a version: they
    are mostly cache busters and theme or site versions.
    """
    try:
        parts = urlsplit(src)
    except ValueError:
        return None
    path = unquote(parts.path).lower()
    name = path.rsplit("/", 1)[-1]
    if found := _JQUERY_FILE.match(name):
        return _version(found)
    if not _JQUERY_PLAIN.match(name):
        return None  # jQuery UI, a plugin, "latest"
    if found := _JQUERY_PATH.search(path):
        return _version(found)
    if _WP_JQUERY.search(path):
        stated = set(parse_qs(parts.query).get("ver", []))
        if len(stated) == 1 and (found := _WP_VERSION.fullmatch(stated.pop())):
            return _version(found)
    return None


def _visible_text(element) -> str:
    skip = ("script", "style", "noscript", "template")
    words = (s for s in element.strings if s.parent.name not in skip)
    return " ".join(" ".join(words).split())


def _is_flash(tag) -> bool:
    values = [tag.get(a) or "" for a in ("data", "src", "movie", "type", "classid")]
    values += [p.get("value") or "" for p in tag.find_all("param")]
    joined = " ".join(values).lower()
    return ".swf" in joined or "shockwave-flash" in joined or "d27cdb6e" in joined


def _is_layout_table(table) -> bool:
    if table.find("th"):
        return False  # headings: this is data
    if table.find("table") or table.find_parent("table"):
        return True  # tables inside tables are for positioning
    return any(table.get(a) for a in _LAYOUT_TABLE_ATTRIBUTES) or table.get("border") == "0"


def _parse(html: str, url: str) -> _Doc:
    soup = BeautifulSoup(html, "lxml")
    base_tag = soup.find("base", href=True)
    base = (absolute_url(url, base_tag["href"]) or url) if base_tag else url

    def resolve(value) -> str | None:
        return absolute_url(base, value) if isinstance(value, str) else None

    has_viewport = soup.find("meta", attrs={"name": re.compile(r"^viewport$", re.I)}) is not None
    icon_links = [
        link for link in soup.find_all("link", href=True)
        if _ICON_RELS & {r.lower() for r in (link.get("rel") or [])} and link["href"].strip()
    ]

    assets: list[str] = []
    for name, attribute in _ASSET_ATTRIBUTES:
        for tag in soup.find_all(name):
            if address := resolve(tag.get(attribute)):
                assets.append(address)
    for tag in soup.find_all(["img", "source"]):
        for candidate in (tag.get("srcset") or "").split(","):
            if candidate.strip() and (address := resolve(candidate.split()[0])):
                assets.append(address)
    for link in soup.find_all("link", href=True):
        if _ASSET_LINK_RELS & {r.lower() for r in (link.get("rel") or [])}:
            if address := resolve(link["href"]):
                assets.append(address)
    http_assets = [a for a in dict.fromkeys(assets) if a.startswith("http://")]

    jquery = []
    for script in soup.find_all("script", src=True):
        address = resolve(script["src"]) or script["src"]
        if found := _jquery_version(address):
            jquery.append((found[0], found[1], address))
    flash = sum(1 for tag in soup.find_all(["object", "embed"]) if _is_flash(tag))

    images = []
    for tag in soup.find_all("img"):
        size = [str(tag.get(a) or "").strip() for a in ("width", "height")]
        if any(s.isdigit() and int(s) <= 1 for s in size):
            continue  # a tracking pixel
        for attribute in ("src", "data-src"):
            if address := resolve(tag.get(attribute)):
                images.append(address)
    images = list(dict.fromkeys(images))

    footers = [
        el for el in soup.find_all(True)
        if el.name == "footer" or el.get("role") == "contentinfo"
        or re.search("footer", " ".join([el.get("id") or "", *(el.get("class") or [])]), re.I)
    ]
    footer_texts = [t for t in (_visible_text(el) for el in footers) if t]

    tables = sum(1 for table in soup.find_all("table") if _is_layout_table(table))
    marquee = len(soup.find_all("marquee"))
    font = len(soup.find_all("font"))
    body = soup.body or soup
    body_text = _visible_text(body)
    if not footer_texts and body_text:
        footer_texts = [body_text[-400:]]  # no footer element: the end of the page
    return _Doc(
        has_viewport=has_viewport,
        has_icon_link=bool(icon_links),
        http_assets=http_assets,
        footer_texts=footer_texts,
        jquery=jquery,
        flash=flash,
        marquee=marquee,
        font=font,
        layout_tables=tables,
        emails=contact_emails.find_emails(soup),
        is_contact_page=contact_emails.is_contact_page(
            url,
            soup.title.get_text() if soup.title else "",
            [h.get_text(" ") for h in soup.find_all("h1")],
        ),
        links=parse_page(html, url).links,
        images=images,
    )


@dataclass
class _Page:
    url: str
    measured: bool  # the whole page was read, so a missing tag is really missing
    doc: _Doc


@dataclass(frozen=True)
class _Row:
    url: str
    http_status: int | None
    blocked: bool


def _eligible(row: sqlite3.Row) -> bool:
    return not row["blocked"] and not row["fetch_error"] and bool(row["raw_html_path"])


def _load(conn: sqlite3.Connection, audit_id: str, data_dir: Path):
    """(homepage, usable pages with the homepage first, every stored row, final URL, domain)."""
    audit = conn.execute(
        "SELECT final_url, domain FROM audits WHERE id = ?", [audit_id]
    ).fetchone()
    if audit is None:
        raise ValueError(f"No audit with id {audit_id!r}")
    rows = conn.execute(
        "SELECT * FROM pages WHERE audit_id = ? ORDER BY created_at, rowid", [audit_id]
    ).fetchall()
    final_url = audit["final_url"]
    home_row = next((r for r in rows if r["url"] == final_url), None)
    if home_row is None and rows and not final_url:
        home_row = rows[0]
    pages, home = [], None
    for row in rows:
        if not _eligible(row):
            continue
        try:
            html = (data_dir / row["raw_html_path"]).read_text(encoding="utf-8", errors="replace")
            doc = _parse(html, row["url"])
        except Exception:
            logger.warning("Could not read the stored page %s", row["url"], exc_info=True)
            continue
        measured = row["fetched_via"] == "httpx" and row["word_count"] is not None
        page = _Page(row["url"], measured, doc)
        if home_row is not None and row["id"] == home_row["id"]:
            home = page
            pages.insert(0, page)
        else:
            pages.append(page)
    stored = [_Row(r["url"], r["http_status"], bool(r["blocked"])) for r in rows]
    return home, pages, stored, final_url, audit["domain"]


# --- what the checks share ---------------------------------------------------


class _Context:
    def __init__(self, texts, home, pages, rows, final_url, domain, psi, today,
                 requester_factory) -> None:
        self.texts: dict[str, FindingText] = texts
        self.home = home
        self.pages = pages
        self.rows = rows
        self.final_url = final_url
        self.domain = strip_www(domain or host_of(final_url or ""))
        self.psi: PsiReport | None = psi
        self.today = today
        self._requester_factory = requester_factory
        self._requester: SiteRequester | None = None
        self.partial: dict[str, str] = {}

    def make(self, code: str, page_url: str, evidence: str, **values) -> SeoFinding:
        return _make(self.texts, code, page_url, evidence, **values)

    def home_measured(self) -> _Page:
        if self.home is None:
            raise _NotMeasured("no readable homepage was stored")
        if not self.home.measured:
            raise _NotMeasured("the homepage needs JavaScript, so its contents were not measured")
        return self.home

    def requester(self) -> SiteRequester:
        if self._requester is None:
            self._requester = self._requester_factory()
        return self._requester

    def any_pages(self) -> list[_Page]:
        if not self.pages:
            raise _NotMeasured("no page was stored")
        return self.pages


def _is_broken(status: int | None) -> bool:
    """Only a definite "gone" answer (404, 410) is proof; anything else is no finding."""
    return status in DESIGN_BROKEN_STATUSES


def _figure(value: float, limit: float, digits: int) -> str:
    """`value` with enough decimals that, once it is over `limit`, it never reads as at or under it."""
    for places in range(digits, digits + 4):
        text = f"{value:.{places}f}"
        if value <= limit or float(text) > limit:
            return text
    return repr(value)


# --- PageSpeed checks --------------------------------------------------------


def _psi_run(ctx: _Context, strategy: str) -> PsiStrategyResult:
    if ctx.psi is None:
        raise _NotMeasured("PageSpeed was not run")
    result = ctx.psi.results.get(strategy)
    if result is None:
        raise _NotMeasured(ctx.psi.why_not(strategy))
    return result


def _slow(ctx: _Context, strategy: str, code: str):
    result = _psi_run(ctx, strategy)
    if result.performance is None or result.performance >= DESIGN_SLOW_MIN_SCORE:
        return None
    url = ctx.psi.url
    evidence = f"PageSpeed Insights {strategy} performance score for {url}: {result.performance}/100"
    return ctx.make(code, url, evidence, score=result.performance)


def _slow_mobile(ctx):
    return _slow(ctx, "mobile", "DESIGN_SLOW_MOBILE")


def _slow_desktop(ctx):
    return _slow(ctx, "desktop", "DESIGN_SLOW_DESKTOP")


def _poor_lcp(ctx):
    result = _psi_run(ctx, "mobile")
    if result.lcp_seconds is None:
        raise _NotMeasured("PageSpeed gave no Largest Contentful Paint time for mobile")
    if result.lcp_seconds <= DESIGN_POOR_LCP_SECONDS:
        return None
    url = ctx.psi.url
    seconds = _figure(result.lcp_seconds, DESIGN_POOR_LCP_SECONDS, 1)
    evidence = (
        f"Largest Contentful Paint on mobile for {url}: {seconds}s "
        f"(poor above {DESIGN_POOR_LCP_SECONDS}s)"
    )
    return ctx.make("DESIGN_POOR_LCP", url, evidence, seconds=seconds)


def _layout_shift(ctx):
    measured = {
        s: r.cls for s, r in (ctx.psi.results if ctx.psi else {}).items() if r.cls is not None
    }
    if not measured:
        if ctx.psi is None:
            raise _NotMeasured("PageSpeed was not run")
        raise _NotMeasured(
            ctx.psi.why_not("mobile") if not ctx.psi.results else "PageSpeed gave no layout shift value"
        )
    device, worst = max(measured.items(), key=lambda item: item[1])
    if worst <= DESIGN_LAYOUT_SHIFT_MAX:
        return None
    url = ctx.psi.url
    value = _figure(worst, DESIGN_LAYOUT_SHIFT_MAX, 2)
    evidence = (
        f"Cumulative Layout Shift on {device} for {url}: {value} "
        f"(flagged above {DESIGN_LAYOUT_SHIFT_MAX})"
    )
    return ctx.make("DESIGN_LAYOUT_SHIFT", url, evidence, cls=value, device=device)


def _heavy_images(ctx):
    if ctx.psi is None:
        raise _NotMeasured("PageSpeed was not run")
    sizes: dict[str, int] = {}
    known = False
    for result in ctx.psi.results.values():
        if result.images is not None:
            known = True
            for address, size in result.images:
                sizes[address] = max(size, sizes.get(address, 0))
    if not known:
        raise _NotMeasured(
            ctx.psi.why_not("mobile") if not ctx.psi.results
            else "PageSpeed gave no list of the images loaded"
        )
    heavy = sorted(((s, a) for a, s in sizes.items() if s > DESIGN_HEAVY_IMAGE_BYTES), reverse=True)
    if not heavy:
        return None
    limit_kb = DESIGN_HEAVY_IMAGE_BYTES // 1024
    shown = ", ".join(f"{_short(a, 90)} ({-(-s // 1024)} KB)" for s, a in heavy[:3])  # rounded up: never "500 KB" for "over 500 KB"
    more = f" and {len(heavy) - 3} more" if len(heavy) > 3 else ""
    evidence = f"{len(heavy)} image(s) over {limit_kb} KB on {ctx.psi.url}: {shown}{more}"
    return ctx.make(
        "DESIGN_HEAVY_IMAGES", ctx.psi.url, evidence, count=len(heavy), limit_kb=limit_kb
    )


def _no_viewport(ctx):
    home = ctx.home_measured()
    if home.doc.has_viewport:
        return None
    return ctx.make("DESIGN_NO_VIEWPORT", home.url, f'No <meta name="viewport"> on {home.url}')


def _no_https(ctx):
    final = ctx.final_url
    if not final:
        raise _NotMeasured("the audit has no final URL")
    parts = urlsplit(final)
    if parts.scheme == "http":
        return ctx.make("DESIGN_NO_HTTPS", final, f"The site's final address is {final}, not https")
    if parts.port not in (None, 443):
        raise _NotMeasured("the site uses a non-standard port, so its http:// version was not tested")
    requester = ctx.requester()
    start = f"http://{parts.hostname}/"

    def secure(target: str) -> bool:
        return urlsplit(target).scheme == "https" and requester.same_site(target)

    try:
        answer = requester.follow("GET", start, stop_at=secure)
    except Unchecked as why:
        raise _NotMeasured(f"the http:// version could not be tested: {why.reason}") from why
    if answer.redirect_to:
        return None  # http:// leads to https://
    if not 200 <= answer.status < 300:
        raise _NotMeasured(f"{answer.url} answered HTTP {answer.status}")
    evidence = f"{start} answers HTTP {answer.status} over http, with no redirect to https"
    if answer.url != start:
        evidence = f"{start} leads to {answer.url}, which answers HTTP {answer.status} over http"
    return ctx.make("DESIGN_NO_HTTPS", start, evidence)


def _mixed_content(ctx):
    pages = [p for p in ctx.any_pages() if p.url.startswith("https://")]
    if not pages:
        raise _NotMeasured("no https page was stored")
    bad = [p for p in pages if p.doc.http_assets]
    if not bad:
        return None
    first = bad[0]
    total = sum(len(p.doc.http_assets) for p in bad)
    shown = ", ".join(_short(a, 90) for a in first.doc.http_assets[:3])
    others = f"; also on {len(bad) - 1} other page(s)" if len(bad) > 1 else ""
    evidence = f"{first.url} loads {len(first.doc.http_assets)} file(s) over http: {shown}{others}"
    return ctx.make("DESIGN_MIXED_CONTENT", first.url, evidence, count=total)


_YEARS_AFTER_SIGN = re.compile(
    r"^[^\d+]{0,25}?((?:(?:19|20)\d{2}\s*[-–—,/]\s*)*(?:19|20)\d{2})(?!\d)"
)
_YEAR_BEFORE_SIGN = re.compile(r"(?<!\d)((?:19|20)\d{2})[^\d+]{0,6}$")


def _copyright_year(texts: list[str], newest: int) -> tuple[int, str] | None:
    """The latest year written as a copyright year: next to a (c) sign, not a number elsewhere
    in the footer (a phone number, a founding year)."""
    best: tuple[int, str] | None = None
    for text in texts:
        for sign in _COPYRIGHT_SIGN.finditer(text):
            after = _YEARS_AFTER_SIGN.match(text[sign.end(): sign.end() + 45])
            before = _YEAR_BEFORE_SIGN.search(text[max(0, sign.start() - 12): sign.start()])
            years = _YEAR.findall(after.group(1)) if after else []
            years += [before.group(1)] if before else []
            for found in years:
                year = int(found)
                if DESIGN_COPYRIGHT_MIN_YEAR <= year <= newest and (best is None or year > best[0]):
                    best = (year, _short(text[sign.start(): sign.end() + 25], 50))
    return best


def _old_copyright(ctx):
    pages = ctx.any_pages()
    this_year = ctx.today().year
    for page in pages:  # the homepage first
        found = _copyright_year(page.doc.footer_texts, this_year + 1)
        if found is None:
            continue
        year, snippet = found
        if year > this_year - DESIGN_COPYRIGHT_MAX_AGE_YEARS:
            return None
        evidence = f'Footer of {page.url} says "{snippet}"; the current year is {this_year}'
        return ctx.make("DESIGN_OLD_COPYRIGHT", page.url, evidence, year=year)
    return None  # no year in any footer, as when a script writes it: nothing to say


def _finish_listing(broken: list[tuple[str, int, str]], what: str) -> tuple[str, str]:
    """(evidence, page where the first one is linked) for broken links or images."""
    shown = "; ".join(f"{_short(u, 100)} (HTTP {s}, on {p})" for u, s, p in broken[:3])
    more = f" and {len(broken) - 3} more" if len(broken) > 3 else ""
    return f"{len(broken)} broken {what}: {shown}{more}", broken[0][2]


def _head_check(ctx, code, candidates, cap, *, offsite=0, what):
    """HEAD the first `cap` of (address, linked-from) pairs. (broken, checked) or NotMeasured."""
    broken: list[tuple[str, int, str]] = []
    checked = 0
    stopped = ""
    if candidates:
        requester = ctx.requester()  # _NotMeasured without a fetcher
        for address, source in candidates:
            if checked >= cap:
                break
            try:
                answer = requester.follow("HEAD", address)
            except Unchecked as why:
                if why.kind == "budget":
                    stopped = why.reason
                    break
                continue  # refused, disallowed or failed: nothing is claimed about it
            checked += 1
            if _is_broken(answer.status):
                broken.append((address, answer.status, source))
    notes = []
    if candidates and checked < len(candidates):
        notes.append(f"checked {checked} of {len(candidates)} {what}")
        if stopped:
            notes[-1] += f" ({stopped})"
    if offsite:
        notes.append(f"{offsite} {what} on other domains were not checked")
    if notes:
        ctx.partial[code] = "; ".join(notes)
    return broken, checked


def _broken_links(ctx):
    pages = ctx.any_pages()
    seen = {page_key(p.url) for p in pages}
    crawled = {page_key(r.url): r for r in ctx.rows if r.http_status is not None}
    broken: list[tuple[str, int, str]] = []
    candidates: list[tuple[str, str]] = []
    for page in pages:
        for link in page.doc.links:
            key = page_key(link.url)
            if key in seen:
                continue
            seen.add(key)
            if site_refusal(ctx.domain, link.url):
                continue
            row = crawled.get(key)
            if row is not None:  # the crawler already asked: no need to ask again
                if not row.blocked and _is_broken(row.http_status):
                    broken.append((link.url, row.http_status, page.url))
                continue
            candidates.append((link.url, page.url))
    if candidates:
        try:
            asked, _ = _head_check(
                ctx, "DESIGN_BROKEN_LINKS", candidates, DESIGN_LINK_CHECK_MAX_LINKS,
                what="internal links",
            )
        except _NotMeasured:
            if not broken:  # nothing from the crawl either
                raise
            ctx.partial["DESIGN_BROKEN_LINKS"] = "links the crawler did not visit were not checked"
        else:
            broken += asked
    if not broken:
        return None
    evidence, linked_from = _finish_listing(broken, "internal link(s)")
    return ctx.make("DESIGN_BROKEN_LINKS", linked_from, evidence, count=len(broken))


def _broken_images(ctx):
    pages = ctx.any_pages()
    seen: set[str] = set()
    candidates: list[tuple[str, str]] = []
    offsite = 0
    for page in pages:
        for address in page.doc.images:
            key = page_key(address)
            if key in seen:
                continue
            seen.add(key)
            if site_refusal(ctx.domain, address):
                offsite += 1
            else:
                candidates.append((address, page.url))
    if not candidates:
        if offsite:
            ctx.partial["DESIGN_BROKEN_IMAGES"] = f"{offsite} images on other domains were not checked"
        return None
    broken, _ = _head_check(
        ctx, "DESIGN_BROKEN_IMAGES", candidates, DESIGN_LINK_CHECK_MAX_IMAGES,
        offsite=offsite, what="images",
    )
    if not broken:
        return None
    evidence, found_on = _finish_listing(broken, "image(s)")
    return ctx.make("DESIGN_BROKEN_IMAGES", found_on, evidence, count=len(broken))


def _outdated_tech(ctx):
    pages = ctx.any_pages()
    parts: list[tuple[str, str, str]] = []  # (short name, evidence, page)
    for page in pages:
        doc = page.doc
        for version, major, script in doc.jquery:
            if major < DESIGN_OLD_JQUERY_BELOW:
                parts.append((f"jQuery {version}", f"jQuery {version} ({_short(script, 90)})", page.url))
                break
        if doc.flash:
            parts.append(("Flash", f"{doc.flash} Flash object(s)", page.url))
        if doc.marquee:
            parts.append(("marquee tags", f"{doc.marquee} <marquee> tag(s)", page.url))
        if doc.font:
            parts.append(("font tags", f"{doc.font} <font> tag(s)", page.url))
        if doc.layout_tables >= DESIGN_LAYOUT_TABLES_MIN:
            parts.append(("table layouts", f"{doc.layout_tables} layout table(s)", page.url))
    if not parts:
        return None
    order = ("Flash", "jQuery", "marquee", "font", "table")
    parts.sort(key=lambda p: next((i for i, o in enumerate(order) if p[0].startswith(o)), 9))
    what, _, first_page = parts[0]
    seen_text: set[str] = set()
    items = []
    for _, text, page_url in parts:
        if text not in seen_text:
            seen_text.add(text)
            items.append(f"{text} on {page_url}")
    evidence = "Outdated technology: " + "; ".join(items[:5])
    return ctx.make("DESIGN_OUTDATED_TECH", first_page, evidence, what=what)


def _no_favicon(ctx):
    home = ctx.home_measured()
    if home.doc.has_icon_link:
        return None
    parts = urlsplit(home.url)
    address = f"{parts.scheme}://{parts.netloc}/favicon.ico"
    try:
        answer = ctx.requester().follow("HEAD", address)
    except Unchecked as why:
        raise _NotMeasured(f"/favicon.ico could not be checked: {why.reason}") from why
    kind = answer.content_type
    served = 200 <= answer.status < 300
    if served and not kind.startswith(("text/", "application/json")):
        return None  # an image, or at least not a web page standing in for one
    if not served and answer.status not in (404, 410):
        raise _NotMeasured(f"{address} returned HTTP {answer.status}")
    said = f"HTTP {answer.status}" + (f" ({kind}, not an image)" if served else "")
    evidence = f'No <link rel="icon"> on {home.url}, and {address} returned {said}'
    return ctx.make("DESIGN_NO_FAVICON", home.url, evidence)


_WHERE_IT_IS = {
    contact_emails.CONTACT_PAGE: "is on the contact page",
    contact_emails.FOOTER: "is in the footer of",
    contact_emails.HEADER: "is in the header of",
    contact_emails.ADDRESS: "is in the address block of",
    contact_emails.BLOCK: "is in a contact section of",
    contact_emails.LABEL: "is given as a contact address on",
    contact_emails.DATA: "is the business email in the structured data of",
}


def _free_email(ctx):
    """A free address the site presents as its contact (see contact_emails)."""
    found: dict[str, tuple[int, str]] = {}  # address -> (where it is, page)
    for page in ctx.any_pages():
        for email, where in page.doc.emails:
            if email.rsplit("@", 1)[1] not in DESIGN_FREE_EMAIL_PROVIDERS:
                continue
            if page.doc.is_contact_page:
                where = contact_emails.CONTACT_PAGE
            elif where == contact_emails.PAGE:
                continue  # just on the page: not presented as the contact
            if email not in found or where < found[email][0]:
                found[email] = (where, page.url)
    if not found:
        return None
    email, *others = sorted(found, key=lambda e: found[e][0])  # the clearest case first
    where, page_url = found[email]
    provider = DESIGN_FREE_EMAIL_PROVIDERS[email.rsplit("@", 1)[1]]
    more = f"; also found: {', '.join(others[:2])}" if others else ""
    evidence = f"{email} {_WHERE_IT_IS[where]} {page_url}{more}"
    return ctx.make("DESIGN_FREE_EMAIL_ON_SITE", page_url, evidence, provider=provider)


# In the order of spec Section 10.
CHECKS = {
    "DESIGN_SLOW_MOBILE": _slow_mobile,
    "DESIGN_SLOW_DESKTOP": _slow_desktop,
    "DESIGN_POOR_LCP": _poor_lcp,
    "DESIGN_LAYOUT_SHIFT": _layout_shift,
    "DESIGN_NO_VIEWPORT": _no_viewport,
    "DESIGN_NO_HTTPS": _no_https,
    "DESIGN_MIXED_CONTENT": _mixed_content,
    "DESIGN_OLD_COPYRIGHT": _old_copyright,
    "DESIGN_BROKEN_LINKS": _broken_links,
    "DESIGN_BROKEN_IMAGES": _broken_images,
    "DESIGN_HEAVY_IMAGES": _heavy_images,
    "DESIGN_OUTDATED_TECH": _outdated_tech,
    "DESIGN_NO_FAVICON": _no_favicon,
    "DESIGN_FREE_EMAIL_ON_SITE": _free_email,
}
_NEEDS_PAGESPEED = {
    "DESIGN_SLOW_MOBILE", "DESIGN_SLOW_DESKTOP", "DESIGN_POOR_LCP", "DESIGN_LAYOUT_SHIFT",
    "DESIGN_HEAVY_IMAGES",
}


# --- storing -----------------------------------------------------------------


def _store(
    conn: sqlite3.Connection,
    audit_id: str,
    findings: list[SeoFinding],
    scores: dict[str, int | None],
) -> None:
    """Replace this audit's design findings and its PSI SEO finding, in one transaction.

    The audit's PageSpeed scores are saved with them (None = not measured), and the screenshot
    paths are cleared: they are set again once this run's files are in place. The SEO audit's
    other findings are not touched.
    """
    now = utc_now()
    try:
        conn.execute(
            "DELETE FROM findings WHERE audit_id = ? AND (category = 'design' OR code = ?)",
            [audit_id, PSI_SEO],
        )
        conn.executemany(
            "INSERT INTO findings (id, audit_id, category, code, severity, page_url, evidence, "
            "email_label, email_detail, created_at) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
            [
                (str(uuid.uuid4()), audit_id, "design" if f.code in DESIGN_SEVERITIES else "seo",
                 f.code, f.severity, f.page_url, f.evidence, f.email_label, f.email_detail, now)
                for f in findings
            ],
        )
        updated = conn.execute(
            "UPDATE audits SET pagespeed_mobile = ?, pagespeed_desktop = ?, "
            "screenshot_desktop_path = NULL, screenshot_mobile_path = NULL, updated_at = ? "
            "WHERE id = ?",
            [scores.get("mobile"), scores.get("desktop"), now, audit_id],
        ).rowcount
        if not updated:
            raise sqlite3.DatabaseError(f"audit {audit_id} disappeared while it was audited")
        conn.commit()
    except Exception:
        conn.rollback()
        raise


# --- screenshots -------------------------------------------------------------


def _stage_screenshots(report, result, audit_id, data_dir, staged: list[Staged]) -> None:
    """Write the pictures PageSpeed sent under temporary names, adding each to `staged` (which
    the caller discards whatever happens next). Missing ones are explained."""
    for device in DEVICES:
        run = report.results.get(device) if report else None
        if run is None:
            why = report.why_not(device) if report else "PageSpeed was not run"
            result.screenshot_errors[device] = why
            continue
        if run.screenshot is None:
            result.screenshot_errors[device] = "PageSpeed sent no screenshot"
        for image, full in ((run.screenshot, False), (run.full_screenshot, True)):
            if image is None:
                continue
            try:
                staged.append(stage(data_dir, audit_id, device, image, full=full))
            except Exception as exc:  # a picture is never worth losing the audit for
                logger.warning("Could not save a %s screenshot", device, exc_info=True)
                if not full:
                    reason = getattr(exc, "strerror", None) or type(exc).__name__
                    result.screenshot_errors[device] = (
                        f"the {device} screenshot could not be saved ({reason})"
                    )


def _publish_screenshots(conn, staged, result, audit_id, data_dir) -> None:
    """Put this run's pictures in place, then name them in the audit row.

    Called after the audit is stored, while the row names no picture: so at no moment does it
    point at a file that is missing or being replaced.
    """
    result.screenshots = dict.fromkeys(DEVICES)
    for device in DEVICES:
        remove_screenshots(data_dir, audit_id, device)
    for picture in staged:
        try:
            picture.publish()
        except OSError as exc:
            logger.warning("Could not save a %s screenshot", picture.device, exc_info=True)
            if not picture.full:
                result.screenshot_errors[picture.device] = (
                    f"the {picture.device} screenshot could not be saved ({exc.strerror})"
                )
            continue
        if not picture.full:
            result.screenshots[picture.device] = picture.relative
    try:
        conn.execute(
            "UPDATE audits SET screenshot_desktop_path = ?, screenshot_mobile_path = ? "
            "WHERE id = ?",
            [result.screenshots["desktop"], result.screenshots["mobile"], audit_id],
        )
        conn.commit()
    except sqlite3.Error:
        # The findings are stored; only the pictures are left unnamed (spec Section 17).
        conn.rollback()
        logger.exception("Could not record the screenshots of audit %s", audit_id)
        for device, path in result.screenshots.items():
            if path:
                result.screenshot_errors[device] = "the screenshot could not be recorded"
        result.screenshots = dict.fromkeys(DEVICES)


def _about_this_site(report: PsiReport | None, domain: str) -> PsiReport | None:
    """Without the runs that ended up elsewhere: their numbers and picture are not this site's."""
    if report is None:
        return None
    kept = PsiReport(report.url, errors=dict(report.errors))
    for strategy, run in report.results.items():
        problems = (_why_elsewhere(domain, url) for url in run.final_urls)
        why = next((p for p in problems if p), None)
        if not run.final_urls:
            why = "PageSpeed did not say which page it measured"
        if why is None:
            kept.results[strategy] = run
        else:
            kept.errors[strategy] = why
            logger.warning("PageSpeed %s not used: %s", strategy, why)
    return kept


def _why_elsewhere(domain: str, url: str) -> str | None:
    """Why `url`, where PageSpeed says it ended up, is not this site; None if it is."""
    try:
        urlsplit(url).port  # raises for a port that is not a number
        if is_same_site(domain, url):
            return None
        where = host_of(url) or "an unusable address"
    except ValueError:
        return "PageSpeed named a final address that cannot be read"
    return f"PageSpeed ended up on {where}, which is not this site"


def _today() -> date:
    return datetime.now(UTC).date()


def build_pagespeed(settings: Settings) -> PageSpeedClient:
    """The real client. Without PAGESPEED_API_KEY every strategy is "not measured"."""
    return PageSpeedClient(settings.pagespeed_api_key.get_secret_value())


def run_design_audit(
    audit_id: str,
    region: Region,
    settings: Settings,
    *,
    http: PageFetcher | None,
    pagespeed: PageSpeedClient | None = None,
    psi: PsiReport | None = None,
    db_path: Path = DB_PATH,
    data_dir: Path = DATA_DIR,
    clock=time.monotonic,
    sleep=time.sleep,
    today=_today,
) -> DesignAuditResult:
    """Run every design check on an audit's stored pages and store the findings.

    `http` is the crawler's fetcher (the checks that ask the site something are "not measured"
    without it). PageSpeed is `psi` if the caller already measured (B6 may start it while the
    crawl runs), else measured here with `pagespeed`; with neither, its checks are "not
    measured". The screenshots come with it. `today` is the date the copyright year is
    compared with. Does not touch the audit's status or error: the caller (B6) owns those.
    Raises ValueError for an unknown audit, ConfigError if finding_texts.yaml is unusable, and
    sqlite3.Error if the results cannot be stored; B6 must catch these (spec Section 17).
    """
    safe_audit_id(audit_id)
    texts = load_finding_texts()
    with closing(connect(db_path)) as conn:
        home, pages, rows, final_url, domain = _load(conn, audit_id, data_dir)
    agent = product_token(settings.app_name)

    def requester() -> SiteRequester:
        if http is None:
            raise _NotMeasured("no fetcher was given")
        if not final_url:
            raise _NotMeasured("the audit has no final URL")
        polite = SiteRequester(
            final_url, http, agent, settings.crawl_time_budget_seconds, clock, sleep
        )
        try:
            polite.check(final_url)  # the site's own robots.txt first: its Crawl-delay covers all
        except Unchecked:
            pass  # every request is checked again, and refused if it must be
        return polite

    result = DesignAuditResult(pages_checked=[p.url for p in pages])
    pool = ThreadPoolExecutor(max_workers=1)
    pending = None
    try:
        if psi is None and pagespeed is not None and final_url:
            pending = pool.submit(pagespeed.measure, final_url)  # while the rest goes on
        elif psi is None and pagespeed is not None:
            psi = PsiReport("", errors={s: "the audit has no final URL" for s in DEVICES_PSI})

        ctx = _Context(texts, home, pages, rows, final_url, domain, psi, today, requester)

        for code, check in CHECKS.items():
            if code in _NEEDS_PAGESPEED:
                continue
            _run_check(ctx, code, check, result, audit_id)
        if pending is not None:
            try:
                ctx.psi = pending.result()
            except Exception as exc:
                logger.error("PageSpeed failed unexpectedly for audit %s (%s)\n%s",
                             audit_id, type(exc).__name__, safe_traceback(exc))
                ctx.psi = PsiReport(final_url or "", errors={s: "PageSpeed failed" for s in DEVICES_PSI})
        ctx.psi = _about_this_site(ctx.psi, ctx.domain)
        for code, check in CHECKS.items():
            if code in _NEEDS_PAGESPEED:
                _run_check(ctx, code, check, result, audit_id)
        _psi_seo(ctx, result, audit_id)
    finally:
        pool.shutdown(wait=True)

    order = {code: i for i, code in enumerate([*CHECKS, PSI_SEO])}
    result.findings.sort(key=lambda f: order[f.code])
    result.partial.update(ctx.partial)
    report = ctx.psi
    result.pagespeed = {
        s: (report.results[s].performance if report and s in report.results else None)
        for s in DEVICES_PSI
    }
    staged: list[Staged] = []
    try:
        _stage_screenshots(report, result, audit_id, data_dir, staged)
        with closing(connect(db_path)) as conn:
            _store(conn, audit_id, result.findings, result.pagespeed)
            _publish_screenshots(conn, staged, result, audit_id, data_dir)
    finally:
        for picture in staged:
            picture.discard()  # nothing to do for one that is in place
    return result


def _run_check(ctx, code, check, result, audit_id) -> None:
    try:
        finding = check(ctx)
    except _NotMeasured as why:
        result.not_measured[code] = str(why)
        logger.info("%s not measured for audit %s: %s", code, audit_id, why)
        return
    except Exception:
        # One broken check must not stop the others (spec Section 17).
        logger.exception("Design check %s failed for audit %s", code, audit_id)
        result.failed_checks.append(code)
        return
    if finding is not None:
        result.findings.append(finding)


def _psi_seo(ctx, result, audit_id) -> None:
    """SEO_PSI_SEO_SCORE, through B2's hook: mobile's score, else desktop's."""
    report = ctx.psi
    try:
        for strategy in DEVICES_PSI:
            run = report.results.get(strategy) if report else None
            if run is not None and run.seo is not None:
                finding = psi_seo_finding(run.seo, report.url, strategy)
                if finding is not None:
                    result.findings.append(finding)
                return
        if report is None:
            why = "PageSpeed was not run"
        elif not report.results:
            why = report.why_not("mobile")
        else:
            why = "PageSpeed gave no SEO score"
        result.not_measured[PSI_SEO] = why
    except Exception:
        logger.exception("The PageSpeed SEO check failed for audit %s", audit_id)
        result.failed_checks.append(PSI_SEO)
