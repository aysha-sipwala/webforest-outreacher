"""Ticket B3: HEAD requests, and the polite requester the design audit asks the site through."""

import httpx
import pytest

from app.config import SECONDS_BETWEEN_REQUESTS
from app.services.fetcher import FetchError, HttpxFetcher, PageFetcher
from app.services.site_requests import (
    SiteRequester,
    Unchecked,
    is_same_site,
    site_refusal,
)
from crawl_support import Clock, FakeSite, no_network, page, redirect, resolver  # noqa: F401

pytestmark = pytest.mark.usefixtures("no_network")

HOME = "https://acme.ae/"
AGENT = "TestApp"
ROBOTS_OK = page("User-agent: *\nAllow: /\n", 200, "text/plain")


# --- HttpxFetcher.head -------------------------------------------------------


def head_fetcher(handler, **kwargs):
    kwargs.setdefault("resolve", resolver())
    return HttpxFetcher("TestApp/1.0", transport=httpx.MockTransport(handler), **kwargs)


def test_head_sends_a_head_request_with_the_honest_user_agent_and_reads_no_body():
    seen = []

    def handler(request):
        seen.append((request.method, request.headers["user-agent"]))
        return httpx.Response(200, headers={"Content-Type": "image/png; charset=x"}, content=b"X" * 50)

    result = head_fetcher(handler).head("https://acme.ae/a.png")
    assert seen == [("HEAD", "TestApp/1.0")]
    assert (result.status, result.content_type, result.text) == (200, "image/png", "")
    assert result.headers["content-type"].startswith("image/png")


def test_head_returns_a_redirect_without_following_it():
    calls = []

    def handler(request):
        calls.append(str(request.url))
        return httpx.Response(301, headers={"Location": "https://other.example/x"})

    result = head_fetcher(handler).head("https://acme.ae/old")
    assert result.redirect_to == "https://other.example/x"
    assert calls == ["https://acme.ae/old"]


def test_head_refuses_a_name_that_points_at_a_private_address():
    sent = []
    fetcher = head_fetcher(lambda r: sent.append(r) or httpx.Response(200),
                           resolve=resolver({"acme.ae": ["10.0.0.5"]}))
    with pytest.raises(FetchError) as error:
        fetcher.head("https://acme.ae/a.png")
    assert error.value.kind == "local_address" and sent == []


@pytest.mark.parametrize(
    "failure, kind",
    [(httpx.ReadTimeout("t"), "timeout"), (httpx.ConnectTimeout("t"), "connect_timeout")],
)
def test_head_failures_are_fetch_errors(failure, kind):
    def handler(request):
        raise failure

    with pytest.raises(FetchError) as error:
        head_fetcher(handler).head("https://acme.ae/a.png")
    assert error.value.kind == kind


def test_a_fetcher_without_head_says_so():
    class GetOnly(PageFetcher):
        name = "tinyfish"

        def fetch(self, url):
            raise AssertionError

    with pytest.raises(FetchError) as error:
        GetOnly().head("https://acme.ae/")
    assert error.value.kind == "unsupported"


# --- what is never requested -------------------------------------------------


@pytest.mark.parametrize(
    "url, same_site, refused",
    [("https://acme.ae/about", True, False),
     ("https://www.acme.ae/about", True, False),
     ("https://cdn.acme.ae/a.png", True, False),
     ("https://acme.ae/files/menu.pdf", True, False),  # a PDF may be checked
     ("https://evil-acme.ae/", False, True),
     ("https://acme.ae.evil.com/", False, True),
     ("https://notacme.ae/", False, True),
     ("https://www.facebook.com/acme", False, True),
     ("https://l.instagram.com/x", False, True),
     ("http://127.0.0.1/", False, True),
     ("http://localhost/", False, True),
     ("https://acme.ae/wp-login.php", True, True),
     ("https://acme.ae/cart", True, True),
     ("https://acme.ae/my-account/orders", True, True)],
)
def test_what_is_refused(url, same_site, refused):
    assert is_same_site("acme.ae", url) is same_site
    assert bool(site_refusal("acme.ae", url)) is refused


# --- the requester -----------------------------------------------------------


class Setup:
    def __init__(self, budget=90):
        self.clock = Clock()
        self.routes = {HOME + "robots.txt": ROBOTS_OK}
        self.site = FakeSite(self.routes, self.clock)
        self.budget = budget

    def requester(self, **kwargs):
        return SiteRequester(HOME, self.site, AGENT, self.budget, self.clock, self.clock.sleep,
                             **kwargs)


@pytest.fixture
def world():
    return Setup()


def test_a_head_request_is_a_head_and_the_first_one_waits_a_second(world):
    world.routes[HOME + "a"] = page("", 200, "text/html")
    start = world.clock()
    answer = world.requester().follow("HEAD", HOME + "a")
    assert (answer.status, answer.url) == (200, HOME + "a")
    # robots.txt (a GET of the text file), then the HEAD
    assert world.site.urls == [HOME + "robots.txt", HOME + "a"]
    assert world.site.methods == ["GET", "HEAD"]
    assert world.site.log[0][1] - start >= SECONDS_BETWEEN_REQUESTS


