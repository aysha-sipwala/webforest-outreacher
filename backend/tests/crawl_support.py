"""Fakes for the crawler tests. Nothing here opens a connection."""

import itertools
import socket
from pathlib import Path

import pytest

from app.services.fetcher import FetchResult, PageFetcher

FIXTURES = Path(__file__).parent / "fixtures" / "crawl"


def fixture(name):
    return (FIXTURES / name).read_text(encoding="utf-8")


@pytest.fixture
def no_network(monkeypatch):
    def refuse(*args, **kwargs):
        raise AssertionError(f"a test tried to use the network: {args!r}")

    monkeypatch.setattr(socket.socket, "connect", refuse)
    monkeypatch.setattr(socket, "getaddrinfo", refuse)
    monkeypatch.setattr(socket, "create_connection", refuse)


PUBLIC_IP = "93.184.216.34"


def resolver(table=None):
    """A fake DNS: names in `table` get those IPs, every other name a public one."""

    def resolve(host, port):
        answer = (table or {}).get(host, [PUBLIC_IP])
        if isinstance(answer, Exception):
            raise answer
        return answer

    return resolve


class Clock:
    def __init__(self):
        self.now = 1000.0

    def __call__(self):
        return self.now

    def sleep(self, seconds):
        assert seconds >= 0
        self.now += seconds


_numbers = itertools.count(1)


def page(text=None, status=200, content_type="text/html", headers=None):
    """Without `text`, a page that differs from every other (the crawler skips twins)."""
    if text is None:
        text = (f"<html><head><title>A page</title></head><body>Hello<!-- {next(_numbers)} -->"
                "</body></html>")
    return FetchResult("", status, content_type, text, headers or {})


def linking(*hrefs, extra=""):
    anchors = "".join(f'<a href="{href}">link</a>' for href in hrefs)
    return page(f"<html><head><title>Home</title></head><body>{anchors}{extra}</body></html>")


def redirect(to, status=301):
    return FetchResult("", status, redirect_to=to)


class FakeSite(PageFetcher):
    """Answers from a dict of URL -> FetchResult or exception. Anything else is 404."""

    name = "httpx"

    def __init__(self, routes, clock, takes=0.25):
        self.routes = routes
        self.clock = clock
        self.takes = takes
        self.log = []  # (url, started, finished)
        self.methods = []  # "GET" or "HEAD", one per entry of `log`

    def fetch(self, url, method="GET"):
        started = self.clock()
        self.clock.now += self.takes
        self.log.append((url, started, self.clock()))
        self.methods.append(method)
        answer = self.routes.get(url, page("Not found", 404))
        if isinstance(answer, Exception):
            raise answer
        text = "" if method == "HEAD" else answer.text
        return FetchResult(url, answer.status, answer.content_type, text, answer.headers,
                           answer.redirect_to)

    def head(self, url):
        return self.fetch(url, "HEAD")

    @property
    def urls(self):
        return [url for url, _, _ in self.log]

    @property
    def pages_requested(self):
        return [url for url in self.urls if not url.endswith("/robots.txt")]


class FakeTinyFish(PageFetcher):
    name = "tinyfish"

    def __init__(self, answer):
        """`answer`: HTML, an exception, a FetchResult, or a function of the URL."""
        self.answer = answer
        self.urls = []

    def fetch(self, url):
        self.urls.append(url)
        answer = self.answer(url) if callable(self.answer) else self.answer
        if isinstance(answer, Exception):
            raise answer
        if isinstance(answer, FetchResult):
            return answer
        # Differs by address, as real pages do.
        return FetchResult(url, text=f"{answer}<!-- {url} -->", content_type="text/html",
                           final_url=url)
