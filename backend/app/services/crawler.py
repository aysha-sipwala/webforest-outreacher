"""Crawl one website politely and store its pages (spec Sections 3, 4, 8 and 17).

What a stored page means, for the tickets that read it:

- `raw_html_path` is only ever the site's own HTML, from a successful response.
  NULL means there is nothing to check: don't report anything about that page.
  `fetch_error` says why.
- `fetched_via='tinyfish'` means the page was a JavaScript shell. The raw file's
  <head> is real, but its body is not what visitors see. TinyFish's text is at
  `rendered_html_path`; it is cleaned, so a tag missing from it proves nothing.
- `h1_count` and `word_count` are NULL when they could not be measured.

A blocked page is recorded and left alone: no other fetcher is tried.

Paths are relative to the data folder.
"""

import hashlib
import json
import logging
import sqlite3
import time
import uuid
from contextlib import closing, contextmanager, suppress
from dataclasses import dataclass, field
from pathlib import Path
from urllib.parse import unquote, urlsplit

from protego import Protego

from app.config import (
    HOMEPAGE_ALIASES,
    JS_SHELL_MAX_WORDS,
    JS_SHELL_MIN_GAIN_WORDS,
    MAX_PAGES,
    MAX_REDIRECTS,
    PAGE_TIMEOUT_SECONDS,
    SECONDS_BETWEEN_REQUESTS,
    SPLASH_MAX_WORDS,
    Region,
    Settings,
)
from app.db import DATA_DIR, DB_PATH, connect, utc_now
from app.services import link_ranker
from app.services.fetcher import (
    FetchError,
    FetchResult,
    HttpxFetcher,
    PageFetcher,
    TinyFishFetcher,
    TinyFishUnavailable,
)
from app.services.page_parser import Link, ParsedPage, parse_page
from app.services.urls import (
    InvalidUrl,
    SiteAddress,
    absolute_url,
    host_of,
    is_local_or_ip,
    is_social,
    normalise_url,
    page_key,
    strip_www,
)

logger = logging.getLogger("app.crawler")

# Present on Cloudflare's challenge page, not on ordinary pages it serves.
_CHALLENGE_MARKERS = ("_cf_chl_opt", "cf-browser-verification")
# Only Anubis's own challenge page has these. It explains itself at length, so size
# says nothing.
_BOT_CHECK_SIGNATURES = (".within.website/x/cmd/anubis", 'id="anubis_challenge"')
# A page with one of these as its whole title is a bot check, however long it is.
_BOT_CHECK_TITLES = (
    "making sure you're not a bot",
    "one moment, please",
    "please wait while your request is being verified",
    "please wait while we verify your browser",
)
# Other bot checks look like an empty JavaScript page, so the two lists below are only
# looked for in a page with few words. Form widgets such as reCAPTCHA are deliberately
# not here. These are addresses and names in the code, found anywhere in the HTML:
_BOT_CHECK_CODE = (
    "captcha-delivery.com",  # DataDome
    "_incapsula_resource",  # Imperva
    "sucuri_cloudproxy",
    "sgcaptcha",  # SiteGround
    "awswaf",
    "px-captcha",
)
# Wording, found only in the title or the text a visitor reads: an ordinary app may
# carry these sentences inside a script.
_BOT_CHECK_PHRASES = (
    "checking your browser",
    "verify you are human",
    "verifying you are human",
    "are you a robot",
    "enable javascript and cookies to continue",
    "making sure you're not a bot",
    "making sure you are not a bot",
    "your request is being verified",
    "one moment, please",
    "please wait while we verify your browser",
    "please wait while we are verifying",
    "verifying your browser",
    "verify that you are not a robot",
    "verifying that you are not a robot",
    "checking if the site connection is secure",
    "performing security verification",
    "robot challenge screen",
)
_CONNECT_FAILURES = ("dns", "connect", "connect_timeout", "tls")


class CrawlError(Exception):
    """The site could not be crawled. The message is fit to show on screen."""