def test_requests_are_at_least_a_second_apart(world):
    requester = world.requester()
    for name in "abc":
        world.routes[HOME + name] = page("", 200)
        requester.follow("HEAD", HOME + name)
    log = world.site.log
    assert len(log) == 4
    assert all(later[1] - earlier[2] >= 1.0 for earlier, later in zip(log, log[1:]))


@pytest.mark.parametrize("delay, gap", [("5", 5.0), ("0.4", 1.0), ("0", 1.0)])
def test_crawl_delay_is_honoured_and_never_lowers_the_gap(world, delay, gap):
    world.routes[HOME + "robots.txt"] = page(f"User-agent: *\nCrawl-delay: {delay}\n", 200, "text/plain")
    world.routes[HOME + "a"] = page("", 200)
    world.routes[HOME + "b"] = page("", 200)
    requester = world.requester()
    requester.follow("HEAD", HOME + "a")
    requester.follow("HEAD", HOME + "b")
    (_, _, robots_end), (_, a_start, a_end), (_, b_start, _) = world.site.log
    assert b_start - a_end >= gap
    assert a_start - robots_end >= gap


def test_a_crawl_delay_longer_than_the_budget_stops_everything():
    world = Setup(budget=30)
    world.routes[HOME + "robots.txt"] = page("User-agent: *\nCrawl-delay: 60\n", 200, "text/plain")
    with pytest.raises(Unchecked, match="asks for 60s between requests") as stopped:
        world.requester().follow("HEAD", HOME + "a")
    assert stopped.value.kind == "robots"
    assert world.site.urls == [HOME + "robots.txt"]


def test_rules_for_another_robot_are_not_ours(world):
    world.routes[HOME + "robots.txt"] = page(
        "User-agent: SomeoneElse\nDisallow: /\nCrawl-delay: 50\n\nUser-agent: *\nAllow: /\n",
        200, "text/plain")
    world.routes[HOME + "a"] = page("", 200)
    assert world.requester().follow("HEAD", HOME + "a").status == 200


def test_rules_aimed_at_our_own_token_are_obeyed(world):
    world.routes[HOME + "robots.txt"] = page(
        "User-agent: TestApp\nDisallow: /private\n\nUser-agent: *\nAllow: /\n", 200, "text/plain")
    with pytest.raises(Unchecked, match="does not allow") as stopped:
        world.requester().follow("HEAD", HOME + "private/page")
    assert stopped.value.kind == "robots"
    assert world.site.urls == [HOME + "robots.txt"]  # the page itself was never requested


def test_disallowed_pages_are_not_requested_and_others_still_are(world):
    world.routes[HOME + "robots.txt"] = page("User-agent: *\nDisallow: /secret\n", 200, "text/plain")
    world.routes[HOME + "fine"] = page("", 200)
    requester = world.requester()
    with pytest.raises(Unchecked):
        requester.follow("HEAD", HOME + "secret/x")
    assert requester.follow("HEAD", HOME + "fine").status == 200
    assert world.site.urls == [HOME + "robots.txt", HOME + "fine"]  # robots.txt read once


@pytest.mark.parametrize("status", [429, 500, 502, 503])
def test_robots_that_cannot_be_read_means_hands_off(world, status):
    world.routes[HOME + "robots.txt"] = page("busy", status, "text/plain")
    requester = world.requester()
    for _ in range(2):
        with pytest.raises(Unchecked, match=f"HTTP {status}, so its rules are unknown"):
            requester.follow("HEAD", HOME + "a")
    assert world.site.urls == [HOME + "robots.txt"]


@pytest.mark.parametrize("status", [401, 403, 404, 410])
def test_other_robots_errors_mean_no_rules(world, status):
    world.routes[HOME + "robots.txt"] = page("no", status, "text/plain")
    world.routes[HOME + "a"] = page("", 200)
    assert world.requester().follow("HEAD", HOME + "a").status == 200


def test_robots_that_fails_to_load_means_hands_off(world):
    world.routes[HOME + "robots.txt"] = FetchError("timeout", "slow")
    with pytest.raises(Unchecked, match="robots.txt could not be read") as stopped:
        world.requester().follow("HEAD", HOME + "a")
    assert stopped.value.kind == "robots"


def test_every_origin_has_its_own_robots_txt(world):
    world.routes["http://acme.ae/robots.txt"] = page("User-agent: *\nDisallow: /\n", 200, "text/plain")
    world.routes[HOME + "a"] = page("", 200)
    requester = world.requester()
    assert requester.follow("HEAD", HOME + "a").status == 200
    with pytest.raises(Unchecked, match="does not allow"):
        requester.follow("GET", "http://acme.ae/")
    assert "http://acme.ae/robots.txt" in world.site.urls


