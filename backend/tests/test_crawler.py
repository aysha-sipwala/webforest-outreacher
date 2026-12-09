import json
import sqlite3
import uuid
from contextlib import closing
from pathlib import Path
from urllib.parse import quote

import httpx
import pytest

from app.config import Settings, load_regions
from app.db import connect, run_migrations, utc_now
from app.services import crawler
from app.services.crawler import CrawlError, crawl_site
from app.services.fetcher import FetchError, FetchResult, HttpxFetcher, TinyFishUnavailable
from app.services.link_ranker import FOOTER, IMPRINT, KEYWORD, OTHER, rank
from app.services.page_parser import Link
from crawl_support import (  # noqa: F401  (no_network is a fixture)
    Clock,
    FakeSite,
    FakeTinyFish,
    fixture,
    linking,
    no_network,
    page,
    redirect,
    resolver,
)

pytestmark = pytest.mark.usefixtures("no_network")

HOME = "https://acme.ae/"
REGIONS = load_regions()


class Run:
    def __init__(self, tmp_path):
        self.data_dir = tmp_path / "data"
        self.db_path = self.data_dir / "app.db"
        run_migrations(self.db_path)
        self.clock = Clock()

    def __call__(self, routes, url="acme.ae", region="uae", tinyfish=None, takes=0.25, http=None,
                 **settings):
        self.audit_id = str(uuid.uuid4())
        with closing(connect(self.db_path)) as conn:
            conn.execute(
                "INSERT INTO audits (id, input_url, domain, region, created_at, updated_at) "
                "VALUES (?, ?, 'acme.ae', ?, ?, ?)",
                [self.audit_id, url, region, utc_now(), utc_now()],
            )
            conn.commit()
        settings.setdefault("app_name", "TestApp")
        self.site = FakeSite(routes, self.clock, takes)
        return crawl_site(
            self.audit_id,
            REGIONS[region],
            Settings(_env_file=None, **settings),
            http=http or self.site,
            tinyfish=tinyfish,
            db_path=self.db_path,
            data_dir=self.data_dir,
            clock=self.clock,
            sleep=self.clock.sleep,
        )

    def fails(self, routes, **kwargs):
        with pytest.raises(CrawlError) as error:
            self(routes, **kwargs)
        return str(error.value)

    def query(self, sql):
        with closing(connect(self.db_path)) as conn:
            return [dict(row) for row in conn.execute(sql, [self.audit_id]).fetchall()]

    def rows(self):
        return self.query("SELECT * FROM pages WHERE audit_id = ? ORDER BY created_at")

    def row(self, url):
        [row] = [r for r in self.rows() if r["url"] == url]
        return row

    def audit(self):
        return self.query("SELECT * FROM audits WHERE id = ?")[0]

    def events(self):
        sql = "SELECT * FROM event_log WHERE audit_id = ? ORDER BY created_at"
        return [json.loads(row["detail"]) for row in self.query(sql)]

    def read(self, relative):
        return (self.data_dir / relative).read_text(encoding="utf-8")


@pytest.fixture
def run(tmp_path):
    return Run(tmp_path)


def acme(**extra):
    """The saved homepage, with every internal page it links to."""
    routes = {HOME: page(fixture("home.html"))}
    for path in ["services", "blog/ten-facts-about-dental-implants-today", "steam-cleaning",
                 "about-us", "our-team/", "contact", "privacy", "impressum"]:
        routes[HOME + path] = page()
    return routes | extra


# --- storage ---------------------------------------------------------------


def test_stores_each_page_with_its_html_on_disk(run):
    result = run(acme())

    home = run.rows()[0]
    assert home["url"] == HOME
    assert home["http_status"] == 200
    assert home["title"] == "Acme Dental Clinic Dubai"
    assert home["meta_description"] == "Family dentistry in Jumeirah."
    assert home["h1_count"] == 1
    assert home["word_count"] > 50
    assert (home["fetched_via"], home["blocked"]) == ("httpx", 0)
    assert home["raw_html_path"] == f"html/{run.audit_id}/{home['id']}.html"
    assert run.read(home["raw_html_path"]).strip() == fixture("home.html").strip()

    audit = run.audit()
    assert audit["final_url"] == result.final_url == HOME
    assert audit["pages_crawled"] == len(run.rows()) == 9
    assert audit["status"] == "queued"  # status belongs to the orchestration ticket


def test_unknown_audit_is_refused(run):
    with pytest.raises(ValueError, match="No audit"):
        crawl_site("nope", REGIONS["uae"], Settings(_env_file=None), http=FakeSite({}, Clock()),
                   tinyfish=None, db_path=run.db_path, data_dir=run.data_dir)


# --- prioritisation --------------------------------------------------------


def test_homepage_then_named_pages_then_footer_then_the_rest(run):
    run(acme())
    assert run.site.pages_requested == [
        HOME,
        HOME + "about-us",
        HOME + "our-team/",
        HOME + "contact",
        HOME + "privacy",  # footer
        HOME + "impressum",  # footer; not a named page for the UAE
        HOME + "services",
        HOME + "steam-cleaning",
        HOME + "blog/ten-facts-about-dental-implants-today",
    ]


def test_impressum_comes_first_in_switzerland(run):
    run(acme(), region="ch")
    assert run.site.pages_requested[1] == HOME + "impressum"


def test_multilingual_names_follow_the_audit_region(run):
    arabic = quote("من-نحن")
    routes = {
        HOME: linking("/preise", f"/{arabic}", "/ueber-uns", "/a-propos"),
    }
    run(routes)
    assert run.site.pages_requested[1] == HOME + arabic

    run(routes, region="ch")
    assert run.site.pages_requested[1:3] == [HOME + "ueber-uns", HOME + "a-propos"]


@pytest.mark.parametrize(
    ("path", "text", "region", "expected"),
    [
        ("/about-us", "", "uae", KEYWORD),
        ("/aboutus.php", "", "uae", KEYWORD),
        ("/ourteam", "", "uae", KEYWORD),
        ("/p/12", "Our Story", "uae", KEYWORD),
        ("/de/uber-uns.html", "", "ch", KEYWORD),
        ("/p/3", "Über uns", "ch", KEYWORD),
        ("/%C3%A9quipe", "", "ch", KEYWORD),
        ("/mentions-legales", "", "ch", IMPRINT),
        ("/note-legali", "", "ch", IMPRINT),
        ("/kontakt", "", "uae", OTHER),
        ("/steam-cleaning", "Steam cleaning", "uae", OTHER),
        ("/blog/all-you-need-to-know-about-implants", "", "uae", OTHER),
    ],
)
def test_link_ranking(path, text, region, expected):
    link = Link("https://acme.ae" + path, text)
    assert rank(link, REGIONS[region].page_keywords) == expected


def test_footer_links_outrank_other_links():
    assert rank(Link(HOME + "privacy", in_footer=True), ["about"]) == FOOTER


def test_never_more_than_15_pages_and_named_ones_make_the_cut(run):
    paths = [f"/item-{n}" for n in range(40)] + ["/about", "/contact"]
    routes = {HOME: linking(*paths)} | {HOME + p[1:]: page() for p in paths}
    run(routes)
    assert len(run.site.pages_requested) == len(run.rows()) == 15
    assert run.site.pages_requested[1:3] == [HOME + "about", HOME + "contact"]


def test_failed_pages_count_towards_the_cap(run):
    run({HOME: linking(*[f"/gone-{n}" for n in range(40)])})  # all 404
    assert len(run.site.pages_requested) == 15


def test_a_dead_second_host_cannot_exceed_the_cap_or_be_asked_forever(run):
    links = [f"https://www.acme.ae/p{n}" for n in range(40)]
    run({HOME: linking(*links), "https://www.acme.ae/robots.txt": FetchError("connect")})
    assert run.site.urls.count("https://www.acme.ae/robots.txt") == 1
    assert len(run.rows()) == 15


def test_pages_found_deeper_in_the_site_are_crawled(run):
    run({HOME: linking("/about"), HOME + "about": linking("/team"), HOME + "team": page()})
    assert run.site.pages_requested == [HOME, HOME + "about", HOME + "team"]


# --- same site, social sites -----------------------------------------------


def test_only_same_domain_pages_are_requested(run):
    run(acme())
    assert all(url.startswith(HOME) for url in run.site.urls)
    for never in ["brochure.pdf", "wp-login", "add-to-cart"]:
        assert not any(never in url for url in run.site.urls)


def test_one_page_written_several_ways_is_fetched_once(run):
    links = ["/about", "/about/", "/about#team", "/about?utm_source=x",
             "https://www.acme.ae/about", "http://acme.ae/about", "/", "/index.html"]
    run({HOME: linking(*links), HOME + "about": page()})
    assert run.site.pages_requested == [HOME, HOME + "about"]


