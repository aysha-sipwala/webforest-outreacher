"""Ticket B3: the PageSpeed Insights client. Saved answers only; nothing opens a connection."""

import base64
import json
import logging
import traceback
from pathlib import Path

import httpx
import pytest

from app.config import PAGESPEED_TIMEOUT_SECONDS, PAGESPEED_URL
from app.services.pagespeed import (
    STRATEGIES,
    PageSpeedClient,
    PsiError,
    parse_report,
)
from crawl_support import no_network  # noqa: F401

pytestmark = pytest.mark.usefixtures("no_network")

SAVED = Path(__file__).parent / "fixtures" / "design"
SITE = "https://acme.ae/"
KEY = "AIza-test-key-0123456789"


def saved(name):
    return json.loads((SAVED / name).read_text(encoding="utf-8"))


class Google:
    """A fake PageSpeed API: answers per strategy, and remembers every request."""

    def __init__(self, mobile="psi_mobile_bad.json", desktop="psi_desktop_good.json"):
        self.answers = {"mobile": mobile, "desktop": desktop}
        self.requests = []

    def __call__(self, request: httpx.Request) -> httpx.Response:
        self.requests.append(request)
        strategy = request.url.params["strategy"]
        answer = self.answers[strategy]
        if isinstance(answer, Exception):
            raise answer
        if isinstance(answer, httpx.Response):
            return answer
        return httpx.Response(200, json=saved(answer))


def client(google, key=KEY):
    return PageSpeedClient(key, transport=httpx.MockTransport(google))


# --- reading an answer --------------------------------------------------------


def test_a_bad_mobile_answer_is_read_in_full():
    result = parse_report(saved("psi_mobile_bad.json"))
    assert result.performance == 34
    assert result.seo == 72
    assert result.lcp_seconds == pytest.approx(5.2345)
    assert result.cls == pytest.approx(0.31)
    sizes = dict(result.images)
    assert sizes["https://acme.ae/hero.jpg"] == 900 * 1024
    assert "https://acme.ae/app.js" not in sizes  # a script is not an image
    assert len(sizes) == 3


def test_a_good_desktop_answer():
    result = parse_report(saved("psi_desktop_good.json"))
    assert (result.performance, result.seo) == (95, 97)


@pytest.mark.parametrize(
    "score, expected", [(0, 0), (0.499, 50), (0.5, 50), (0.505, 50), (0.9951, 100), (1, 100)]
)
def test_scores_become_whole_numbers_out_of_100(score, expected):
    data = saved("psi_mobile_good.json")
    data["lighthouseResult"]["categories"]["performance"]["score"] = score
    assert parse_report(data).performance == expected


@pytest.mark.parametrize(
    "name, why",
    [("psi_error_document.json", "FAILED_DOCUMENT_REQUEST"),
     ("psi_runtime_error.json", "NO_FCP"),
     ("psi_no_score.json", "no performance score")],
)
def test_an_answer_without_a_score_is_an_error_not_a_zero(name, why):
    with pytest.raises(PsiError, match=why):
        parse_report(saved(name))


@pytest.mark.parametrize("data", [None, [], "text", {}, {"lighthouseResult": 5},
                                  {"lighthouseResult": {"categories": []}}])
def test_an_unreadable_answer_is_an_error(data):
    with pytest.raises(PsiError):
        parse_report(data)


def test_missing_parts_are_none_not_invented():
    data = {"lighthouseResult": {"categories": {"performance": {"score": 0.7}}, "audits": {}}}
    result = parse_report(data)
    assert (result.performance, result.seo, result.lcp_seconds, result.cls) == (70, None, None, None)
    assert result.images is None


def test_images_are_found_by_type_or_mime_and_sized_by_transfer():
    items = [
        {"url": "https://a/x.jpg", "resourceType": "Image", "transferSize": 10, "resourceSize": 99},
        {"url": "https://a/y", "resourceType": "Other", "mimeType": "image/webp", "resourceSize": 7},
        {"url": "https://a/z.js", "resourceType": "Script", "transferSize": 5000},
        {"url": "https://a/n.jpg", "resourceType": "Image"},  # no size: not counted
        {"resourceType": "Image", "transferSize": 5},  # no address
    ]
    data = saved("psi_mobile_good.json")
    data["lighthouseResult"]["audits"]["network-requests"]["details"]["items"] = items
    assert parse_report(data).images == (("https://a/x.jpg", 10), ("https://a/y", 7))


