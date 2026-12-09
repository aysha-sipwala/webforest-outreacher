"""B1 Tester round: gaps in the crawler tests that matter for real sites.

Fixtures and fake fetchers only. Nothing here opens a connection (the no_network
fixture makes any attempt fail the test). The live check is a separate, manual script.

A test that asserts what the crawler SHOULD do and fails today is marked
xfail(strict=True) with the finding's number, so the suite stays green and the mark
turns into a failure the day the Coder fixes it (then: remove the mark).
"""

import gzip
import time
from urllib.parse import quote

import httpx
import idna
import pytest

from app.config import load_regions
from app.services.fetcher import FetchError, HttpxFetcher, MAX_PAGE_BYTES
from app.services.link_ranker import KEYWORD, OTHER, rank
from app.services.page_parser import Link
from app.services.urls import absolute_url, page_key
from crawl_support import FakeTinyFish, linking, no_network, page, redirect, resolver  # noqa: F401
from test_crawler import HOME, Run, run  # noqa: F401  (run is a fixture)

pytestmark = pytest.mark.usefixtures("no_network")

REGIONS = load_regions()


def finding(number, why):
    return pytest.mark.xfail(strict=True, reason=f"B1-T{number}: {why}")


def real_httpx(handler):
    """The real HttpxFetcher over a fake wire, so decoding and limits are the real ones."""
    return HttpxFetcher("Test/1.0", transport=httpx.MockTransport(handler), resolve=resolver())


def html_response(body: bytes, content_type="text/html; charset=utf-8", **headers):
    return httpx.Response(200, content=body, headers={"Content-Type": content_type, **headers})


# --- very large pages -----------------------------------------------------------


def test_a_homepage_over_the_size_cap_fails_with_a_clear_message(run):
    message = run.fails({HOME: FetchError("too_large")})
    assert message == "acme.ae's homepage is too large to read."
    assert run.rows()[0]["fetch_error"] == "too_large"  # the failure is on record