@pytest.mark.parametrize(
    "social",
    ["https://www.linkedin.com/in/someone", "https://ae.linkedin.com/company/x",
     "https://m.facebook.com/x", "https://instagram.com/x", "https://lnkd.in/abc",
     "https://fb.me/abc"],
)
def test_social_sites_are_never_requested_even_by_redirect(run, social):
    tinyfish = FakeTinyFish("<p>should not be asked</p>")
    routes = {HOME: linking(social, "/follow"), HOME + "follow": redirect(social)}
    result = run(routes, tinyfish=tinyfish)
    assert social not in run.site.urls and not tinyfish.urls
    assert result.skipped == [(HOME + "follow", "social")]


def test_a_homepage_that_redirects_to_social_fails(run):
    message = run.fails({HOME: redirect("https://facebook.com/acme")})
    assert "never fetched" in message
    assert "https://facebook.com/acme" not in run.site.urls


def test_a_social_address_is_refused_without_any_request(run):
    assert "never fetched" in run.fails({}, url="https://www.linkedin.com/company/acme")
    assert run.site.urls == []


# --- robots.txt ------------------------------------------------------------


def robots(text, status=200):
    return page(text, status, "text/plain")


def test_robots_rules_are_obeyed_including_wildcards(run):
    rules = "User-agent: *\nDisallow: /about\nDisallow: /*.php$\n"
    routes = {HOME + "robots.txt": robots(rules),
              HOME: linking("/about", "/team.php", "/contact"), HOME + "contact": page()}
    result = run(routes)
    assert run.site.urls == [HOME + "robots.txt", HOME, HOME + "contact"]
    assert sorted(reason for _, reason in result.skipped) == ["robots", "robots"]


def test_words_in_the_contact_url_do_not_select_robots_rules(run):
    rules = "User-agent: example-agency\nDisallow: /\n"
    run({HOME + "robots.txt": robots(rules), HOME: page()},
        crawler_contact_url="https://www.example-agency.com")
    assert run.site.pages_requested == [HOME]


def test_rules_for_this_crawler_by_name_are_obeyed(run):
    rules = "User-agent: TestApp\nDisallow: /\n\nUser-agent: *\nDisallow:\n"
    assert "robots.txt doesn't allow" in run.fails({HOME + "robots.txt": robots(rules)})
    assert run.site.pages_requested == []


def test_disallowed_homepage_fails_without_requesting_it(run):
    message = run.fails({HOME + "robots.txt": robots("User-agent: *\nDisallow: /\n")})
    assert "robots.txt doesn't allow" in message
    assert run.site.urls == [HOME + "robots.txt"]


@pytest.mark.parametrize("status", [429, 500, 503])
def test_unreadable_robots_means_stay_out(run, status):
    message = run.fails({HOME + "robots.txt": robots("", status), HOME: page()})
    assert f"HTTP {status}" in message
    assert run.site.pages_requested == []


@pytest.mark.parametrize("status", [403, 404, 410])
def test_a_missing_robots_file_allows_crawling(run, status):
    run({HOME + "robots.txt": robots("", status), HOME: page()})
    assert run.site.pages_requested == [HOME]


# --- delay -----------------------------------------------------------------


def gaps(site):
    return [later[1] - earlier[2] for earlier, later in zip(site.log, site.log[1:])]


def test_at_least_a_second_between_all_requests(run):
    routes = acme(**{HOME + "contact": redirect("/contact-us"), HOME + "contact-us": page()})
    run(routes)
    assert len(run.site.log) > 10
    assert min(gaps(run.site)) >= 1.0


@pytest.mark.parametrize(("asked", "expected"), [(3, 3.0), (60, 60.0), (0.1, 1.0)])
def test_the_full_crawl_delay_is_honoured_but_never_under_a_second(run, asked, expected):
    run(delayed(asked), crawl_time_budget_seconds=600)
    assert gaps(run.site) == pytest.approx([expected, expected])


def delayed(seconds):
    rules = f"User-agent: *\nCrawl-delay: {seconds}\n"
    return {HOME + "robots.txt": robots(rules), HOME: linking("/about"), HOME + "about": page()}


def test_a_page_whose_wait_would_outlast_the_budget_is_not_started(run):
    started = run.clock()
    result = run(delayed(60))  # the default budget is 90s

    assert run.site.pages_requested == [HOME]
    assert result.time_budget_exceeded
    assert run.clock() - started < 90  # it didn't sit out the second wait
    assert [e["reason"] for e in run.events()] == ["crawl_time_budget"]


def test_a_crawl_delay_longer_than_the_budget_fails_without_waiting(run):
    started = run.clock()
    message = run.fails(delayed(3600))
    assert "asks for 3600s between requests" in message and "90s" in message
    assert run.site.urls == [HOME + "robots.txt"]
    assert run.clock() - started < 5


def test_a_second_between_requests_includes_tinyfish_calls(run):
    called = []

    def render(url):
        called.append(run.clock())
        run.clock.now += 0.25
        return FetchResult(url, text=RENDERED, final_url=url)

    run(js_site(), tinyfish=FakeTinyFish(render))

    assert len(called) == 2
    for start in called:
        before = max(done for _, _, done in run.site.log if done <= start)
        assert start - before >= 1.0
        after = [begun for _, begun, _ in run.site.log if begun > start]
        assert all(begun - (start + 0.25) >= 1.0 for begun in after)


# --- robots.txt through the real fetcher ------------------------------------


def served(routes, dns=None):
    """The real HttpxFetcher over a mock transport, and the raw paths it asked for."""
    asked = []

    def handler(request):
        path = request.url.raw_path.decode("ascii")
        asked.append(path)
        status, headers, body = routes.get(path, (404, {}, b""))
        return httpx.Response(status, headers=headers, content=body)

    transport = httpx.MockTransport(handler)
    return HttpxFetcher("test", transport=transport, resolve=resolver(dns)), asked


def html_page(body):
    return 200, {"Content-Type": "text/html"}, body.encode()


@pytest.mark.parametrize(
    "content_type",
    ["application/octet-stream", "application/text", "binary/octet-stream", "image/png",
     "text/plain", "text/plain; charset=base64", None],
)
def test_robots_is_obeyed_whatever_its_content_type(run, content_type):
    headers = {"Content-Type": content_type} if content_type else {}
    http, asked = served({
        "/robots.txt": (200, headers, b"User-agent: *\nDisallow: /private\n"),
        "/": html_page('<a href="/private">p</a><a href="/about">a</a>'),
        "/about": html_page("About"),
    })
    result = run({}, http=http)
    assert asked == ["/robots.txt", "/", "/about"]
    assert result.skipped == [(HOME + "private", "robots")]


def test_dot_segments_cannot_get_around_robots(run):
    links = ["https://acme.ae/x/../private", "/x/%2e%2e/private", "https://acme.ae/./private",
             "https://acme.ae/a/b/../../about", "/go"]
    http, asked = served({
        "/robots.txt": (200, {}, b"User-agent: *\nDisallow: /private\n"),
        "/": html_page("".join(f'<a href="{href}">x</a>' for href in links)),
        "/about": html_page("About"),
        "/go": (302, {"Location": "https://acme.ae/y/%2E%2E/private/area"}, b""),
    })
    result = run({}, http=http)
    assert asked == ["/robots.txt", "/", "/about", "/go"]  # asked for exactly what was checked
    assert {reason for _, reason in result.skipped} == {"robots"}


# --- redirects to places that are never fetched ----------------------------

LOCAL = ["http://localhost/x", "http://127.0.0.1:8000/health", "http://[::1]/x",
         "http://10.0.0.1/x", "http://192.168.1.1/x", "http://169.254.169.254/latest/meta-data",
         "http://8.8.8.8/x", "http://127.1/x", "http://2130706433/x", "http://app.localhost/x",
         "http://printer.local/x"]


@pytest.mark.parametrize(
    "target",
    [*LOCAL, "https://facebook.com/robots.txt", "https://www.linkedin.com/robots.txt",
     "https://fb.me/robots.txt"],
)
def test_a_refused_robots_redirect_means_stay_out(run, target):
    message = run.fails({HOME + "robots.txt": redirect(target), HOME: page()})
    assert message.startswith("acme.ae's robots.txt redirects to ")
    assert message.endswith("which is never fetched, so nothing was crawled.")
    assert run.site.urls == [HOME + "robots.txt"]  # neither the target nor the homepage
    assert run.rows() == []


def test_a_refused_robots_redirect_on_a_second_host_skips_its_pages(run):
    result = run({HOME: linking("https://www.acme.ae/about"),
                  "https://www.acme.ae/robots.txt": redirect("https://facebook.com/robots.txt")})
    assert result.skipped == [("https://www.acme.ae/about", "robots_refused")]
    assert run.site.urls[-1] == "https://www.acme.ae/robots.txt"


def test_a_site_that_resolves_to_a_private_address_is_not_connected_to(run):
    http, asked = served({"/": html_page("x")}, dns={"acme.ae": ["192.168.1.10"]})
    assert run.fails({}, http=http) == (
        "acme.ae resolves to 192.168.1.10, a local or private address, which is never fetched."
    )
    assert asked == []