# --- making the requests -----------------------------------------------------


def test_both_strategies_are_measured_and_the_key_stays_out_of_the_address():
    google = Google()
    report = client(google).measure(SITE)
    assert sorted(report.results) == ["desktop", "mobile"]
    assert report.errors == {}
    assert report.results["mobile"].performance == 34
    assert report.results["desktop"].performance == 95
    assert sorted(r.url.params["strategy"] for r in google.requests) == ["desktop", "mobile"]
    for request in google.requests:
        assert str(request.url).startswith(PAGESPEED_URL)
        assert request.url.params["url"] == SITE
        assert request.url.params.get_list("category") == ["performance", "seo"]
        assert KEY not in str(request.url)
        assert request.headers["x-goog-api-key"] == KEY


def test_the_timeout_is_sixty_seconds():
    assert PAGESPEED_TIMEOUT_SECONDS == 60
    assert PageSpeedClient(KEY)._client.timeout == httpx.Timeout(60)


def test_no_key_means_not_measured_and_no_request():
    google = Google()
    for key in ("", "   "):
        report = client(google, key).measure(SITE)
        assert report.results == {}
        assert set(report.errors) == set(STRATEGIES)
        assert report.errors["mobile"] == "PAGESPEED_API_KEY is not set"
    assert google.requests == []


@pytest.mark.parametrize(
    "answer, reason",
    [(httpx.ReadTimeout("slow"), "did not answer in time"),
     (httpx.ConnectTimeout("slow"), "did not answer in time"),
     (httpx.ConnectError("down"), "could not be reached"),
     (httpx.Response(500, text="oops"), "returned HTTP 500"),
     (httpx.Response(429, json={"error": {"code": 429, "message": "Quota exceeded"}}),
      "Quota exceeded"),
     (httpx.Response(403, json={"error": {"message": "API key not valid", "status": "X"}}),
      "API key not valid"),
     (httpx.Response(200, text="<html>not json</html>"), "unreadable answer"),
     (httpx.Response(200, json={"unexpected": True}), "no Lighthouse result"),
     (httpx.Response(200, json=saved("psi_error_document.json")), "FAILED_DOCUMENT_REQUEST"),
     (httpx.Response(200, json=saved("psi_runtime_error.json")), "NO_FCP")],
)
def test_a_failed_run_is_not_measured_with_a_reason(answer, reason):
    google = Google(mobile=answer)
    report = client(google).measure(SITE)
    assert "mobile" not in report.results
    assert reason in report.errors["mobile"]
    assert report.results["desktop"].performance == 95  # the other run is unaffected
    assert KEY not in report.errors["mobile"]


def test_both_runs_failing_leaves_nothing_measured():
    report = client(Google(httpx.ReadTimeout("t"), httpx.Response(503))).measure(SITE)
    assert report.results == {}
    assert set(report.errors) == {"mobile", "desktop"}
    assert report.why_not("mobile") == report.errors["mobile"]
    assert report.why_not("nonsense") == "PageSpeed did not measure nonsense"


def test_a_bug_in_one_run_does_not_escape(monkeypatch, caplog):
    google = Google()
    real = PageSpeedClient._run

    def run(self, url, strategy):
        if strategy == "mobile":
            raise RuntimeError("boom")
        return real(self, url, strategy)

    monkeypatch.setattr(PageSpeedClient, "_run", run)
    with caplog.at_level(logging.WARNING):
        report = client(google).measure(SITE)
    assert "failed unexpectedly (RuntimeError)" in report.errors["mobile"]
    assert "desktop" in report.results


def test_the_key_is_never_logged_even_when_everything_fails(caplog):
    google = Google(httpx.ConnectError(f"cannot reach host with {SITE}"), httpx.Response(500))
    with caplog.at_level(logging.DEBUG):
        report = client(google).measure(SITE)
    assert KEY not in caplog.text
    assert KEY not in repr(report)
    assert "not measured" in caplog.text


# --- the key never appears ----------------------------------------------------

