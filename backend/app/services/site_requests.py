"""Polite extra requests to the audited site (spec Sections 3 and 17), for the design audit.

The crawler (B1) is done by the time an audit runs, so anything else a check wants to ask the
site goes through here, with the same rules: no social, local or private address, nothing
off the site, no log-in/account/admin/basket area, robots.txt of every origin read first (and
its rules obeyed, `Crawl-delay` included, never under one second), an honest User-Agent
(the fetcher's), redirects followed by hand with every hop checked, and one crawl time budget
for everything together.

Anything that can't be done raises `Unchecked`, with a reason fit for a "not measured" note.
That is never the same as "the site has a problem".
"""

import logging
from dataclasses import dataclass, field
from urllib.parse import urlsplit

from protego import Protego

from app.config import DESIGN_MAX_REDIRECTS, SECONDS_BETWEEN_REQUESTS
from app.services import link_ranker
from app.services.fetcher import FetchError, PageFetcher
from app.services.urls import absolute_url, host_of, is_local_or_ip, is_social, strip_www

logger = logging.getLogger("app.site_requests")

_ROBOTS_HOPS = 5


def is_same_site(domain: str, url: str) -> bool:
    """The site's domain (written with or without www) or one of its subdomains."""
    bare = strip_www(host_of(url))
    return bare == domain or bare.endswith("." + domain)


def site_refusal(domain: str, url: str) -> str | None:
    """Why this address is never requested for the site `domain`, or None."""
    host = host_of(url)
    if is_social(host) or is_local_or_ip(host):
        return f"{host} is never fetched"
    if not is_same_site(domain, url):
        return f"{strip_www(host)} is another domain"
    if link_ranker.is_closed_area(url):  # not should_skip: PDFs and images may be checked
        return f"{url} is a log-in, account or basket address"
    return None


class Unchecked(Exception):
    """This address was not (or could not be) requested. `kind` tells the callers apart."""

    def __init__(self, reason: str, kind: str = "refused") -> None:
        super().__init__(reason)
        self.reason = reason
        # refused: our rules say no | robots: robots.txt says no or can't be read
        # budget: out of time | fetch:<why>: the request failed (dns, connect, timeout, tls...)
        self.kind = kind


@dataclass(frozen=True)
class Answer:
    url: str  # the address that answered
    status: int
    content_type: str = ""
    headers: dict = field(default_factory=dict)
    redirect_to: str | None = None  # set only when the caller asked to stop at a redirect


class SiteRequester:
    """Requests to one site, one at a time, politely."""

    def __init__(
        self,
        site_url: str,
        http: PageFetcher,
        agent: str,
        time_budget: float,
        clock,
        sleep,
        *,
        max_redirects: int = DESIGN_MAX_REDIRECTS,
    ) -> None:
        self.domain = strip_www(host_of(site_url))
        self.http = http
        self.agent = agent
        self.time_budget = time_budget
        self.clock = clock
        self.sleep = sleep
        self.max_redirects = max_redirects
        self.deadline = clock() + time_budget
        self.delay = SECONDS_BETWEEN_REQUESTS
        # Unknown when the crawler's own last request was, so even the first one waits.
        self.last_request: float | None = None
        self.robots: dict[str, Protego | Unchecked] = {}
        self.requests = 0

    # --- what may be requested ----------------------------------------------

    def same_site(self, url: str) -> bool:
        return is_same_site(self.domain, url)

    def refusal(self, url: str) -> str | None:
        """Why this address is never requested, or None. Before robots.txt is looked at."""
        return site_refusal(self.domain, url)

    # --- time ---------------------------------------------------------------

    def _wait(self) -> float:
        if self.last_request is None:
            return self.delay
        return max(0.0, self.last_request + self.delay - self.clock())

    def out_of_time(self) -> bool:
        return self.clock() + self._wait() >= self.deadline

    def _send(self, method: str, url: str):
        """One request, after the wait. Raises Unchecked if there is no time or it fails."""
        wait = self._wait()
        if self.clock() + wait >= self.deadline:
            raise Unchecked(f"no time left in the {self.time_budget:g}s budget", "budget")
        if wait:
            self.sleep(wait)
        self.requests += 1
        try:
            if method == "HEAD":
                return self.http.head(url)
            if method == "TEXT":
                return self.http.fetch_text(url)
            return self.http.fetch(url)
        except FetchError as exc:
            raise Unchecked(f"{url} could not be fetched ({exc.kind})", f"fetch:{exc.kind}") from exc
        finally:
            self.last_request = self.clock()

    # --- robots.txt ---------------------------------------------------------

    def _load_robots(self, origin: str) -> Protego:
        url = f"{origin}/robots.txt"
        for _ in range(_ROBOTS_HOPS + 1):
            response = self._send("TEXT", url)
            if response.redirect_to is None:
                break
            target = absolute_url(url, response.redirect_to)
            if target is None:
                raise Unchecked("robots.txt redirects to an unusable address", "robots")
            if why := self.refusal(target):
                raise Unchecked(f"robots.txt redirects, but {why}", "robots")
            url = target
        else:
            raise Unchecked("robots.txt redirects too many times", "robots")
        status = response.status or 0
        # 4xx means there are no rules. 429 and 5xx mean we can't know them: stay out.
        if status == 429 or status >= 500:
            raise Unchecked(f"robots.txt returned HTTP {status}, so its rules are unknown", "robots")
        return Protego.parse(response.text if 200 <= status < 300 else "")

    def _rules(self, origin: str) -> Protego:
        if origin not in self.robots:
            try:
                rules = self._load_robots(origin)
            except Unchecked as why:
                # Rules that can't be read mean the site is left alone (spec Section 17).
                if why.kind.startswith("fetch:"):
                    why = Unchecked(f"robots.txt could not be read ({why.reason})", "robots")
                self.robots[origin] = why
            else:
                asked = rules.crawl_delay(self.agent)
                if asked:
                    self.delay = max(self.delay, float(asked))
                self.robots[origin] = rules
        rules = self.robots[origin]
        if isinstance(rules, Unchecked):
            raise rules
        return rules

    def check(self, url: str) -> None:
        """Raises Unchecked unless this address may be requested."""
        if why := self.refusal(url):
            raise Unchecked(why)
        parts = urlsplit(url)
        rules = self._rules(f"{parts.scheme}://{parts.netloc}")
        if self.delay > self.time_budget:
            raise Unchecked(f"robots.txt asks for {self.delay:g}s between requests", "robots")
        if not rules.can_fetch(url, self.agent):
            raise Unchecked(f"robots.txt does not allow fetching {url}", "robots")

    # --- requests -----------------------------------------------------------

    def follow(self, method: str, url: str, *, stop_at=None) -> Answer:
        """Request `url`, following redirects by hand and checking every address first.

        `stop_at(target)` is asked before each redirect is followed; when it says True the
        redirect's own answer is returned, with `redirect_to` set. Raises Unchecked.
        """
        for _ in range(self.max_redirects + 1):
            self.check(url)
            response = self._send(method, url)
            if response.redirect_to is None:
                return Answer(
                    url, response.status or 0, response.content_type, response.headers
                )
            target = absolute_url(url, response.redirect_to)
            if target is None:
                raise Unchecked(f"{url} redirects to an unusable address")
            if stop_at is not None and stop_at(target):
                return Answer(
                    url, response.status or 0, response.content_type, response.headers, target
                )
            url = target
        raise Unchecked(f"more than {self.max_redirects} redirects", "redirects")