def test_a_robots_redirect_to_a_name_that_resolves_privately_means_stay_out(run):
    http, asked = served(
        {"/robots.txt": (301, {"Location": "https://rules.acme.ae/r.txt"}, b""),
         "/": html_page("x")},
        dns={"rules.acme.ae": ["127.0.0.1"]},
    )
    assert run.fails({}, http=http) == (
        "acme.ae's robots.txt redirects to rules.acme.ae, which is never fetched, "
        "so nothing was crawled."
    )
    assert asked == ["/robots.txt"]


def test_a_page_on_a_host_that_resolves_privately_is_not_connected_to(run):
    http, asked = served(
        {"/": html_page('<a href="https://www.acme.ae/inside">x</a>')},
        dns={"www.acme.ae": ["10.0.0.7"]},
    )
    run({}, http=http)
    row = run.row("https://www.acme.ae/inside")
    assert row["fetch_error"] == "local_address: www.acme.ae resolves to 10.0.0.7"
    assert asked == ["/robots.txt", "/"]


def test_a_homepage_redirect_to_a_subdomain_that_resolves_privately_is_refused(run):
    http, asked = served(
        {"/": (302, {"Location": "https://intra.acme.ae/start"}, b"")},
        dns={"intra.acme.ae": ["172.16.0.2"]},
    )
    assert "intra.acme.ae resolves to 172.16.0.2" in run.fails({}, http=http)
    assert asked == ["/robots.txt", "/"]


@pytest.mark.parametrize("target", LOCAL)
def test_a_page_redirect_to_a_local_or_ip_address_is_refused(run, target):
    result = run({HOME: linking("/go"), HOME + "go": redirect(target)})
    assert result.skipped == [(HOME + "go", "local_address")]
    assert run.site.pages_requested == [HOME, HOME + "go"]

    assert "local or IP address" in run.fails({HOME: redirect(target)})
    assert run.site.urls == [HOME + "robots.txt", HOME]


# --- every redirect target is checked ---------------------------------------

CLOSED = ["/login", "/en/sign-in/", "/signin.php", "/account", "/my-account/orders", "/admin",
          "/wp-admin/", "/logout", "/cart", "/checkout?step=1", "/?action=login",
          "/brochure.pdf", "/%61dmin", "/de/mein-konto", "/panier", "/carrello"]


@pytest.mark.parametrize("target", CLOSED)
def test_a_redirect_to_a_skipped_path_stops_that_page(run, target):
    tinyfish = FakeTinyFish(RENDERED)
    run({HOME: linking("/portal", "/about"), HOME + "portal": redirect(target),
         HOME + "about": page()}, tinyfish=tinyfish)

    url = HOME + target[1:]
    assert run.site.pages_requested == [HOME, HOME + "about", HOME + "portal"]
    row = run.row(HOME + "portal")
    assert row["fetch_error"] == f"skipped_redirect: to {url}, which is never crawled"
    assert (row["raw_html_path"], row["title"], row["blocked"]) == (None, None, 0)
    assert tinyfish.urls == []


def test_a_skipped_path_later_in_a_redirect_chain_is_not_requested(run):
    run({HOME: linking("/portal"), HOME + "portal": redirect("/step"),
         HOME + "step": redirect("/login?next=/portal")})
    assert run.site.pages_requested == [HOME, HOME + "portal", HOME + "step"]
    assert run.row(HOME + "portal")["fetch_error"].startswith("skipped_redirect: ")


def test_a_homepage_that_redirects_to_a_login_page_fails(run):
    assert run.fails({HOME: redirect("/login")}) == (
        "acme.ae's homepage redirects to https://acme.ae/login, which is never crawled."
    )
    assert run.site.pages_requested == [HOME]


@pytest.mark.parametrize(
    ("target", "reason"),
    [("https://elsewhere.com/login", "off_site"), ("https://linkedin.com/login", "social"),
     ("http://127.0.0.1/admin", "local_address")],
)
def test_later_hops_get_the_site_checks_too(run, target, reason):
    result = run({HOME: linking("/a"), HOME + "a": redirect("/b"), HOME + "b": redirect(target)})
    assert result.skipped == [(HOME + "a", reason)]
    assert run.site.pages_requested == [HOME, HOME + "a", HOME + "b"]


def test_a_redirect_to_a_host_that_resolves_privately_is_not_connected_to(run):
    http, asked = served(
        {"/": html_page('<a href="/portal">x</a>'),
         "/portal": (302, {"Location": "https://www.acme.ae/inside"}, b"")},
        dns={"www.acme.ae": ["10.0.0.7"]},
    )
    run({}, http=http)
    assert run.row(HOME + "portal")["fetch_error"] == (
        "local_address: www.acme.ae resolves to 10.0.0.7"
    )
    assert asked == ["/robots.txt", "/", "/portal"]


def moved_to(domain):
    return f"acme.ae redirects to {domain}. Run the audit on {domain} instead."


@pytest.mark.parametrize(
    ("target", "domain"),
    [("https://elsewhere.com/robots.txt", "elsewhere.com"),
     ("https://www.new-name.ae/", "new-name.ae"),
     ("https://acme.ae.evil.com/robots.txt", "acme.ae.evil.com")],
)
def test_a_robots_redirect_to_another_domain_says_to_audit_that_one(run, target, domain):
    assert run.fails({HOME + "robots.txt": redirect(target), HOME: page()}) == moved_to(domain)
    assert run.site.urls == [HOME + "robots.txt"]
    assert run.rows() == []


def test_a_homepage_redirect_to_another_domain_says_to_audit_that_one(run):
    assert run.fails({HOME: redirect("https://www.new-name.ae/en")}) == moved_to("new-name.ae")


@pytest.mark.parametrize("status", [301, 302, 307, 308])
def test_a_site_that_moved_every_path_says_to_audit_the_new_domain(run, status):
    asked = []

    def handler(request):
        asked.append(str(request.url))
        moved = f"https://new-name.ae{request.url.raw_path.decode('ascii')}"
        return httpx.Response(status, headers={"Location": moved})

    http = HttpxFetcher("test", transport=httpx.MockTransport(handler), resolve=resolver())
    assert run.fails({}, http=http) == moved_to("new-name.ae")
    assert asked == [HOME + "robots.txt"]  # nothing is requested from the new domain


@pytest.mark.parametrize("target", ["https://acme.ae/login", "/wp-admin/robots.txt"])
def test_a_robots_redirect_to_a_closed_area_means_stay_out(run, target):
    message = run.fails({HOME + "robots.txt": redirect(target), HOME: page()})
    assert "robots.txt redirects to " in message
    assert run.site.urls == [HOME + "robots.txt"]


@pytest.mark.parametrize(
    "target",
    ["mailto:admin@acme.ae", "ftp://acme.ae/robots.txt", "https://user:pw@acme.ae/robots.txt",
     "http://[broken", "#top"],
)
def test_a_robots_redirect_to_an_unusable_address_means_stay_out(run, target):
    assert run.fails({HOME + "robots.txt": redirect(target), HOME: page()}) == (
        "acme.ae's robots.txt redirects to an unusable address, which is never fetched, "
        "so nothing was crawled."
    )
    assert run.site.urls == [HOME + "robots.txt"]


@pytest.mark.parametrize(
    "target",
    ["https://www.acme.ae/robots.txt", "https://cdn.acme.ae/rules.txt", "/files/robots.txt"],
)
def test_a_robots_redirect_within_the_domain_is_followed_and_obeyed(run, target):
    url = target if target.startswith("http") else HOME + target[1:]
    result = run({HOME + "robots.txt": redirect(target),
                  url: robots("User-agent: *\nDisallow: /about\n"),
                  HOME: linking("/about"), HOME + "about": page()})
    assert result.skipped == [(HOME + "about", "robots")]


@pytest.mark.parametrize(
    "answer",
    [FetchResult("", text="word " * 60, final_url=HOME + "login"),
     FetchResult("", text="word " * 60, final_url=HOME + "my-account/")],
)
def test_a_tinyfish_result_that_ended_on_a_skipped_path_is_thrown_away(run, answer):
    run({HOME: page(fixture("js_shell.html"))}, tinyfish=FakeTinyFish(answer))
    [home] = run.rows()
    assert (home["fetched_via"], home["rendered_html_path"]) == ("httpx", None)


# --- pages that redirect by script or meta refresh -------------------------


def shell(head="", script=""):
    return page(f"<html><head>{head}<script>{script}</script></head><body></body></html>")


def refresh(content):
    return f'<meta http-equiv="Refresh" content="{content}">'