ODD_KEY = "AIzaDummy+Key/0123=456&789"
ENCODED = ["AIzaDummy%2BKey%2F0123%3D456%26789", "AIzaDummy%2bKey%2f0123%3d456%26789",
           "AIzaDummy%2BKey/0123%3D456%26789"]
SUSPENDED = f"Permission denied: Consumer 'api_key:{ODD_KEY}' has been suspended. " + " ".join(ENCODED)


def no_key_in(*texts):
    for text in texts:
        for secret in [ODD_KEY, *ENCODED]:
            assert secret not in text
        assert "AIzaDummy" not in text


@pytest.mark.parametrize(
    "answer",
    [httpx.Response(403, json={"error": {"message": SUSPENDED, "status": "PERMISSION_DENIED"}}),
     httpx.Response(200, json={"error": {"message": SUSPENDED}}),
     httpx.Response(403, json={"error": {"status": SUSPENDED}}),
     # long enough that cutting the message first would leave half a key behind
     httpx.Response(403, json={"error": {"message": "x" * 140 + ODD_KEY}}),
     httpx.Response(200, json={"lighthouseResult": {"runtimeError": {"code": SUSPENDED}}}),
     httpx.Response(500, text=SUSPENDED),
     httpx.ConnectError(SUSPENDED),
     httpx.ReadTimeout(SUSPENDED),
     RuntimeError(SUSPENDED)],
    ids=["403", "200-error", "status-only", "cut", "runtime-error", "500-text", "connect",
         "timeout", "unexpected"],
)
def test_a_key_in_googles_error_is_in_no_log_reason_or_exception(answer, caplog):
    google = Google(answer, answer)
    api = client(google, ODD_KEY)
    with caplog.at_level(logging.DEBUG):
        report = api.measure(SITE)
    assert set(report.errors) == {"mobile", "desktop"}
    no_key_in(caplog.text, repr(report), *report.errors.values())
    assert all(record.exc_info is None for record in caplog.records)
    if not isinstance(answer, RuntimeError):  # what a caller of one run would be handed
        with pytest.raises(PsiError) as raised:
            api._run(SITE, "mobile")
        assert raised.value.__context__ is None and raised.value.__cause__ is None
        no_key_in("".join(traceback.format_exception(raised.value)))


def test_a_key_in_any_part_of_a_good_answer_is_removed():
    answer = saved("psi_mobile_good.json")
    lighthouse = answer["lighthouseResult"]
    lighthouse["finalUrl"] = f"{SITE}?k={ODD_KEY}"
    lighthouse["audits"]["network-requests"] = {"details": {"items": [
        {"url": f"{SITE}{ENCODED[0]}.png", "resourceType": "Image", "transferSize": 10}]}}
    google = Google(httpx.Response(200, json=answer), httpx.Response(200, json=answer))
    report = client(google, ODD_KEY).measure(SITE)
    assert report.results["mobile"].images == ((f"{SITE}[redacted].png", 10),)
    no_key_in(repr(report))


@pytest.mark.parametrize("key", ["AIza\nDummy", "AIza Dummy", "AIzaDummy\u00e9", "AIza", "k"])
def test_a_key_that_cannot_be_a_key_is_never_sent(key, caplog):
    google = Google()
    with caplog.at_level(logging.DEBUG):
        report = client(google, key).measure(SITE)
    assert google.requests == []
    assert report.errors["mobile"] == "PAGESPEED_API_KEY does not look like an API key"
    assert "AIza" not in caplog.text


@pytest.mark.parametrize("score", [True, False])
def test_a_boolean_score_is_not_a_score(score):
    data = {"lighthouseResult": {"categories": {"performance": {"score": 0.7}, "seo": {"score": score}},
                                 "audits": {"cumulative-layout-shift": {"numericValue": score}}}}
    result = parse_report(data)
    assert result.seo is None and result.cls is None  # True is not 100, False is not 0
    data["lighthouseResult"]["categories"]["performance"]["score"] = score
    with pytest.raises(PsiError):
        parse_report(data)


# --- the screenshots in the answer ---------------------------------------------

JPG = b"\xff\xd8\xff\xe0"