@dataclass(frozen=True)
class CrawledPage:
    id: str
    url: str
    http_status: int | None
    fetched_via: str
    blocked: bool
    raw_html_path: str | None
    rendered_html_path: str | None
    fetch_error: str | None  # why there is no content


@dataclass
class CrawlResult:
    final_url: str = ""
    pages: list[CrawledPage] = field(default_factory=list)
    skipped: list[tuple[str, str]] = field(default_factory=list)  # (url, reason)
    tinyfish_off: str | None = None  # why TinyFish stopped being used
    time_budget_exceeded: bool = False
    # The homepage was stored but links to no page that may be crawled. Either it is a
    # one-page site or its menu is built by a script we can't read.
    no_internal_links: bool = False


@dataclass
class _Page:
    url: str
    status: int | None = None
    via: str = "httpx"
    blocked: bool = False
    raw_html: str | None = None
    rendered_html: str | None = None
    facts: ParsedPage | None = None  # parsed from raw_html
    body_measured: bool = False
    links: tuple[Link, ...] = ()
    failure: FetchError | None = None


class _Skip(Exception):
    """A URL we chose not to fetch or keep."""

    def __init__(self, reason: str, detail: str = "") -> None:
        super().__init__(f"{reason} {detail}".strip())
        self.reason = reason
        self.detail = detail


def _printable(text: str) -> str:
    return "".join(c for c in text if " " <= c <= "~").strip()


def product_token(app_name: str) -> str:
    """The name robots.txt rules are matched against."""
    return _printable(app_name) or "site-auditor"


def user_agent(app_name: str, contact_url: str = "") -> str:
    """Says what is visiting, and where to read about who sent it."""
    contact = f"; +{contact_url}" if contact_url else ""
    return f"{product_token(app_name)}/1.0 (website audit crawler{contact})"


def build_fetchers(settings: Settings) -> tuple[HttpxFetcher, TinyFishFetcher | None]:
    """The real fetchers. Close them after the crawl. No key means no TinyFish."""
    agent = user_agent(settings.app_name, settings.crawler_contact_url)
    key = settings.tinyfish_api_key.get_secret_value().strip()
    return HttpxFetcher(agent), TinyFishFetcher(key, agent) if key else None


def _is_blocked(response: FetchResult) -> bool:
    headers = response.headers
    # 202 for a page is a bot check that wants a script run first.
    if response.status in (202, 403, 429) or headers.get("cf-mitigated") == "challenge":
        return True
    if "x-amzn-waf-action" in headers or "sg-captcha" in headers:
        return True
    if response.status == 503:  # some bot checks say "unavailable"
        return _is_bot_check(response.text, parse_page(response.text, response.url))
    return response.status == 200 and any(m in response.text for m in _CHALLENGE_MARKERS)


def _plain(text: str) -> str:
    """Lowercase with plain apostrophes and single spaces, for matching wording."""
    return " ".join(text.lower().replace("\u2019", "'").split())


def _is_bot_check(html: str, facts: ParsedPage) -> bool:
    if any(m in html for m in _CHALLENGE_MARKERS + _BOT_CHECK_SIGNATURES):
        return True
    title = _plain(facts.title or "")
    if title.rstrip(" .!\u2026") in _BOT_CHECK_TITLES:
        return True
    if facts.word_count >= JS_SHELL_MAX_WORDS:
        return False
    if any(m in html.lower() for m in _BOT_CHECK_CODE) or title.startswith("just a moment"):
        return True
    text = _plain(facts.readable_text)
    return any(phrase in title or phrase in text for phrase in _BOT_CHECK_PHRASES)