def test_robots_that_moves_within_the_site_is_followed_and_elsewhere_is_not(world):
    world.routes[HOME + "robots.txt"] = redirect(HOME + "static/robots.txt")
    world.routes[HOME + "static/robots.txt"] = page("User-agent: *\nDisallow: /x\n", 200, "text/plain")
    with pytest.raises(Unchecked, match="does not allow"):
        world.requester().follow("HEAD", HOME + "x")
    other = Setup()
    other.routes[HOME + "robots.txt"] = redirect("https://evil-acme.ae/robots.txt")
    with pytest.raises(Unchecked, match="another domain") as stopped:
        other.requester().follow("HEAD", HOME + "a")
    assert stopped.value.kind == "robots"
    assert other.site.urls == [HOME + "robots.txt"]


@pytest.mark.parametrize(
    "target, reason",
    [("https://evil-acme.ae/x", "another domain"),
     ("https://www.facebook.com/x", "never fetched"),
     ("http://127.0.0.1/x", "never fetched"),
     ("https://acme.ae/wp-login.php", "log-in")],
)
def test_a_redirect_somewhere_forbidden_is_not_followed(world, target, reason):
    world.routes[HOME + "a"] = redirect(target)
    with pytest.raises(Unchecked, match=reason):
        world.requester().follow("HEAD", HOME + "a")
    assert target not in world.site.urls


def test_redirects_are_followed_by_hand_up_to_the_limit(world):
    for i in range(5):
        world.routes[HOME + f"r{i}"] = redirect(HOME + f"r{i + 1}")
    world.routes[HOME + "r5"] = page("", 200)
    answer = world.requester().follow("HEAD", HOME + "r0")
    assert (answer.status, answer.url) == (200, HOME + "r5")
    world.routes[HOME + "r5"] = redirect(HOME + "r6")
    world.routes[HOME + "r6"] = page("", 200)
    with pytest.raises(Unchecked, match="more than 5 redirects") as stopped:
        world.requester().follow("HEAD", HOME + "r0")
    assert stopped.value.kind == "redirects"
    assert HOME + "r6" not in world.site.urls


def test_stop_at_returns_the_redirect_itself(world):
    world.routes["http://acme.ae/"] = redirect(HOME)
    answer = world.requester().follow(
        "GET", "http://acme.ae/", stop_at=lambda target: target.startswith("https://")
    )
    assert (answer.status, answer.redirect_to) == (301, HOME)
    assert HOME not in world.site.urls


def test_the_budget_stops_the_requests():
    world = Setup(budget=3)
    requester = world.requester()
    world.routes[HOME + "a"] = page("", 200)
    for name in "abcdef":
        world.routes[HOME + name] = page("", 200)
    done, stopped = 0, None
    for name in "abcdef":
        try:
            requester.follow("HEAD", HOME + name)
            done += 1
        except Unchecked as why:
            stopped = why
            break
    assert stopped is not None and stopped.kind == "budget"
    assert done < 6
    assert requester.out_of_time()
    assert world.clock() - 1000 < 3 + 1.25  # it did not run on past its budget


def test_a_failed_request_says_what_failed(world):
    world.routes[HOME + "a"] = FetchError("dns", "no such host")
    with pytest.raises(Unchecked) as stopped:
        world.requester().follow("HEAD", HOME + "a")
    assert stopped.value.kind == "fetch:dns"


def test_a_redirect_to_an_unusable_address_is_not_followed(world):
    world.routes[HOME + "a"] = redirect("mailto:someone@acme.ae")
    with pytest.raises(Unchecked, match="unusable address"):
        world.requester().follow("HEAD", HOME + "a")


def test_a_request_that_would_start_exactly_at_the_budget_is_not_made():
    """robots.txt goes first (waits 1s, takes 0.25s), so the request itself would start at 2.25s."""
    world = Setup(budget=2.25)
    world.routes[HOME + "a"] = page("", 200)
    with pytest.raises(Unchecked) as stopped:
        world.requester().follow("HEAD", HOME + "a")
    assert stopped.value.kind == "budget"
    assert world.site.urls == [HOME + "robots.txt"]  # it got as far as the rules, no further


def test_a_request_that_starts_just_inside_the_budget_is_made():
    world = Setup(budget=2.26)
    world.routes[HOME + "a"] = page("", 200)
    world.requester().follow("HEAD", HOME + "a")
    assert HOME + "a" in world.site.urls


@pytest.mark.parametrize("status", [401, 403, 404, 410])
def test_the_body_of_a_robots_txt_that_is_not_there_is_never_read_as_rules(status):
    world = Setup()
    world.routes[HOME + "robots.txt"] = page("User-agent: *\nDisallow: /\n", status, "text/plain")
    world.routes[HOME + "a"] = page("", 200)
    requester = world.requester()
    requester.check(HOME + "a")  # does not raise
    assert requester.follow("HEAD", HOME + "a").status == 200