def whole(kind="jpg", size=800):
    """Bytes that start and end like a real image of this kind."""
    filler = b"x" * size
    if kind == "jpg":
        return JPG + filler + b"\xff\xd9"
    if kind == "png":
        return b"\x89PNG\r\n\x1a\n" + filler + b"\x00\x00\x00\x00IEND\xaeB`\x82"
    payload = b"WEBP" + filler
    return b"RIFF" + len(payload).to_bytes(4, "little") + payload


def data_uri(raw, kind="jpeg"):
    return f"data:image/{kind};base64," + base64.b64encode(raw).decode()


def answer_with(first=None, full=None):
    answer = saved("psi_mobile_good.json")
    lighthouse = answer["lighthouseResult"]
    del lighthouse["audits"]["final-screenshot"], lighthouse["fullPageScreenshot"]
    if first is not None:
        lighthouse["audits"]["final-screenshot"] = {"details": {"type": "screenshot", "data": first}}
    if full is not None:
        lighthouse["fullPageScreenshot"] = {"screenshot": {"data": full}, "nodes": {}}
    return answer


def test_the_screenshots_and_the_final_address_are_read():
    result = parse_report(saved("psi_mobile_good.json"))
    assert result.screenshot.extension == "jpg" and result.screenshot.data.startswith(JPG)
    assert result.full_screenshot.extension == "webp"
    assert result.full_screenshot.data.startswith(b"RIFF")
    assert result.final_urls == (SITE,)


def test_every_address_lighthouse_names_is_kept_once():
    answer = saved("psi_mobile_good.json")
    answer["lighthouseResult"]["finalDisplayedUrl"] = SITE + "#top"
    assert parse_report(answer).final_urls == (SITE + "#top", SITE)


@pytest.mark.parametrize("kind", ["jpg", "png", "webp"])
def test_a_whole_image_is_recognised_by_its_bytes(kind):
    shot = parse_report(answer_with(data_uri(whole(kind)))).screenshot
    assert shot.extension == kind and shot.data == whole(kind)


@pytest.mark.parametrize(
    "raw",
    [b"\xff\xd8\xff",  # three bytes
     b"\xff\xd8\xff\xd9",  # both markers, nothing between
     whole("jpg", size=100),  # too small to be a picture of a page
     whole("jpg")[:-1], whole("jpg")[:600],  # cut off
     whole("png")[:-1], whole("png")[:600], whole("png", size=100),
     whole("webp")[:-1], whole("webp")[:600], whole("webp", size=100),
     whole("webp") + b"more"],
    ids=lambda r: f"{r[:4]!r}-{len(r)}",
)
def test_a_truncated_or_empty_image_is_refused(raw):
    result = parse_report(answer_with(first=data_uri(raw), full=data_uri(raw)))
    assert result.screenshot is None and result.full_screenshot is None


def test_an_answer_without_screenshots_has_none_and_is_still_a_result():
    result = parse_report(answer_with())
    assert result.screenshot is None and result.full_screenshot is None
    assert result.performance is not None


@pytest.mark.parametrize(
    "data",
    ["", "not a data address", "data:image/jpeg;base64,!!!notbase64", "data:image/jpeg;base64,",
     data_uri(b"<html>an error page</html>"), data_uri(b"<svg/>", "svg+xml"),
     "data:text/html;base64," + base64.b64encode(JPG).decode(),
     "data:image/jpeg," + base64.b64encode(JPG).decode(),
     "https://acme.ae/shot.jpg", 7, None, {"data": "x"}, "data:image/jpeg;base64," + "A" * (17 * 1024 * 1024)],
    ids=lambda d: str(d)[:30],
)
def test_something_that_is_not_a_whole_image_is_not_a_screenshot(data):
    result = parse_report(answer_with(first=data, full=data))
    assert result.screenshot is None and result.full_screenshot is None


@pytest.mark.parametrize("broken", [None, [], "x", {"screenshot": None}, {"screenshot": []}])
def test_a_misshapen_full_page_screenshot_is_ignored(broken):
    answer = saved("psi_mobile_good.json")
    answer["lighthouseResult"]["fullPageScreenshot"] = broken
    answer["lighthouseResult"]["audits"]["final-screenshot"] = broken
    result = parse_report(answer)
    assert result.screenshot is None and result.full_screenshot is None