@pytest.mark.parametrize(
    "answer",
    [
        shell(script="window.location = 'https://www.facebook.com/acme';"),
        shell(script='location.href="https://elsewhere.com/"'),
        shell(script='document.location.replace("//instagram.com/acme")'),
        shell(script='top.location.assign("https:\\/\\/lnkd.in\\/x")'),
        shell(script="self.location=`https://fb.me/x`"),
        shell(refresh("0; url=https://linkedin.com/company/acme")),
        shell(refresh("3;URL='https://elsewhere.com/'")),
        shell(refresh("0,http://127.0.0.1/")),
        shell(refresh("0; url=/login")),
        shell(script="location.href = '/my-account';"),
        shell(f"<noscript>{refresh('0;url=https://facebook.com/x')}</noscript>"),
        page('<html><head><script src=a.js></script></head>'
             '<body onload="location=\'https://elsewhere.com/\'"></body></html>'),
    ],
)
def test_a_page_that_redirects_away_is_never_sent_to_tinyfish(run, answer):
    tinyfish = FakeTinyFish(RENDERED)
    run({HOME: linking("/about"), HOME + "about": answer}, tinyfish=tinyfish)

    assert tinyfish.urls == []
    about = run.row(HOME + "about")
    assert (about["fetched_via"], about["blocked"], about["word_count"]) == ("httpx", 0, None)


@pytest.mark.parametrize(
    "answer",
    [
        shell(script="window.location = '/en/';"),
        shell(script="if (location.href == 'https://elsewhere.com/') {}"),
        shell(script="var home = 'https://facebook.com/acme';"),
        shell(refresh("300")),
        shell(refresh("0; url=https://www.acme.ae/en/")),
    ],
)
def test_a_page_that_stays_on_the_site_still_goes_to_tinyfish(run, answer):
    tinyfish = FakeTinyFish(RENDERED)
    run({HOME: linking("/about"), HOME + "about": answer}, tinyfish=tinyfish)
    assert tinyfish.urls == [HOME + "about"]


# --- decode and save errors -------------------------------------------------


def test_an_undecodable_page_fails_alone(run):
    bad = (200, {"Content-Type": "text/html; charset=base64"}, b"<p>x</p>")
    http, _ = served({"/": html_page('<a href="/about">a</a><a href="/contact">c</a>'),
                      "/about": bad, "/contact": html_page("Contact")})
    run({}, http=http)
    about = run.row(HOME + "about")
    assert about["fetch_error"] == "decode: unusable charset base64"
    assert about["raw_html_path"] is None
    assert run.row(HOME + "contact")["raw_html_path"]

    http, _ = served({"/": bad})
    assert run.fails({}, http=http) == (
        "acme.ae's homepage couldn't be decoded (unusable charset base64)."
    )


def saved_files(run):
    return sorted(p.name for p in (run.data_dir / "html").rglob("*.html"))


THREE_PAGES = {HOME: linking("/about", "/contact"), HOME + "about": page(),
               HOME + "contact": page()}


def disk_full_on_write(monkeypatch, number):
    real, writes = Path.write_bytes, []

    def write(path, data):
        writes.append(path)
        real(path, data[:5])  # a partial file is left behind
        if len(writes) == number:
            raise OSError(28, "No space left on device")
        return real(path, data)

    monkeypatch.setattr(Path, "write_bytes", write)


def test_a_disk_error_fails_that_page_only(run, monkeypatch):
    disk_full_on_write(monkeypatch, 2)
    result = run(THREE_PAGES)

    about = run.row(HOME + "about")
    assert about["fetch_error"] == "save_failed: No space left on device"
    assert (about["raw_html_path"], about["title"], about["word_count"]) == (None, None, None)
    assert result.pages[1].fetch_error == about["fetch_error"]
    assert run.row(HOME + "contact")["raw_html_path"]
    assert run.audit()["pages_crawled"] == 2 == len(saved_files(run))


def test_a_disk_error_on_the_homepage_fails_the_crawl(run, monkeypatch):
    disk_full_on_write(monkeypatch, 1)
    assert run.fails(THREE_PAGES) == (
        "Couldn't save acme.ae's homepage (No space left on device)."
    )
    assert run.rows()[0]["fetch_error"] == "save_failed: No space left on device"
    assert saved_files(run) == []


def refuse_inserts(run, condition):
    with closing(connect(run.db_path)) as conn:
        conn.execute(
            f"CREATE TRIGGER refuse BEFORE INSERT ON pages WHEN {condition} "
            "BEGIN SELECT RAISE(ABORT, 'database or disk is full'); END"
        )
        conn.commit()


def test_a_database_error_fails_that_page_only(run):
    refuse_inserts(run, "NEW.url LIKE '%about' AND NEW.raw_html_path IS NOT NULL")
    run(THREE_PAGES)
    assert run.row(HOME + "about")["fetch_error"] == "save_failed: database or disk is full"
    assert run.row(HOME + "contact")["raw_html_path"]
    assert run.audit()["pages_crawled"] == 2 == len(saved_files(run))


def test_a_page_the_database_will_not_take_at_all_is_still_reported(run):
    refuse_inserts(run, "NEW.url LIKE '%about'")
    result = run(THREE_PAGES)
    assert [r["url"] for r in run.rows()] == [HOME, HOME + "contact"]
    assert result.pages[1].fetch_error == "save_failed: database or disk is full"
    assert result.pages[1].raw_html_path is None


def test_a_database_error_on_the_homepage_fails_the_crawl(run):
    refuse_inserts(run, "1")
    assert run.fails(THREE_PAGES) == (
        "Couldn't save acme.ae's homepage (database or disk is full)."
    )
    assert saved_files(run) == []


def test_an_unexpected_error_on_the_homepage_is_a_crawl_error(run, monkeypatch):
    def broken(html, url):
        raise RecursionError("too deep")

    monkeypatch.setattr(crawler, "parse_page", broken)
    assert run.fails({HOME: page()}) == "Couldn't read acme.ae's homepage (RecursionError)."


def test_look_alikes_of_the_foreign_skip_words_are_still_crawled(run):
    wanted = ["basketball", "krankenkasse", "kontakt", "kontoeroeffnung", "anmeldung",
              "panier-garni", "connexions-locales", "carrelli-elevatori", "accedi-ai-corsi"]
    run({HOME: linking(*[f"/{path}" for path in wanted])}
        | {HOME + path: page() for path in wanted})
    assert sorted(run.site.pages_requested[1:]) == sorted(HOME + path for path in wanted)


# --- backslashes ------------------------------------------------------------


def test_backslashes_are_read_as_slashes_and_checked_against_robots(run):
    links = ["\\private", "\\\\acme.ae\\private", "..\\private", "\\about"]
    http, asked = served({
        "/robots.txt": (200, {}, b"User-agent: *\nDisallow: /private\n"),
        "/": html_page('<base href="https://acme.ae/en/">'
                       + "".join(f'<a href="{href}">x</a>' for href in links)),
        "/about": html_page("About"),
    })
    result = run({}, http=http)
    assert asked == ["/robots.txt", "/", "/about"]
    assert result.skipped == [(HOME + "private", "robots")]


# --- skipped links ----------------------------------------------------------


def test_skip_filters_match_whole_segments_only(run):
    wanted = ["cartilage-treatment", "carte-cadeau", "blog-outreach", "checkout-our-work",
              "catalogue/logout-procedures-explained", "search?q=cartoons",
              "accounting-services", "accounts", "administration", "admin-support",
              "design-inspiration", "my-accountant"]
    unwanted = ["cart", "shop/cart/", "Checkout", "logout", "log-out.aspx", "signout",
                "wp-login.php", "wp-admin/index.php", "?add-to-cart=3", "?action=logout",
                "index.php?route=checkout/cart", "login", "en/login.php", "signin", "Sign-In/",
                "account", "my-account/orders", "admin", "admin/users", "?action=login",
                "%61dmin", "%61dmin/users", "my%2Daccount", "basket", "de/Warenkorb", "kasse",
                "mein-konto", "konto/", "anmelden.html", "fr/panier", "mon-compte", "connexion",
                "it/carrello", "il-mio-account", "accedi"]
    routes = {HOME: linking(*[f"/{path}" for path in wanted + unwanted])}
    run(routes | {HOME + path: page() for path in wanted})
    assert sorted(run.site.pages_requested[1:]) == sorted(HOME + path for path in wanted)


# --- redirects -------------------------------------------------------------


def test_homepage_redirect_to_www_sets_final_url(run):
    run({HOME: redirect("https://www.acme.ae/en/"),
         "https://www.acme.ae/en/": linking("/about"),
         "https://www.acme.ae/about": page()})
    assert run.audit()["final_url"] == "https://www.acme.ae/en/"
    assert run.rows()[0]["url"] == "https://www.acme.ae/en/"
    assert len(run.rows()) == 2


def test_homepage_may_move_to_a_subdomain(run):
    run({HOME: redirect("https://de.acme.ae/"), "https://de.acme.ae/": linking("/team"),
         "https://de.acme.ae/team": page()})
    assert [r["url"] for r in run.rows()] == ["https://de.acme.ae/", "https://de.acme.ae/team"]


def test_homepage_redirect_to_another_domain_fails(run):
    message = run.fails({HOME: redirect("https://new-name.ae/")})
    assert "redirects to new-name.ae" in message
    assert "https://new-name.ae/" not in run.site.urls
    assert run.rows() == []


def test_inner_redirect_off_the_site_is_not_followed(run):
    result = run({HOME: linking("/go"), HOME + "go": redirect("https://elsewhere.com/")})
    assert "https://elsewhere.com/" not in run.site.urls
    assert result.skipped == [(HOME + "go", "off_site")]