def test_the_size_cap_is_enforced_on_the_wire_without_a_content_length():
    def handler(request):
        if request.url.path == "/robots.txt":
            return httpx.Response(404)
        return html_response(b"<p>word </p>" * (MAX_PAGE_BYTES // 8))  # ~7.5 MB, chunk-free

    with pytest.raises(FetchError) as error:
        real_httpx(handler).fetch(HOME)
    assert error.value.kind == "too_large"


def test_a_compressed_page_that_inflates_past_the_cap_is_refused():
    bomb = gzip.compress(b"<p>a </p>" * (MAX_PAGE_BYTES // 3))  # tiny on the wire, huge unpacked
    assert len(bomb) < 100_000

    def handler(request):
        return html_response(bomb, **{"Content-Encoding": "gzip"})

    with pytest.raises(FetchError) as error:
        real_httpx(handler).fetch(HOME)
    assert error.value.kind == "too_large"


def test_a_page_just_under_the_cap_with_20000_links_is_crawled_to_fifteen_pages(run):
    anchors = "".join(f'<a href="/p{n}">product {n}</a>\n' for n in range(20_000))
    filler = "<p>" + "lorem " * ((MAX_PAGE_BYTES - 1_000_000 - len(anchors)) // 6) + "</p>"
    body = f"<html><head><title>Big</title></head><body>{anchors}{filler}</body></html>"
    assert 4_000_000 < len(body.encode()) < MAX_PAGE_BYTES
    routes = {HOME: page(body)} | {f"{HOME}p{n}": page() for n in range(20_000)}

    started = time.perf_counter()
    result = run(routes)
    elapsed = time.perf_counter() - started

    assert len(result.pages) == 15
    assert run.site.pages_requested[0] == HOME and len(run.site.pages_requested) == 15
    assert elapsed < 30, f"a 4+ MB homepage took {elapsed:.1f}s of real time to parse and queue"


# --- pages with no links, links only in JavaScript -----------------------------------


NO_ANCHORS = "<html><head><title>One pager</title></head><body><h1>Hello</h1>{}</body></html>"


@pytest.mark.parametrize(
    "links",
    [
        "",
        '<a href="#">top</a><a href="javascript:void(0)">menu</a><a href="#/about">spa</a>',
        '<a href="mailto:a@acme.ae">mail</a><a href="tel:+97140000000">call</a>',
        '<a href="https://www.facebook.com/acme">fb</a><a href="https://other.com/x">other</a>',
        '<a href="data:text/html,hi">x</a><a href="ftp://acme.ae/f">ftp</a><a>no href</a>',
    ],
)
def test_a_homepage_with_nothing_to_follow_gives_a_one_page_crawl(run, links):
    result = run({HOME: page(NO_ANCHORS.format(links))})
    assert [p.url for p in result.pages] == [HOME]
    assert result.skipped == [] and run.site.pages_requested == [HOME]
    assert run.audit()["pages_crawled"] == 1 and not result.time_budget_exceeded


JS_MENU_ONLY = """<html><head><title>Clinic</title><script src="/app.js"></script></head><body>
<nav><div class="item" onclick="location.href='/about'">About</div>
<div data-href="/contact" class="item">Contact</div>
<select onchange="location=this.value"><option value="/team">Team</option></select></nav>
<main><p>{words}</p></main></body></html>"""


def test_menu_links_that_only_exist_in_javascript_are_not_found_and_it_is_silent(run):
    """Observation: a normal-length page with a JS menu gives a 1-page crawl and no signal."""
    tinyfish = FakeTinyFish("<p>never asked</p>")
    result = run({HOME: page(JS_MENU_ONLY.format(words="clinic " * 120))}, tinyfish=tinyfish)
    assert [p.url for p in result.pages] == [HOME]
    assert tinyfish.urls == []  # enough words, so no JS-shell path
    # Nothing in the result or the audit row says "this site probably has more pages".
    assert result.skipped == [] and not result.time_budget_exceeded


def test_anchors_inside_noscript_and_hidden_menus_are_followed(run):
    body = ('<html><head><title>x</title></head><body><noscript><a href="/about-us">About</a>'
            '</noscript><div style="display:none"><a href="/contact">Contact</a></div>'
            '</body></html>')
    run({HOME: page(body), HOME + "about-us": page(), HOME + "contact": page()})
    assert run.site.pages_requested == [HOME, HOME + "about-us", HOME + "contact"]


def test_unrendered_template_placeholders_are_not_requested(run):
    links = ["{{ item.url }}", "<%= url %>", "${link}", "/real"]
    run({HOME: linking(*links), HOME + "real": page()})
    assert run.site.pages_requested == [HOME, HOME + "real"]


def test_an_icon_only_link_is_ranked_by_its_address_and_its_image_alt(run):
    links = ('<a href="/news"><img src="a.png" alt="news"></a>'
             '<a href="/our-team"><svg></svg></a><a href="/p?id=9"><img alt="Contact us"></a>')
    run({HOME: page(f"<html><head><title>h</title></head><body>{links}</body></html>")})
    assert run.site.pages_requested[1:] == [HOME + "our-team", HOME + "p?id=9", HOME + "news"]


def test_a_shell_whose_menu_is_all_script_stays_a_one_page_crawl_when_tinyfish_lists_none(run):
    shell = ('<html><head><title>App</title><script src="/a.js"></script></head>'
             '<body><div id="root"></div></body></html>')
    tinyfish = FakeTinyFish("<main>" + "visible words " * 60 + "</main>")
    result = run({HOME: page(shell)}, tinyfish=tinyfish)
    assert [(p.url, p.fetched_via) for p in result.pages] == [(HOME, "tinyfish")]


def test_an_image_only_splash_page_is_stored_and_its_enter_link_followed(run):
    splash = ('<html><head><title>Welcome</title></head><body>'
              '<a href="/home"><img src="enter.jpg" alt="Enter site"></a></body></html>')
    run({HOME: page(splash), HOME + "home": linking("/contact"), HOME + "contact": page()})
    assert run.site.pages_requested == [HOME, HOME + "home", HOME + "contact"]
    home = run.rows()[0]
    assert (home["word_count"], home["h1_count"]) == (0, 0)  # measured: really nothing to read


# --- German, French, Arabic ----------------------------------------------------------


def serve(routes, log=None):
    """A real HttpxFetcher over a dict of path -> bytes/Response."""

    def handler(request):
        if log is not None:
            log.append(str(request.url))
        answer = routes.get(request.url.raw_path.decode(), httpx.Response(404, content=b"no"))
        if isinstance(answer, bytes):
            return html_response(answer)
        return answer

    return real_httpx(handler)


def test_an_arabic_homepage_in_windows_1256_is_decoded_and_counted(run):
    text = "مرحبا بكم في عيادة الأسنان الحديثة " * 20
    body = (f'<html><head><title>عيادة الأسنان</title></head><body><h1>أهلا</h1>'
            f'<a href="/contact">اتصل بنا</a><p>{text}</p></body></html>').encode("cp1256")
    fetcher = serve({"/": html_response(body, "text/html; charset=windows-1256"),
                     "/contact": b"<html><title>t</title><body>x</body></html>"})
    run({}, http=fetcher)
    home = run.rows()[0]
    assert home["title"] == "عيادة الأسنان" and home["h1_count"] == 1
    assert home["word_count"] > 100
    assert run.read(home["raw_html_path"]).count("اتصل بنا") == 1  # stored readable
    assert [r["url"] for r in run.rows()] == [HOME, HOME + "contact"]


def test_arabic_links_written_raw_are_requested_encoded_and_not_fetched_twice(run):
    raw, encoded = "/من-نحن", "/" + quote("من-نحن")
    log = []
    fetcher = serve({
        "/": f'<html><title>h</title><body><a href="{raw}">x</a><a href="{encoded}">y</a>'
             f'<a href="{raw}/">z</a></body></html>'.encode(),
        encoded: b"<html><title>about</title><body>about us</body></html>",
    }, log)
    run({}, http=fetcher)
    pages = [u for u in log if not u.endswith("robots.txt")]
    assert pages == [HOME, HOME + quote("من-نحن")]  # once, percent-encoded on the wire


@pytest.mark.parametrize(
    ("url", "text"),
    [
        ("/page.php?id=3", "من نحن"),  # opaque address, Arabic name
        ("/page.php?id=4", "اتصل بنا"),
        ("/seite.php?id=3", "Über uns"),
        ("/seite.php?id=3", "ÜBER UNS"),
        ("/seite.php?id=3", "Ueber uns"),
        ("/seite.php?id=3", "Impressum &amp; Datenschutz".replace("&amp;", "&")),
        ("/p.php?id=3", "À  propos"),
        ("/p.php?id=3", "À propos"),  # decomposed accent
        ("/p.php?id=3", "À propos de nous"),
        ("/p.php?id=3", "Mentions légales"),
        ("/p.php?id=3", "Notre équipe"),
        ("/p.php?id=3", "Chi siamo"),
        ("/%C3%BCber-uns", ""),
        ("/uber-uns", ""),
        ("/%C3%A0-propos", ""),
        ("/%D9%85%D9%86-%D9%86%D8%AD%D9%86", ""),
        ("/p.php?id=3", "مَنْ نَحْنُ"),  # with short-vowel marks
    ],
)
def test_names_in_german_french_italian_and_arabic_are_recognised(url, text):
    keywords = REGIONS["ch"].page_keywords + REGIONS["uae"].page_keywords
    assert rank(Link(url, text), keywords) < OTHER


def test_a_latin_1_percent_encoded_address_is_recognised():
    assert rank(Link("/%FCber-uns", ""), REGIONS["ch"].page_keywords) == KEYWORD


def test_arabic_with_a_tatweel_is_recognised():
    assert rank(Link("/p?id=3", "مـن نحن"), REGIONS["uae"].page_keywords) < OTHER


def test_words_that_only_contain_a_keyword_are_not_named_pages():
    keywords = REGIONS["ch"].page_keywords
    for text in ["Teamwork tips for dentists", "Kontaktlinsen", "Contacts our supplier network"]:
        assert rank(Link("/p?id=1", text), keywords) == OTHER, text


def test_swiss_site_in_latin_1_prefers_impressum_then_named_pages(run):
    body = ('<html><head><meta charset="iso-8859-1"><title>Zürich</title></head><body>'
            '<a href="/leistungen">Leistungen</a><a href="/kontakt">Kontakt</a>'
            '<a href="/team">Über uns</a><a href="/imp">Impressum</a><p>Grüsse</p></body></html>'
            ).encode("latin-1")
    fetcher = serve({"/": html_response(body, "text/html")})  # no charset in the header
    run({}, region="ch", http=fetcher)
    assert [r["url"] for r in run.rows()][:3] == [HOME, HOME + "imp", HOME + "kontakt"]
    assert run.rows()[0]["title"] == "Zürich"


def test_an_internationalised_domain_is_crawled_by_its_ascii_name(run):
    host = idna.encode("zürich-zahnarzt.ch").decode()
    home = f"https://{host}/"
    www = f"https://www.{host}/team"
    routes = {home: linking("https://zürich-zahnarzt.ch/kontakt", www),
              home + "kontakt": page(), www: page()}
    result = run(routes, url="zürich-zahnarzt.ch", region="ch")
    assert [p.url for p in result.pages] == [home, home + "kontakt", www]


# --- mixed http and https ----------------------------------------------------------------


def test_an_http_link_that_redirects_to_https_is_fetched_once_and_stored_as_https(run):
    routes = {HOME: linking("http://acme.ae/about", "/about"),
              "http://acme.ae/about": redirect(HOME + "about"), HOME + "about": page()}
    result = run(routes)
    assert [p.url for p in result.pages] == [HOME, HOME + "about"]
    assert run.site.pages_requested.count(HOME + "about") == 1


def test_an_http_origin_robots_txt_that_redirects_to_https_rules_is_obeyed(run):
    routes = {HOME: linking("http://acme.ae/private/x", "http://acme.ae/open"),
              "http://acme.ae/robots.txt": redirect(HOME + "robots.txt"),
              HOME + "robots.txt": page("User-agent: *\nDisallow: /private", content_type="text/plain"),
              HOME + "open": page(), "http://acme.ae/open": page(),
              "http://acme.ae/private/x": page()}
    result = run(routes)
    assert (HOME.replace("https", "http") + "private/x", "robots") in result.skipped
    assert "http://acme.ae/private/x" not in run.site.urls


def test_links_to_a_dead_http_port_fail_alone_and_still_count_towards_the_cap(run):
    links = [f"http://acme.ae/p{n}" for n in range(30)]
    routes = {HOME: linking(*links)} | {f"http://acme.ae/p{n}": FetchError("connect")
                                       for n in range(30)}
    result = run(routes)
    assert len(result.pages) == 15 and len(run.site.pages_requested) == 15
    assert all(p.fetch_error == "connect" for p in result.pages[1:])
    assert run.audit()["pages_crawled"] == 1  # only the homepage has content


def test_an_http_only_site_whose_links_are_https_loses_only_those_pages(run):
    routes = {"https://acme.ae/": FetchError("tls"), "https://www.acme.ae/": FetchError("tls"),
              "http://acme.ae/": linking("https://acme.ae/about", "/contact"),
              "https://acme.ae/about": FetchError("tls"), "http://acme.ae/contact": page()}
    result = run(routes)
    assert result.final_url == "http://acme.ae/"
    assert [p.url for p in result.pages] == ["http://acme.ae/", "https://acme.ae/about",
                                              "http://acme.ae/contact"]
    assert result.pages[1].fetch_error == "tls" and result.pages[2].fetch_error is None


def test_protocol_relative_links_follow_the_page_scheme_and_stay_on_the_site(run):
    routes = {HOME: linking("//acme.ae/about", "//cdn.other.com/x", "//www.acme.ae/team"),
              HOME + "about": page(), "https://www.acme.ae/team": page()}
    run(routes)
    assert run.site.pages_requested == [HOME, HOME + "about", "https://www.acme.ae/team"]


# --- the same page with tracking parameters -------------------------------------------------


def test_a_dozen_utm_variants_of_one_page_are_one_request_and_use_one_slot(run):
    links = [f"/services?utm_source=s{n}&utm_medium=email&UTM_Campaign=c{n}" for n in range(12)]
    links += ["/services?fbclid=abc", "/services?gclid=1&msclkid=2", "/?utm_source=x",
              "/index.html?utm_term=y", "/about?utm_source", "/about/?utm_x=1"]
    run({HOME: linking(*links), HOME + "services": page(), HOME + "about": page()})
    assert sorted(run.site.pages_requested) == sorted([HOME, HOME + "services", HOME + "about"])


CLICK_TRACKING = ["mc_cid=1", "mc_eid=2", "_hsenc=p2AN", "_hsmi=9", "igshid=abc", "yclid=1",
                  "dclid=2", "gbraid=3", "wbraid=4", "srsltid=AfmBOo", "_ga=2.1", "_gl=1*abc",
                  "mkt_tok=zzz", "gclsrc=aw.ds"]


def test_tracking_parameters_beyond_the_first_few_are_stripped():
    plain = page_key(absolute_url(HOME, "/about"))
    kept = [p for p in CLICK_TRACKING + ["utm%5Fsource=x"]
            if page_key(absolute_url(HOME, f"/about?{p}")) != plain]
    assert kept == []


def test_the_utm_variants_stripped_today_include_case_and_semicolons():
    plain = page_key(absolute_url(HOME, "/about"))
    for variant in ["UTM_Source=x", "utm_source", "utm_source=x;utm_medium=y", "utm_content=a&fbclid=b"]:
        assert page_key(absolute_url(HOME, f"/about?{variant}")) == plain, variant
    assert page_key(absolute_url(HOME, "/about?a=1&utm_source=x&b=2")) == page_key(
        absolute_url(HOME, "/about?a=1&b=2"))


def test_a_crawl_does_not_spend_slots_on_click_id_variants_of_one_page(run):
    """Finding 3 fixed: five addresses are one request and one slot (it was six requests)."""
    links = ["/about?mc_cid=1", "/about?_hsenc=p2", "/about?igshid=x", "/about?srsltid=y", "/about"]
    run({HOME: linking(*links), HOME + "about": page()})
    assert run.site.pages_requested == [HOME, HOME + "about"]


def test_the_same_parameters_in_a_different_order_are_one_page():
    assert page_key(absolute_url(HOME, "/list?a=1&b=2")) == page_key(absolute_url(HOME, "/list?b=2&a=1"))


def test_real_parameters_still_make_different_pages():
    keys = {page_key(absolute_url(HOME, f"/blog?p={n}&utm_source=x")) for n in range(1, 5)}
    assert len(keys) == 4


# --- a homepage that is an image or a PDF ---------------------------------------------------


@pytest.mark.parametrize(
    ("content_type", "body"),
    [
        ("image/png", b"\x89PNG\r\n"), ("image/jpeg", b"\xff\xd8\xff"), ("image/gif", b"GIF89a"),
        ("image/svg+xml", b"<svg xmlns='http://www.w3.org/2000/svg'></svg>"),
        ("application/pdf", b"%PDF-1.7"), ("application/octet-stream", b"\x00\x01"),
        ("video/mp4", b"\x00\x00"), ("application/json", b'{"a":1}'),
    ],
)
def test_a_homepage_that_is_a_file_fails_cleanly_and_is_recorded(run, content_type, body):
    log = []
    fetcher = serve({"/": httpx.Response(200, content=body, headers={"Content-Type": content_type})}, log)
    message = run.fails({}, http=fetcher)
    assert message.startswith("acme.ae's homepage isn't a web page")
    [row] = run.rows()
    assert (row["raw_html_path"], row["title"], row["word_count"]) == (None, None, None)
    assert row["fetch_error"].startswith("not_html")
    assert HOME + "robots.txt" in log


@pytest.mark.parametrize("body", [b"\x89PNG\r\n\x1a\n\x00\x00", b"%PDF-1.4\n%\xe2\xe3", b"GIF89a\x01"])
def test_a_homepage_with_no_content_type_and_a_binary_body_fails_cleanly(run, body):
    fetcher = serve({"/": httpx.Response(200, content=body)})
    assert "isn't a web page" in run.fails({}, http=fetcher)


@pytest.mark.parametrize("body", [b"%PDF-1.4\n1 0 obj\n<< /Type /Catalog >>\nendobj\n" * 30,
                                  b"\x89PNG\r\n\x1a\n" + bytes(range(256)) * 20])
def test_a_file_labelled_as_html_is_not_taken_for_a_web_page(run, body):
    fetcher = serve({"/": httpx.Response(200, content=body, headers={"Content-Type": "text/html"})})
    assert "isn't a web page" in run.fails({}, http=fetcher)


@pytest.mark.parametrize("target", ["/intro.pdf", "/splash.jpg", "/files/menu.PNG?x=1", "/a.mp4"])
def test_a_homepage_that_redirects_to_a_file_fails_with_a_plain_message(run, target):
    message = run.fails({HOME: redirect(target)})
    assert message == f"acme.ae's homepage redirects to {HOME[:-1] + target}, which is never crawled."
    assert HOME[:-1] + target not in run.site.urls


def test_a_link_that_turns_out_to_be_a_pdf_or_an_image_fails_alone(run):
    tinyfish = FakeTinyFish("<p>never</p>")
    routes = {HOME: linking("/download?id=1", "/photo?id=2", "/contact"),
              HOME + "download?id=1": page("%PDF-1.4", 200, "application/pdf"),
              HOME + "photo?id=2": page("", 200, "image/jpeg"), HOME + "contact": page()}
    result = run(routes, tinyfish=tinyfish)
    errors = {p.url.rsplit("/", 1)[1]: p.fetch_error for p in result.pages}
    assert errors == {"": None, "download?id=1": "not_html: application/pdf",
                      "photo?id=2": "not_html: image/jpeg", "contact": None}
    assert tinyfish.urls == []