class _Crawl:
    def __init__(
        self,
        audit_id: str,
        site: SiteAddress,
        region: Region,
        settings: Settings,
        *,
        db_path: Path,
        data_dir: Path,
        http: PageFetcher,
        tinyfish: PageFetcher | None,
        clock,
        sleep,
    ) -> None:
        self.audit_id = audit_id
        self.site = site
        self.keywords = region.page_keywords
        self.db_path = db_path
        self.data_dir = data_dir
        self.http = http
        self.tinyfish = tinyfish
        self.agent = product_token(settings.app_name)
        self.tinyfish_daily_limit = settings.tinyfish_daily_limit
        self.time_budget = settings.crawl_time_budget_seconds
        self.deadline = clock() + self.time_budget
        self.clock = clock
        self.sleep = sleep
        self.delay = SECONDS_BETWEEN_REQUESTS
        self.last_request: float | None = None
        # Per origin: its rules, or why they couldn't be read (so it isn't asked twice).
        self.robots: dict[str, Protego | Exception] = {}
        self.site_hosts = {site.domain}
        self.done: set[str] = set()
        self.content: dict[str, str] = {}  # hash of a stored page's HTML -> its address
        self.skip_home_aliases = False
        self.queue: dict[str, tuple[tuple[int, int, int], str]] = {}
        self.attempts = 0
        self.result = CrawlResult()

    # --- requests -----------------------------------------------------------

    def _wait(self) -> float:
        """Seconds still to go before the next request may start."""
        if self.last_request is None:
            return 0.0
        return max(0.0, self.last_request + self.delay - self.clock())

    @contextmanager
    def _polite(self):
        """At least `delay` seconds between the end of one request and the next."""
        if wait := self._wait():
            self.sleep(wait)
        try:
            yield
        finally:
            self.last_request = self.clock()

    def _request(self, url: str) -> FetchResult:
        with self._polite():
            return self.http.fetch(url)

    def _same_domain(self, host: str) -> bool:
        """The site's domain or one of its subdomains."""
        bare = strip_www(host)
        return bare == self.site.domain or bare.endswith("." + self.site.domain)

    def _load_robots(self, origin: str) -> Protego:
        url = f"{origin}/robots.txt"
        for hop in range(6):
            try:
                with self._polite():
                    response = self.http.fetch_text(url)
            except FetchError as exc:
                if hop and exc.kind == "local_address":  # where it redirected to
                    raise _Skip("robots_refused", host_of(url)) from exc
                raise
            if response.redirect_to is None:
                break
            target = absolute_url(url, response.redirect_to)
            # A redirect we won't follow leaves the rules unknown: stay out.
            if target is None:
                raise _Skip("robots_refused", "an unusable address")
            host = host_of(target)
            if is_social(host) or is_local_or_ip(host):
                raise _Skip("robots_refused", host)
            if not self._same_domain(host):  # the site has most likely moved
                raise _Skip("off_site", strip_www(host))
            if link_ranker.is_closed_area(target):  # not should_skip: that refuses .txt files
                raise _Skip("robots_refused", target)
            url = target
        status = response.status or 0
        # 4xx means there are no rules. 429 and 5xx mean we can't know them: stay out.
        if status == 429 or status >= 500:
            raise _Skip("robots_unavailable", f"HTTP {status}")
        return Protego.parse(response.text if 200 <= status < 300 else "")

    def _check_allowed(self, url: str, *, home: bool) -> None:
        """Run on every address before it is requested, redirect targets included."""
        host = host_of(url)
        if is_social(host):
            raise _Skip("social", host)
        if is_local_or_ip(host):
            raise _Skip("local_address", host)
        bare = strip_www(host)
        # The homepage may move to a subdomain (example.ch -> de.example.ch), no further.
        if bare not in self.site_hosts and not (home and self._same_domain(host)):
            raise _Skip("off_site", bare)
        # Links are filtered before they are queued, so only a redirect gets this far.
        if link_ranker.should_skip(url):
            raise FetchError("skipped_redirect", f"to {url}, which is never crawled")
        parts = urlsplit(url)
        origin = f"{parts.scheme}://{parts.netloc}"
        if origin not in self.robots:
            try:
                self.robots[origin] = rules = self._load_robots(origin)
            except (FetchError, _Skip) as exc:
                self.robots[origin] = exc
            else:
                asked = rules.crawl_delay(self.agent)
                if asked:
                    self.delay = max(self.delay, float(asked))
        rules = self.robots[origin]
        if isinstance(rules, Exception):
            raise rules
        if self.delay > self.time_budget:  # even one wait would outlast the whole crawl
            raise _Skip("crawl_delay", f"{self.delay:g}")
        if not rules.can_fetch(url, self.agent):
            raise _Skip("robots")

    def _follow(self, url: str, *, home: bool) -> tuple[str, FetchResult]:
        """Follow redirects by hand, checking every hop before requesting it."""
        start = page_key(url)
        for hop in range(MAX_REDIRECTS + 1):
            try:
                self._check_allowed(url, home=home)
            except FetchError:
                self.attempts += hop == 0
                raise
            self.attempts += hop == 0  # a page we refuse up front doesn't use up the cap
            response = self._request(url)
            if response.redirect_to is None:
                return url, response
            target = absolute_url(url, response.redirect_to)
            if target is None:
                raise FetchError("protocol", "redirect to an unusable address")
            url = target
            # /about -> /about/ is the same page, not a repeat.
            if page_key(url) != start and page_key(url) in self.done:
                raise _Skip("duplicate", url)
        raise FetchError("redirect_loop")

    # --- TinyFish -----------------------------------------------------------

    def _log_event(self, detail: dict, event_type: str = "fetch_fallback") -> None:
        """Best-effort: the log never fails a crawl (spec Section 15)."""
        try:
            with closing(connect(self.db_path)) as conn:
                conn.execute(
                    "INSERT INTO event_log (id, audit_id, event_type, detail, created_at) "
                    "VALUES (?, ?, ?, ?, ?)",
                    [str(uuid.uuid4()), self.audit_id, event_type, json.dumps(detail), utc_now()],
                )
                conn.commit()
        except sqlite3.Error:
            logger.warning("Could not write the %s event", event_type, exc_info=True)

    def _count_tinyfish_fetch(self) -> str | None:
        """Add one to today's count (UTC, as TinyFish counts). A reason means don't call."""
        limit = self.tinyfish_daily_limit
        now = utc_now()
        try:
            with closing(connect(self.db_path)) as conn:
                # One statement, so two crawls can't both take the last fetch.
                counted = conn.execute(
                    "INSERT INTO app_state (key, value, updated_at) SELECT ?, 1, ? WHERE ? > 0 "
                    "ON CONFLICT (key) DO UPDATE SET value = CAST(value AS INTEGER) + 1, "
                    "updated_at = excluded.updated_at WHERE CAST(value AS INTEGER) < ?",
                    [f"tinyfish_fetches_{now[:10]}", now, limit, limit],
                ).rowcount
                conn.commit()
        except sqlite3.Error:
            logger.warning("Could not count a TinyFish fetch", exc_info=True)
            return "tinyfish_count_failed"  # uncounted calls could end up being charged
        return None if counted else "tinyfish_daily_limit"

    def _turn_tinyfish_off(self, url: str, reason: str, **detail) -> None:
        self.result.tinyfish_off = detail.get("error", reason)
        logger.warning("TinyFish is off for the rest of this audit: %s", self.result.tinyfish_off)
        self._log_event({"url": url, "reason": reason, **detail})

    def _try_tinyfish(self, url: str, *, home: bool) -> FetchResult | None:
        """TinyFish's text for a JavaScript page, or None if it can't be had."""
        if self.tinyfish is None or self.result.tinyfish_off or self._no_time_for_another():
            return None
        refused = self._count_tinyfish_fetch()
        if refused:
            self._turn_tinyfish_off(url, refused, limit=self.tinyfish_daily_limit)
            return None
        self._log_event({"url": url, "reason": "javascript"})
        try:
            with self._polite():
                response = self.tinyfish.fetch(url)
            final = absolute_url(url, response.final_url or url)
            if final is None:
                return None
            self._check_allowed(final, home=home)
        except TinyFishUnavailable as exc:
            self._turn_tinyfish_off(url, "tinyfish_unavailable", error=str(exc))
            return None
        except (FetchError, _Skip) as exc:
            logger.info("TinyFish could not get %s: %s", url, exc)
            return None
        except Exception:
            logger.exception("TinyFish failed unexpectedly on %s", url)
            self.result.tinyfish_off = "unexpected error"
            return None
        if not response.text.strip():
            return None
        if _is_bot_check(response.text, parse_page(response.text, url)):
            return None
        return response

    # --- one page -----------------------------------------------------------

    def _redirects_away(self, targets: tuple[str, ...], *, home: bool) -> bool:
        """Would the page send a browser somewhere we may not go? TinyFish would follow."""
        for target in targets:
            try:
                self._check_allowed(target, home=home)
            except (FetchError, _Skip) as exc:
                logger.info("Not sending to TinyFish, it redirects to %s: %s", target, exc)
                return True
        return False

    def _visit(self, url: str, *, home: bool = False) -> _Page:
        """Fetch one page. Raises _Skip; every other failure is returned in the page."""
        try:
            url, response = self._follow(url, home=home)
        except FetchError as exc:
            return _Page(url, failure=exc)

        if _is_blocked(response):
            return self._blocked(url, response)

        status = response.status or 0
        if not 200 <= status < 300:
            return _Page(url, status, failure=FetchError("http_status", f"HTTP {status}"))
        kind = response.content_type
        if "html" not in kind and not (kind == "" and response.text.lstrip().startswith("<")):
            return _Page(url, status, failure=FetchError("not_html", kind or "unknown type"))
        if not response.text.strip():
            return _Page(url, status, failure=FetchError("empty"))

        facts = parse_page(response.text, url)
        if _is_bot_check(response.text, facts):
            return self._blocked(url, response)
        page = _Page(
            url, status, raw_html=response.text, facts=facts, body_measured=True, links=facts.links
        )
        if facts.has_script and facts.word_count < JS_SHELL_MAX_WORDS:
            away = self._redirects_away(facts.redirects, home=home)
            rendered = None if away else self._try_tinyfish(url, home=home)
            if rendered is None:
                page.body_measured = False  # can't tell a thin page from an empty shell
                return page
            seen = parse_page(rendered.text, url).word_count
            if seen >= max(2 * facts.word_count, facts.word_count + JS_SHELL_MIN_GAIN_WORDS):
                page.via = "tinyfish"
                page.rendered_html = rendered.text
                page.body_measured = False
                page.links = facts.links + self._rendered_links(rendered, url)
        return page

    @staticmethod
    def _blocked(url: str, response: FetchResult) -> _Page:
        failure = FetchError("blocked", f"HTTP {response.status}")
        return _Page(url, response.status, blocked=True, failure=failure)

    @staticmethod
    def _rendered_links(response: FetchResult, url: str) -> tuple[Link, ...]:
        # Anchors first: they have names. The list may add menu links cleaned from the text.
        listed = (absolute_url(url, link) for link in response.links)
        return parse_page(response.text, url).links + tuple(Link(u) for u in listed if u)

    # --- storing ------------------------------------------------------------

    def _store(self, page: _Page) -> str | None:
        """Save a page. One that can't be saved is failed instead, and the reason returned."""
        page_id = str(uuid.uuid4())
        paths: dict[str, str] = {}
        reason = None
        try:
            for suffix, html in ((".html", page.raw_html), (".rendered.html", page.rendered_html)):
                if html is None:
                    continue
                paths[suffix] = f"html/{self.audit_id}/{page_id}{suffix}"
                target = self.data_dir / paths[suffix]
                target.parent.mkdir(parents=True, exist_ok=True)
                target.write_bytes(html.encode("utf-8", errors="replace"))
            row = self._row(page_id, page, paths)
            self._insert(row)
        except (OSError, sqlite3.Error, ValueError) as exc:
            logger.exception("Could not save %s", page.url)
            reason = str(getattr(exc, "strerror", None) or exc)
            for relative in paths.values():
                with suppress(OSError):
                    (self.data_dir / relative).unlink(missing_ok=True)
            # A record without content, so no check mistakes it for an empty page.
            failure = FetchError("save_failed", reason)
            bare = _Page(page.url, page.status, page.via, page.blocked, failure=failure)
            row = self._row(page_id, bare, {})
            try:
                self._insert(row)
            except (OSError, sqlite3.Error, ValueError):
                logger.exception("Could not record that %s was not saved", page.url)
        self.result.pages.append(
            CrawledPage(**{name: row[name] for name in CrawledPage.__dataclass_fields__}
                        | {"blocked": bool(row["blocked"])})
        )
        return reason

    def _row(self, page_id: str, page: _Page, paths: dict[str, str]) -> dict:
        facts = page.facts
        measured = facts if page.body_measured else None
        return {
            "id": page_id,
            "audit_id": self.audit_id,
            "url": page.url,
            "http_status": page.status,
            "title": facts.title if facts else None,
            "meta_description": facts.meta_description if facts else None,
            "h1_count": measured.h1_count if measured else None,
            "word_count": measured.word_count if measured else None,
            "fetched_via": page.via,
            "blocked": int(page.blocked),
            "raw_html_path": paths.get(".html"),
            "rendered_html_path": paths.get(".rendered.html"),
            "fetch_error": str(page.failure) if page.failure else None,
            "created_at": utc_now(),
        }

    def _insert(self, row: dict) -> None:
        with closing(connect(self.db_path)) as conn:
            columns, marks = ", ".join(row), ", ".join("?" * len(row))
            conn.execute(f"INSERT INTO pages ({columns}) VALUES ({marks})", list(row.values()))
            crawled = sum(1 for p in self.result.pages if p.raw_html_path or p.rendered_html_path)
            crawled += bool(row["raw_html_path"] or row["rendered_html_path"])
            conn.execute(
                "UPDATE audits SET pages_crawled = ?, final_url = ?, updated_at = ? WHERE id = ?",
                [crawled, self.result.final_url or None, utc_now(), self.audit_id],
            )
            conn.commit()

    # --- the crawl ----------------------------------------------------------

    def _no_time_for_another(self) -> bool:
        """True if the wait before the next request would take us to the time budget."""
        return self.clock() + self._wait() >= self.deadline

    def _homepage(self) -> _Page:
        """Try https before http, and the typed host before its www or non-www twin."""
        failures: list[FetchError] = []
        dead_hosts: set[str] = set()
        slow_schemes: set[str] = set()
        for scheme in ("https", "http"):
            for host in (self.site.host, self.site.other_host):
                if host in dead_hosts or scheme in slow_schemes:
                    continue
                url = self.site.homepage(scheme, host)
                try:
                    page = self._visit(url, home=True)
                except _Skip as skip:
                    raise CrawlError(self._skip_message(skip)) from skip
                except Exception as exc:
                    logger.exception("Could not crawl %s", url)
                    raise CrawlError(
                        f"Couldn't read {self.site.domain}'s homepage ({type(exc).__name__})."
                    ) from exc
                if page.failure is None or page.failure.kind not in _CONNECT_FAILURES:
                    return page
                failures.append(page.failure)
                if page.failure.kind == "dns":
                    dead_hosts.add(host)
                if page.failure.kind == "connect_timeout":
                    slow_schemes.add(scheme)
        worst = next((f for f in failures if f.kind != "dns"), failures[0])
        raise CrawlError(self._failure_message(worst))

    def _skip_message(self, skip: _Skip) -> str:
        domain = self.site.domain
        return {
            "off_site": f"{domain} redirects to {skip.detail}. Run the audit on {skip.detail} "
            "instead.",
            "social": f"{domain} redirects to {skip.detail}, which is never fetched.",
            "local_address": f"{domain} leads to {skip.detail}, a local or IP address, which is "
            "never fetched.",
            "crawl_delay": f"{domain}'s robots.txt asks for {skip.detail}s between requests, "
            f"longer than the {self.time_budget}s crawl time budget, so nothing was crawled.",
            "robots": f"{domain}'s robots.txt doesn't allow crawling its homepage.",
            "robots_refused": f"{domain}'s robots.txt redirects to {skip.detail}, which is never "
            "fetched, so nothing was crawled.",
            "robots_unavailable": f"Couldn't read {domain}'s robots.txt ({skip.detail}), so "
            "nothing was crawled. Try again later.",
        }.get(skip.reason, f"Couldn't crawl {domain} ({skip}).")

    def _failure_message(self, failure: FetchError) -> str:
        domain = self.site.domain
        slow = f"Site didn't respond within {PAGE_TIMEOUT_SECONDS}s"
        return {
            "dns": f"Couldn't find {domain}. Check the address is spelled correctly.",
            "connect": f"Couldn't connect to {domain}.",
            "connect_timeout": slow,
            "timeout": slow,
            "tls": f"{domain}'s security certificate is invalid, and it doesn't answer over http.",
            "redirect_loop": f"{domain} redirects in a loop.",
            "skipped_redirect": f"{domain}'s homepage redirects {failure.detail}.",
            "blocked": f"{domain} blocked the crawler ({failure.detail}).",
            "http_status": f"{domain}'s homepage returned {failure.detail}.",
            "not_html": f"{domain}'s homepage isn't a web page ({failure.detail}).",
            "empty": f"{domain}'s homepage is empty.",
            "too_large": f"{domain}'s homepage is too large to read.",
            "decode": f"{domain}'s homepage couldn't be decoded ({failure.detail}).",
            "local_address": f"{failure.detail}, a local or private address, which is never "
            "fetched.",
        }.get(failure.kind, f"Couldn't read {domain}'s homepage ({failure}).")

    def _is_homepage_alias(self, url: str) -> bool:
        parts = urlsplit(url)
        return not parts.query and unquote(parts.path).lower().rstrip("/") in HOMEPAGE_ALIASES

    @staticmethod
    def _content_key(page: _Page) -> str | None:
        if page.raw_html is None:
            return None
        # A shell nobody rendered says nothing: every route of an app has the same one.
        if not (page.body_measured or page.rendered_html is not None):
            return None
        both = f"{page.raw_html}\0{page.rendered_html or ''}"
        return hashlib.sha256(both.encode("utf-8", errors="replace")).hexdigest()

    def _twin_of(self, page: _Page) -> str | None:
        """The address of a stored page with exactly this HTML."""
        key = self._content_key(page)
        return self.content.get(key) if key else None

    def _remember(self, page: _Page) -> None:
        """Only for a page that was saved: a twin of one that wasn't would have no original."""
        if key := self._content_key(page):
            self.content.setdefault(key, page.url)

    def _enqueue(self, links: tuple[Link, ...]) -> None:
        for link in links:
            host = host_of(link.url)
            if strip_www(host) not in self.site_hosts or is_social(host):
                continue
            key = page_key(link.url)
            if key in self.done or link_ranker.should_skip(link.url):
                continue
            if self.skip_home_aliases and self._is_homepage_alias(link.url):
                continue
            depth = key.count("/")
            order = self.queue[key][0][2] if key in self.queue else len(self.queue)
            priority = (link_ranker.rank(link, self.keywords), depth, order)
            if key not in self.queue or priority < self.queue[key][0]:
                self.queue[key] = (priority, link.url)

    def run(self) -> CrawlResult:
        home = self._homepage()
        if home.failure:
            self._store(home)  # keeps the record that it was blocked or failed
            raise CrawlError(self._failure_message(home.failure))
        self.attempts = 1  # failed https or www tries don't count
        self.result.final_url = home.url
        self.site_hosts.add(strip_www(host_of(home.url)))
        self.done |= {page_key(home.url), page_key(self.site.homepage("https", self.site.host))}
        if reason := self._store(home):
            raise CrawlError(f"Couldn't save {self.site.domain}'s homepage ({reason}).")
        self._remember(home)
        # /home and the like are the homepage again, unless this is a splash page: almost
        # nothing to read in its own HTML (whatever TinyFish did or didn't make of it) and a
        # link to one of them, which then leads to the real homepage.
        splash = home.facts is not None and home.facts.word_count < SPLASH_MAX_WORDS and any(
            self._is_homepage_alias(link.url) for link in home.links
        )
        home_path = unquote(urlsplit(home.url).path).lower().rstrip("/")
        self.skip_home_aliases = home_path in ("", *HOMEPAGE_ALIASES) and not splash
        self._enqueue(home.links)
        if not self.queue:
            self.result.no_internal_links = True
            logger.warning("%s: the homepage has no links that may be crawled", self.site.domain)
            self._log_event(
                {"reason": "no_internal_links_found", "url": home.url}, "no_internal_links_found"
            )

        while self.attempts < MAX_PAGES:
            waiting = [key for key in self.queue if key not in self.done]
            if not waiting:
                break
            if self._no_time_for_another():
                self.result.time_budget_exceeded = True
                logger.warning("Crawl stopped: over its %ss time budget", self.time_budget)
                self._log_event(
                    {
                        "reason": "crawl_time_budget",
                        "budget_seconds": self.time_budget,
                        "pages_stored": len(self.result.pages),
                        "links_not_fetched": len(waiting),
                    },
                    "crawl_time_budget_reached",
                )
                break
            key = min(waiting, key=lambda k: self.queue[k][0])
            url = self.queue[key][1]
            self.done.add(key)
            try:
                page = self._visit(url)
            except _Skip as skip:
                self.result.skipped.append((url, skip.reason))
                continue
            except Exception as exc:  # one broken page must not stop the crawl
                logger.exception("Could not crawl %s", url)
                self.result.skipped.append((url, f"error: {type(exc).__name__}"))
                continue
            if page_key(page.url) != key and page_key(page.url) in self.done:
                self.result.skipped.append((url, "duplicate"))
                continue
            self.done.add(page_key(page.url))
            if original := self._twin_of(page):
                logger.info("Not storing %s: same HTML as %s", page.url, original)
                failure = FetchError("duplicate_content", f"same HTML as {original}")
                self._store(_Page(page.url, page.status, page.via, failure=failure))
                continue  # its links are the other page's links
            if not self._store(page):
                self._remember(page)
            self._enqueue(page.links)
        return self.result


def crawl_site(
    audit_id: str,
    region: Region,
    settings: Settings,
    *,
    http: PageFetcher,
    tinyfish: PageFetcher | None,
    db_path: Path = DB_PATH,
    data_dir: Path = DATA_DIR,
    clock=time.monotonic,
    sleep=time.sleep,
) -> CrawlResult:
    """Crawl an existing audit's site: store its pages, final_url and pages_crawled.

    Does not touch the audit's status or error: the caller (B6) owns those. It also
    adds rows, so a re-run must delete the audit's old pages and files first.
    Raises CrawlError.
    """
    with closing(connect(db_path)) as conn:
        audit = conn.execute("SELECT input_url FROM audits WHERE id = ?", [audit_id]).fetchone()
    if audit is None:
        raise ValueError(f"No audit with id {audit_id!r}")
    try:
        site = normalise_url(audit["input_url"])
    except InvalidUrl as exc:
        raise CrawlError(str(exc)) from exc
    crawl = _Crawl(
        audit_id,
        site,
        region,
        settings,
        db_path=db_path,
        data_dir=data_dir,
        http=http,
        tinyfish=tinyfish,
        clock=clock,
        sleep=sleep,
    )
    return crawl.run()