def test_a_trailing_slash_redirect_is_not_a_duplicate(run):
    run({HOME: linking("/about"), HOME + "about": redirect("/about/"), HOME + "about/": page()})
    assert [r["url"] for r in run.rows()] == [HOME, HOME + "about/"]


def test_two_links_to_one_page_store_it_once(run):
    run({HOME: linking("/about", "/who"), HOME + "about": page(),
         HOME + "who": redirect("/about")})
    assert [r["url"] for r in run.rows()] == [HOME, HOME + "about"]


def test_homepage_redirect_loop_fails(run):
    routes = {HOME: redirect("/a"), HOME + "a": redirect("/")}
    assert run.fails(routes) == "acme.ae redirects in a loop."
    assert len(run.site.pages_requested) == 11


def test_inner_redirect_loop_does_not_stop_the_crawl(run):
    run({HOME: linking("/about", "/contact"), HOME + "about": redirect("/about"),
         HOME + "contact": page()})
    assert run.row(HOME + "about")["http_status"] is None
    assert run.row(HOME + "contact")["http_status"] == 200


# --- http-only, www-only, unreachable --------------------------------------


@pytest.mark.parametrize("kind", ["connect", "connect_timeout", "tls"])
def test_http_only_site(run, kind):
    down = FetchError(kind)
    run({HOME + "robots.txt": down, "https://www.acme.ae/robots.txt": down,
         "http://acme.ae/": linking("/about"), "http://acme.ae/about": page()})
    assert run.audit()["final_url"] == "http://acme.ae/"
    assert len(run.rows()) == 2


def test_site_that_only_exists_with_www(run):
    run({HOME + "robots.txt": FetchError("dns"), "https://www.acme.ae/": page()})
    assert run.audit()["final_url"] == "https://www.acme.ae/"
    assert "http://acme.ae/robots.txt" not in run.site.urls


def every_address(error):
    hosts = ["acme.ae", "www.acme.ae"]
    return {f"{s}://{h}/robots.txt": error for s in ("https", "http") for h in hosts}


@pytest.mark.parametrize(
    ("kind", "message", "requests"),
    [
        ("dns", "Couldn't find acme.ae. Check the address is spelled correctly.", 2),
        ("connect", "Couldn't connect to acme.ae.", 4),
        ("connect_timeout", "Site didn't respond within 15s", 2),  # not 4 x 15s
        ("tls", "acme.ae's security certificate is invalid, and it doesn't answer over http.", 4),
        ("timeout", "Site didn't respond within 15s", 1),
    ],
)
def test_unreachable_site(run, kind, message, requests):
    assert run.fails(every_address(FetchError(kind))) == message
    assert len(run.site.urls) == requests


def test_homepage_that_times_out(run):
    assert run.fails({HOME: FetchError("timeout")}) == "Site didn't respond within 15s"
    assert run.rows()[0]["http_status"] is None


@pytest.mark.parametrize("bad", ["", "not a url", "192.168.1.1", "ftp://acme.ae"])
def test_invalid_address_fails_without_any_request(run, bad):
    run.fails({}, url=bad)
    assert run.site.urls == []


# --- blocks ----------------------------------------------------------------


def thin(body, status=200, headers=None):
    """A near-empty page with a script: what both bot checks and JS apps look like."""
    html = f"<html><head><script src=a.js></script></head><body>{body}</body></html>"
    return page(html, status, headers=headers)


BLOCKS = {
    "403": page("Forbidden", 403),
    "429": page("Slow down", 429),
    "cloudflare_503": page(fixture("challenge.html"), 503),
    "cloudflare_200": page(fixture("challenge.html"), 200),
    "cloudflare_header": page("", 503, headers={"cf-mitigated": "challenge"}),
    "status_202": thin("", 202),
    "aws_waf_header": thin("", headers={"x-amzn-waf-action": "challenge"}),
    "siteground_header": thin("", headers={"sg-captcha": "challenge"}),
    "siteground_refresh": thin('<meta http-equiv="refresh" content="0;/.well-known/sgcaptcha/">'),
    "datadome": thin('<script src="https://geo.captcha-delivery.com/c.js"></script>'),
    "imperva": thin('<iframe src="/_Incapsula_Resource?x=1"></iframe>'),
    "sucuri": thin("<script>var sucuri_cloudproxy_js=1</script>"),
    "wording": thin("<p>Checking your browser before you continue.</p>"),
    # Anubis explains itself at length, so the page is not "thin".
    "anubis": page(
        "<html><head><title>Making sure you&#39;re not a bot!</title></head><body>"
        '<script id="anubis_challenge" type="application/json">{}</script>'
        + "<p>You are seeing this because the administrator set up a challenge.</p>" * 10
        + "</body></html>"
    ),
    "anubis_script_only": page(
        '<html><head><script src="/.within.website/x/cmd/anubis/static/js/main.mjs"></script>'
        "</head><body>" + "<p>Einen Moment bitte.</p>" * 30 + "</body></html>"
    ),
    "long_page_with_bot_check_title": page(
        "<html><head><title>One moment, please...</title><script></script></head><body>"
        + "<p>word</p>" * 80 + "</body></html>"
    ),
    "not_a_bot": thin("<p>Making sure you&#8217;re not a bot!</p>"),
    "request_verified": thin("<p>Please wait while your request is\n being verified...</p>"),
    "one_moment": thin("<h1>One moment, please...</h1>"),
    "verify_browser": thin("<p>Please wait while we verify your browser.</p>"),
    "unavailable_503": thin("<p>One moment, please...</p>", 503),
    "noscript_wording": thin("<noscript>Enable JavaScript and cookies to continue</noscript>"),
    "split_by_tags": thin("<p>Please wait while your <em>request</em> is<br>being verified</p>"),
    "title_phrase": page(
        "<html><head><title>Checking your browser - acme</title><script></script></head></html>"
    ),
}


@pytest.mark.parametrize("name", BLOCKS)
def test_a_blocked_page_is_recorded_and_never_sent_to_tinyfish(run, name):
    tinyfish = FakeTinyFish(fixture("rendered.html"))
    run({HOME: linking("/about", "/contact"), HOME + "about": BLOCKS[name],
         HOME + "contact": page()}, tinyfish=tinyfish)

    about = run.row(HOME + "about")
    assert (about["blocked"], about["http_status"]) == (1, BLOCKS[name].status)
    assert about["fetch_error"] == f"blocked: HTTP {BLOCKS[name].status}"
    assert (about["raw_html_path"], about["rendered_html_path"], about["title"]) == (None,) * 3
    assert tinyfish.urls == [] and run.events() == []
    assert run.row(HOME + "contact")["blocked"] == 0  # the crawl carries on


@pytest.mark.parametrize("name", BLOCKS)
def test_blocked_homepage_fails_and_records_it(run, name):
    tinyfish = FakeTinyFish(fixture("rendered.html"))
    assert "blocked the crawler" in run.fails({HOME: BLOCKS[name]}, tinyfish=tinyfish)
    [row] = run.rows()
    assert (row["blocked"], row["raw_html_path"]) == (1, None)
    assert tinyfish.urls == []


def test_a_form_with_a_captcha_is_not_a_block(run):
    contact = thin('<h1>Contact</h1><div class="g-recaptcha h-captcha cf-turnstile"></div>')
    run({HOME: linking("/contact"), HOME + "contact": contact})
    assert run.row(HOME + "contact")["blocked"] == 0


def test_bot_check_wording_in_a_full_article_is_not_a_block(run):
    article = "<p>" + "word " * 80 + "Why sites ask: are you a robot?</p>"
    run({HOME: thin(article)})
    assert run.rows()[0]["blocked"] == 0


def test_a_title_that_only_starts_like_a_bot_check_is_not_a_block(run):
    html = ("<html><head><title>One moment, please: our story</title></head><body>"
            + "word " * 80 + "</body></html>")
    run({HOME: page(html)})
    assert run.rows()[0]["blocked"] == 0


IN_SCRIPT_ONLY = [
    "Checking your browser", "One moment, please...", "Please verify you are human",
    "Please wait while your request is being verified", "Making sure you're not a bot!",
    "Just a moment", "Enable JavaScript and cookies to continue",
]


@pytest.mark.parametrize("phrase", IN_SCRIPT_ONLY)
def test_a_phrase_inside_a_script_is_not_a_bot_check(run, phrase):
    app = thin(f'<script>var messages = {{ loading: "{phrase}" }};</script>'
               f"<template><p>{phrase}</p></template><style>/* {phrase} */</style>")
    tinyfish = FakeTinyFish(RENDERED)
    run({HOME: app}, tinyfish=tinyfish)

    [home] = run.rows()
    assert (home["blocked"], home["fetched_via"]) == (0, "tinyfish")
    assert tinyfish.urls == [HOME]


@pytest.mark.parametrize(
    "answer",
    [fixture("challenge.html"), "<p>Please verify you are human</p>" + "<p>please wait</p>" * 20],
    ids=["cloudflare", "wording"],
)
def test_a_bot_check_returned_by_tinyfish_is_thrown_away(run, answer):
    run({HOME: page(fixture("js_shell.html"))}, tinyfish=FakeTinyFish(answer))
    [home] = run.rows()
    assert (home["fetched_via"], home["rendered_html_path"]) == ("httpx", None)


# --- JavaScript pages ------------------------------------------------------


def test_javascript_shell_uses_tinyfish_and_keeps_the_original(run):
    tinyfish = FakeTinyFish(fixture("rendered.html"))
    run({HOME: page(fixture("js_shell.html")), HOME + "about-us": page()}, tinyfish=tinyfish)

    home = run.rows()[0]
    assert (home["fetched_via"], home["http_status"]) == ("tinyfish", 200)
    assert "viewport" in run.read(home["raw_html_path"])
    assert home["rendered_html_path"] == f"html/{run.audit_id}/{home['id']}.rendered.html"
    assert "Sara Mansoori" in run.read(home["rendered_html_path"])
    assert home["fetch_error"] is None
    assert home["title"] == "Acme App"
    assert (home["h1_count"], home["word_count"]) == (None, None)
    assert len(run.rows()) == 2  # the link came from the rendered page
    assert run.events()[0] == {"url": HOME, "reason": "javascript"}


def test_links_listed_by_tinyfish_are_followed(run):
    answer = FetchResult("", text="<p>" + "word " * 60 + "</p>", final_url=HOME,
                         links=(HOME + "team", "https://linkedin.com/x"))
    run({HOME: page(fixture("js_shell.html")), HOME + "team": page()},
        tinyfish=FakeTinyFish(answer))
    assert run.site.pages_requested == [HOME, HOME + "team"]


def test_a_thin_page_that_really_is_thin_stays_httpx(run):
    thin = "<html><head><script src=a.js></script></head><body><h1>Hi</h1></body></html>"
    run({HOME: page(thin)}, tinyfish=FakeTinyFish("<h1>Hi</h1>"))
    [home] = run.rows()
    assert (home["fetched_via"], home["word_count"], home["h1_count"]) == ("httpx", 1, 1)


def test_unchecked_shell_is_not_measured(run):
    run({HOME: page(fixture("js_shell.html"))}, tinyfish=None)
    [home] = run.rows()
    assert (home["h1_count"], home["word_count"]) == (None, None)
    assert home["raw_html_path"]


def test_ordinary_and_failed_pages_never_use_tinyfish(run):
    tinyfish = FakeTinyFish("<p>x</p>")
    run(acme(**{HOME + "about-us": FetchError("timeout"), HOME + "contact": page("", 500)}),
        tinyfish=tinyfish)
    assert tinyfish.urls == [] and run.events() == []


# --- TinyFish failing ------------------------------------------------------

RENDERED = "<p>" + "word " * 60 + "</p>"


def js_site(*names):
    """A normal homepage linking to JavaScript-only pages."""
    names = names or ("about", "contact")
    shells = {HOME + name: page(fixture("js_shell.html")) for name in names}
    return {HOME: linking(*[f"/{name}" for name in names])} | shells


def test_tinyfish_outage_turns_it_off_for_the_rest_of_the_audit(run):
    tinyfish = FakeTinyFish(TinyFishUnavailable("HTTP 429 RATE_LIMIT_EXCEEDED"))
    result = run(js_site(), tinyfish=tinyfish)

    assert tinyfish.urls == [HOME + "about"]  # the fetcher has already retried once
    assert result.tinyfish_off == "HTTP 429 RATE_LIMIT_EXCEEDED"
    assert [r["fetched_via"] for r in run.rows()] == ["httpx"] * 3
    assert [e["reason"] for e in run.events()] == ["javascript", "tinyfish_unavailable"]


def test_tinyfish_failing_on_one_page_keeps_it_on(run):
    tinyfish = FakeTinyFish(
        lambda url: FetchError("bot_blocked") if url.endswith("about") else RENDERED
    )
    run(js_site(), tinyfish=tinyfish)
    assert run.row(HOME + "about")["fetched_via"] == "httpx"
    assert run.row(HOME + "contact")["fetched_via"] == "tinyfish"


def test_tinyfish_result_from_another_site_is_thrown_away(run):
    answer = FetchResult("", text=RENDERED, final_url="https://elsewhere.com/")
    run({HOME: page(fixture("js_shell.html"))}, tinyfish=FakeTinyFish(answer))
    [home] = run.rows()
    assert (home["fetched_via"], home["rendered_html_path"]) == ("httpx", None)


def test_each_new_audit_tries_tinyfish_again(run):
    tinyfish = FakeTinyFish(TinyFishUnavailable("HTTP 503"))
    run(js_site(), tinyfish=tinyfish)
    run(js_site(), tinyfish=tinyfish)
    assert len(tinyfish.urls) == 2


# --- TinyFish daily limit --------------------------------------------------


def counts(run):
    with closing(connect(run.db_path)) as conn:
        rows = conn.execute("SELECT key, value FROM app_state").fetchall()
    return {row["key"]: row["value"] for row in rows}


def test_each_tinyfish_url_is_counted_per_utc_day(run):
    run(js_site(), tinyfish=FakeTinyFish(RENDERED))
    [(key, value)] = counts(run).items()
    assert key == f"tinyfish_fetches_{utc_now()[:10]}"
    assert value == "2"


def test_the_default_limit_is_500():
    assert Settings(_env_file=None).tinyfish_daily_limit == 500


def test_at_the_limit_only_httpx_is_used_and_it_is_logged_once(run):
    tinyfish = FakeTinyFish(RENDERED)
    result = run(js_site("about", "contact", "team"), tinyfish=tinyfish, tinyfish_daily_limit=1)

    assert len(tinyfish.urls) == 1
    assert result.tinyfish_off == "tinyfish_daily_limit"
    assert [r["fetched_via"] for r in run.rows()] == ["httpx", "tinyfish", "httpx", "httpx"]
    assert run.rows()[2]["word_count"] is None  # unchecked shells are not measured
    limit_events = [e for e in run.events() if e["reason"] == "tinyfish_daily_limit"]
    assert [e["limit"] for e in limit_events] == [1]


def test_the_count_carries_over_between_audits(run):
    tinyfish = FakeTinyFish(RENDERED)
    run(js_site(), tinyfish=tinyfish, tinyfish_daily_limit=3)
    run(js_site(), tinyfish=tinyfish, tinyfish_daily_limit=3)
    run(js_site(), tinyfish=tinyfish, tinyfish_daily_limit=3)
    assert len(tinyfish.urls) == 3
    assert list(counts(run).values()) == ["3"]


def test_a_new_day_starts_a_new_count(run, monkeypatch):
    tinyfish = FakeTinyFish(RENDERED)
    for day in ["2026-12-07", "2026-12-08"]:
        monkeypatch.setattr(crawler, "utc_now", lambda day=day: f"{day}T23:00:00.000000Z")
        run(js_site(), tinyfish=tinyfish, tinyfish_daily_limit=1)
    assert len(tinyfish.urls) == 2


def test_a_limit_of_zero_never_calls_tinyfish(run):
    tinyfish = FakeTinyFish(RENDERED)
    run(js_site(), tinyfish=tinyfish, tinyfish_daily_limit=0)
    assert tinyfish.urls == [] and counts(run) == {}


def test_if_the_count_cannot_be_saved_tinyfish_is_not_called(run):
    with closing(connect(run.db_path)) as conn:
        conn.execute("DROP TABLE app_state")
    tinyfish = FakeTinyFish(RENDERED)
    result = run(js_site(), tinyfish=tinyfish)
    assert tinyfish.urls == [] and result.tinyfish_off == "tinyfish_count_failed"
    assert len(run.rows()) == 3


# --- time budget -----------------------------------------------------------


def many_pages():
    paths = [f"p{n}" for n in range(30)]
    return {HOME: linking(*paths)} | {HOME + path: page() for path in paths}


def test_crawl_stops_at_the_time_budget_and_keeps_what_it_has(run):
    started = run.clock()
    result = run(many_pages(), takes=10)  # the default budget is 90s

    assert result.time_budget_exceeded
    assert 5 < len(run.rows()) < 15
    assert run.audit()["pages_crawled"] == len(run.rows())
    # Nothing new is started after the budget, bar the one-second politeness wait.
    assert max(begun for _, begun, _ in run.site.log) <= started + 91
    [logged] = run.query("SELECT event_type FROM event_log WHERE audit_id = ?")
    assert logged["event_type"] == "crawl_time_budget_reached"
    [event] = run.events()
    assert event == {"reason": "crawl_time_budget", "budget_seconds": 90,
                     "pages_stored": len(run.rows()), "links_not_fetched": 31 - len(run.rows())}


def test_a_crawl_within_budget_is_not_marked(run):
    result = run(many_pages())
    assert not result.time_budget_exceeded
    assert len(run.rows()) == 15 and run.events() == []


def test_running_over_with_nothing_left_to_fetch_is_not_marked(run):
    result = run({HOME: page()}, takes=10, crawl_time_budget_seconds=5)
    assert not result.time_budget_exceeded


def test_the_homepage_is_always_fetched_but_tinyfish_is_not_started_late(run):
    tinyfish = FakeTinyFish(RENDERED)
    run({HOME: page(fixture("js_shell.html"))}, tinyfish=tinyfish, takes=10,
        crawl_time_budget_seconds=5)
    assert len(run.rows()) == 1 and tinyfish.urls == []


# --- one bad page ----------------------------------------------------------


@pytest.mark.parametrize(
    ("answer", "status"),
    [
        (page("gone", 404), 404),
        (page("boom", 500), 500),
        (page("", 401), 401),
        (page("", 200, "application/pdf"), 200),
        (page('{"a": 1}', 200, "application/json"), 200),
        (page("   "), 200),
        (FetchError("timeout"), None),
        (FetchError("dns"), None),
        (FetchError("too_large"), None),
    ],
)
def test_one_failed_page_does_not_stop_the_crawl(run, answer, status):
    result = run({HOME: linking("/about", "/contact"), HOME + "about": answer,
                  HOME + "contact": page()})
    about = run.row(HOME + "about")
    assert about["http_status"] == status
    # Nothing a later check could mistake for a page without a title.
    assert (about["raw_html_path"], about["title"], about["word_count"]) == (None, None, None)
    assert run.row(HOME + "contact")["raw_html_path"]
    assert run.audit()["pages_crawled"] == 2
    assert [p.fetch_error is not None for p in result.pages] == [False, True, False]
    assert about["fetch_error"] == result.pages[1].fetch_error
    assert run.row(HOME + "contact")["fetch_error"] is None


def test_an_unexpected_error_on_one_page_does_not_stop_the_crawl(run, monkeypatch):
    real = crawler.parse_page

    def broken(html, url):
        if url.endswith("about"):
            raise RuntimeError("parser bug")
        return real(html, url)

    monkeypatch.setattr(crawler, "parse_page", broken)
    result = run({HOME: linking("/about", "/contact"), HOME + "about": page(),
                  HOME + "contact": page()})
    assert result.skipped == [(HOME + "about", "error: RuntimeError")]
    assert run.row(HOME + "contact")["http_status"] == 200


@pytest.mark.parametrize(
    ("answer", "message"),
    [
        (page("", 404), "acme.ae's homepage returned HTTP 404."),
        (page("", 500), "acme.ae's homepage returned HTTP 500."),
        (page("%PDF", 200, "application/pdf"),
         "acme.ae's homepage isn't a web page (application/pdf)."),
        (page(""), "acme.ae's homepage is empty."),
    ],
)
def test_homepage_that_is_not_a_page(run, answer, message):
    assert run.fails({HOME: answer}) == message


# --- the homepage written another way --------------------------------------


# Enough to read that the page is not a splash page (that needs fewer than ten words).
WORDS = "<p>" + "welcome to the clinic " * 5 + "</p>"


@pytest.mark.parametrize(
    "alias",
    ["/home", "/index", "/index.html", "/index.php", "/home-page", "/Home/", "/INDEX.HTML",
     "/home-page/", "/Index", "https://www.acme.ae/home", "http://acme.ae/index.php"],
)
def test_the_homepage_written_another_way_is_not_fetched_again(run, alias):
    run({HOME: linking(alias, "/about", extra=WORDS), HOME + "about": page()})
    assert run.site.pages_requested == [HOME, HOME + "about"]


@pytest.mark.parametrize(
    "other", ["/home?x=1", "/en/home", "/homes", "/index-2", "/home-page-2", "/about/home", "/index/x"],
)
def test_pages_that_only_look_like_the_homepage_are_fetched(run, other):
    run({HOME: linking(other), HOME + other[1:]: page()})
    assert run.site.pages_requested == [HOME, HOME + other[1:]]


def test_a_site_that_redirects_to_its_home_page_does_not_fetch_it_twice(run):
    run({HOME: redirect("/home"),
         HOME + "home": linking("/", "/index", "/home", "/about", extra=WORDS),
         HOME + "about": page()})
    assert run.site.pages_requested == [HOME, HOME + "home", HOME + "about"]
    assert run.audit()["final_url"] == HOME + "home"


def test_a_homepage_in_another_language_folder_does_not_hide_a_real_home_page(run):
    run({HOME: redirect("/en/"), HOME + "en/": linking("/home", "/about"),
         HOME + "home": page(), HOME + "about": page()})
    assert HOME + "home" in run.site.pages_requested


@pytest.mark.parametrize("enter", ["/home", "/index", "/home-page"])
def test_an_image_only_splash_page_still_leads_to_its_real_homepage(run, enter):
    splash = ('<html><head><title>Welcome</title></head><body>'
              f'<a href="{enter}"><img src="enter.jpg" alt="Enter"></a></body></html>')
    run({HOME: page(splash), HOME + enter[1:]: linking("/contact"), HOME + "contact": page()})
    assert run.site.pages_requested == [HOME, HOME + enter[1:], HOME + "contact"]


# --- the same HTML twice ----------------------------------------------------


def twin_of(*links):
    return linking(*links).text


def test_a_page_with_the_html_of_a_stored_page_is_not_stored_again_and_says_why(run):
    same = twin_of("/c")
    result = run({HOME: linking("/a", "/b"), HOME + "a": page(same), HOME + "b": page(same),
                  HOME + "c": page()})

    assert run.site.pages_requested == [HOME, HOME + "a", HOME + "b", HOME + "c"]
    twin = run.row(HOME + "b")
    assert twin["fetch_error"] == f"duplicate_content: same HTML as {HOME}a"
    assert (twin["raw_html_path"], twin["title"], twin["word_count"], twin["blocked"]) == (
        None, None, None, 0)
    assert run.row(HOME + "a")["fetch_error"] is None
    assert run.audit()["pages_crawled"] == 3  # the homepage, /a and /c
    assert result.pages[2].fetch_error == twin["fetch_error"]
    assert result.skipped == []


def test_a_page_identical_to_the_homepage_is_not_stored_again(run):
    home_html = twin_of("/start")
    run({HOME: page(home_html), HOME + "start": page(home_html)})
    assert run.row(HOME + "start")["fetch_error"] == f"duplicate_content: same HTML as {HOME}"
    assert run.audit()["pages_crawled"] == 1


def test_the_links_of_a_twin_are_not_followed(run):
    # A relative link means something different on each page, so only following the twin's
    # links would ever request /b/deep.
    same = twin_of("deep")
    run({HOME: linking("/a/", "/b/"), HOME + "a/": page(same), HOME + "b/": page(same),
         HOME + "a/deep": page(), HOME + "b/deep": page()})
    assert run.site.pages_requested == [HOME, HOME + "a/", HOME + "b/", HOME + "a/deep"]
    assert run.row(HOME + "b/")["fetch_error"] == f"duplicate_content: same HTML as {HOME}a/"


def test_twins_still_use_up_page_slots(run):
    same = twin_of()
    paths = [f"p{n}" for n in range(40)]
    run({HOME: linking(*paths)} | {HOME + path: page(same) for path in paths})
    assert len(run.rows()) == len(run.site.pages_requested) == 15
    assert run.audit()["pages_crawled"] == 2  # the homepage, and the first copy


def test_html_that_differs_even_slightly_is_a_different_page(run):
    run({HOME: linking("/a", "/b"), HOME + "a": page("<html><title>t</title><p>same</p></html>"),
         HOME + "b": page("<html><title>t</title><p>same</p> </html>")})
    assert run.audit()["pages_crawled"] == 3


def test_unrendered_shells_are_not_twins_of_each_other(run):
    run(js_site("about", "contact", "team"))  # no TinyFish: three identical shells
    assert [r["fetch_error"] for r in run.rows()] == [None] * 4
    assert run.audit()["pages_crawled"] == 4


def test_rendered_pages_with_the_same_text_are_twins(run):
    same = FetchResult("", text=RENDERED)
    tinyfish = FakeTinyFish(lambda url: FetchResult(url, text=same.text, final_url=url))
    run(js_site("about", "contact"), tinyfish=tinyfish)
    assert len(tinyfish.urls) == 2
    assert run.row(HOME + "about")["fetch_error"] is None
    assert run.row(HOME + "contact")["fetch_error"] == f"duplicate_content: same HTML as {HOME}about"


def test_the_raw_html_counts_too_not_just_the_rendered_text(run):
    """Two shells that differ, rendered to the very same text, are still two pages."""
    first = fixture("js_shell.html")
    second = first.replace("</head>", "<meta name='x' content='another page'></head>")
    assert first != second
    tinyfish = FakeTinyFish(lambda url: FetchResult(url, text=RENDERED, final_url=url))
    run({HOME: linking("/about", "/contact"), HOME + "about": page(first),
         HOME + "contact": page(second)}, tinyfish=tinyfish)
    assert len(tinyfish.urls) == 2
    assert run.row(HOME + "about")["fetch_error"] is None
    assert run.row(HOME + "contact")["fetch_error"] is None
    assert run.audit()["pages_crawled"] == 3


def test_rendered_pages_with_different_text_are_different_pages(run):
    run(js_site("about", "contact"), tinyfish=FakeTinyFish(RENDERED))  # the double differs by URL
    assert [r["fetch_error"] for r in run.rows()] == [None] * 3


def test_a_page_that_could_not_be_saved_is_not_the_original_of_a_later_twin(run, monkeypatch):
    same = twin_of()
    disk_full_on_write(monkeypatch, 2)  # the homepage is written first, then /a fails
    run({HOME: linking("/a", "/b"), HOME + "a": page(same), HOME + "b": page(same)})

    assert run.row(HOME + "a")["fetch_error"] == "save_failed: No space left on device"
    assert run.row(HOME + "b")["fetch_error"] is None  # not "same HTML as /a", which isn't stored
    assert run.row(HOME + "b")["raw_html_path"]
    assert run.audit()["pages_crawled"] == 2


def test_a_page_the_database_refused_is_not_the_original_of_a_later_twin(run):
    refuse_inserts(run, "NEW.url LIKE '%/a' AND NEW.raw_html_path IS NOT NULL")
    same = twin_of()
    run({HOME: linking("/a", "/b"), HOME + "a": page(same), HOME + "b": page(same)})
    assert run.row(HOME + "a")["fetch_error"].startswith("save_failed")
    assert run.row(HOME + "b")["fetch_error"] is None


def test_a_saved_page_is_remembered_even_when_it_was_the_last_thing_that_worked(run):
    same = twin_of()
    run({HOME: linking("/a", "/b"), HOME + "a": page(same), HOME + "b": page(same)})
    assert run.row(HOME + "b")["fetch_error"] == f"duplicate_content: same HTML as {HOME}a"


# --- splash pages ------------------------------------------------------------

ANALYTICS = ('<script async src="https://www.googletagmanager.com/gtag/js?id=G-1"></script>'
             "<script>window.dataLayer = []; function gtag(){dataLayer.push(arguments)}</script>")


def splash_page(link, *, script="", words=""):
    return page(f"<html><head><title>Welcome</title>{script}</head><body>{words}"
                f'{link}</body></html>')


ENTER_IMAGE = '<a href="/home"><img src="enter.jpg" alt="Enter"></a>'
ENTER_TEXT = '<a href="/home">Click to enter</a>'
REAL_HOME = {HOME + "home": linking("/contact"), HOME + "contact": page()}
FOLLOWED = [HOME, HOME + "home", HOME + "contact"]


def test_a_splash_page_with_analytics_and_no_tinyfish_key_leads_to_its_homepage(run):
    run({HOME: splash_page(ENTER_IMAGE, script=ANALYTICS)} | REAL_HOME, tinyfish=None)
    assert run.site.pages_requested == FOLLOWED


@pytest.mark.parametrize(
    "answer",
    [FetchResult("", text="", final_url=HOME), FetchError("empty_content"),
     FetchError("bot_blocked"), TinyFishUnavailable("HTTP 429"), "   "],
    ids=["nothing", "empty_content", "bot_blocked", "unavailable", "blank_text"],
)
def test_a_splash_page_leads_to_its_homepage_whatever_tinyfish_does(run, answer):
    if answer == "   ":
        answer = FetchResult("", text="   ", final_url=HOME)
    tinyfish = FakeTinyFish(answer)
    run({HOME: splash_page(ENTER_IMAGE, script=ANALYTICS)} | REAL_HOME, tinyfish=tinyfish)
    assert tinyfish.urls == [HOME]  # it was asked, and had nothing to say
    assert run.site.pages_requested == FOLLOWED


def test_a_splash_page_that_tinyfish_renders_still_leads_to_its_homepage(run):
    tinyfish = FakeTinyFish("<p>" + "welcome " * 60 + "</p>")
    run({HOME: splash_page(ENTER_IMAGE, script=ANALYTICS)} | REAL_HOME, tinyfish=tinyfish)
    assert run.row(HOME)["fetched_via"] == "tinyfish"
    assert run.site.pages_requested == FOLLOWED


@pytest.mark.parametrize("link", [ENTER_TEXT, ENTER_IMAGE])
def test_a_click_to_enter_page_without_a_script_leads_to_its_homepage(run, link):
    run({HOME: splash_page(link)} | REAL_HOME)
    assert run.site.pages_requested == FOLLOWED


@pytest.mark.parametrize("enter", ["/home", "/index", "/home-page"])
def test_every_alias_is_followed_from_a_splash_page(run, enter):
    link = f'<a href="{enter}">Enter</a>'
    run({HOME: splash_page(link, script=ANALYTICS), HOME + enter[1:]: linking("/contact"),
         HOME + "contact": page()})
    assert run.site.pages_requested == [HOME, HOME + enter[1:], HOME + "contact"]


def test_a_page_with_ten_visible_words_is_not_a_splash_page(run):
    nine, ten = "one two three four five six seven eight nine ", "one two three four five six seven eight nine ten "
    for words, fetched in [(nine, True), (ten, False)]:
        run({HOME: splash_page(ENTER_TEXT.replace("Click to enter", ""), words=words)}
            | REAL_HOME)
        assert (HOME + "home" in run.site.pages_requested) is fetched, words


def test_a_page_with_words_and_a_script_keeps_treating_home_as_the_homepage(run):
    words = "<p>" + "welcome to the clinic " * 10 + "</p>"
    run({HOME: splash_page(ENTER_TEXT, script=ANALYTICS, words=words)} | REAL_HOME)
    assert run.site.pages_requested == [HOME]


def test_a_thin_page_without_a_link_to_an_alias_is_not_a_splash_page(run):
    run({HOME: splash_page('<a href="/about">About</a>', script=ANALYTICS),
         HOME + "about": linking("/home"), HOME + "home": page()})
    assert run.site.pages_requested == [HOME, HOME + "about"]


# --- no links to follow -----------------------------------------------------


@pytest.mark.parametrize(
    "links",
    ["", '<a href="#">top</a><a href="javascript:void(0)">menu</a>',
     '<a href="mailto:a@acme.ae">mail</a><a href="https://www.facebook.com/acme">fb</a>',
     '<a href="https://other.com/x">other</a>', '<a href="/login">in</a><a href="/cart">cart</a>',
     f'<a href="/home">home</a><a href="/">top</a>{WORDS}', '<a href="/logo.png">logo</a>',
     '<a href="{{ url }}">x</a>'],
)
def test_a_homepage_with_no_crawlable_internal_links_is_flagged(run, links):
    html = f"<html><head><title>One pager</title></head><body><h1>Hello</h1>{links}</body></html>"
    result = run({HOME: page(html)})
    assert result.no_internal_links
    assert run.audit()["pages_crawled"] == 1 and run.audit()["error"] is None
    [logged] = run.query("SELECT event_type, detail FROM event_log WHERE audit_id = ?")
    assert logged["event_type"] == "no_internal_links_found"
    assert json.loads(logged["detail"]) == {"reason": "no_internal_links_found", "url": HOME}


def test_a_homepage_with_a_link_to_follow_is_not_flagged(run):
    assert not run({HOME: linking("/about"), HOME + "about": page()}).no_internal_links
    assert run.query("SELECT * FROM event_log WHERE audit_id = ?") == []


def test_the_event_is_logged_once_with_the_final_homepage_address(run):
    run({HOME: redirect("https://www.acme.ae/en/"), "https://www.acme.ae/en/": page()})
    [event] = run.events()
    assert event == {"reason": "no_internal_links_found", "url": "https://www.acme.ae/en/"}


def test_a_crawl_does_not_fail_if_the_event_cannot_be_logged(run):
    with closing(connect(run.db_path)) as conn:
        conn.execute("DROP TABLE event_log")
    assert run({HOME: page()}).no_internal_links
    assert len(run.rows()) == 1


def test_an_unreadable_shell_menu_is_flagged_and_a_rendered_one_is_not(run):
    assert run({HOME: page(fixture("js_shell.html"))}).no_internal_links
    result = run({HOME: page(fixture("js_shell.html")), HOME + "about-us": page()},
                 tinyfish=FakeTinyFish(fixture("rendered.html")))
    assert not result.no_internal_links


def test_a_file_labelled_as_a_page_fails_alone(run):
    pdf = (200, {"Content-Type": "text/html"}, b"%PDF-1.4\n" + b"x" * 200)
    http, _ = served({"/": html_page('<a href="/menu">m</a><a href="/contact">c</a>'),
                      "/menu": pdf, "/contact": html_page("Contact")})
    tinyfish = FakeTinyFish("<p>never</p>")
    run({}, http=http, tinyfish=tinyfish)
    row = run.row(HOME + "menu")
    assert row["fetch_error"] == "not_html: application/pdf" and row["http_status"] == 200
    assert (row["raw_html_path"], row["title"], row["word_count"]) == (None, None, None)
    assert run.row(HOME + "contact")["raw_html_path"] and tinyfish.urls == []
