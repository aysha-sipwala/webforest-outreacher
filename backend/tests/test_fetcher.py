"""Both fetchers against httpx.MockTransport: no connection is ever opened."""

import json
import socket
import ssl

import httpx
import pytest

from app.config import MAX_PAGE_BYTES, Settings
from app.services.crawler import build_fetchers, user_agent
from app.services.fetcher import (
    FetchError,
    HttpxFetcher,
    TinyFishFetcher,
    TinyFishUnavailable,
)
from crawl_support import (  # noqa: F401  (no_network is a fixture)
    Clock,
    no_network,
    resolver,
)

pytestmark = pytest.mark.usefixtures("no_network")

URL = "https://acme.ae/about"
AGENT = "TestApp/1.0 (website audit crawler)"
KEY = "test-key-not-real"


def fetcher(handler, **kwargs):
    kwargs.setdefault("resolve", resolver())
    return HttpxFetcher(AGENT, transport=httpx.MockTransport(handler), **kwargs)


def answering(*args, **kwargs):
    return fetcher(lambda request: httpx.Response(*args, **kwargs))


# --- httpx -----------------------------------------------------------------


def test_sends_an_honest_user_agent():
    seen = []

    def handler(request):
        seen.append(request.headers["user-agent"])
        return httpx.Response(200, html="<p>ok</p>")

    result = fetcher(handler).fetch(URL)
    assert seen == [AGENT]
    assert (result.status, result.content_type, result.text) == (200, "text/html", "<p>ok</p>")


def test_the_timeout_is_15_seconds():
    assert HttpxFetcher(AGENT)._client.timeout == httpx.Timeout(15)


def test_redirects_are_returned_not_followed():
    calls = []

    def handler(request):
        calls.append(str(request.url))
        return httpx.Response(301, headers={"Location": "https://linkedin.com/x"})

    result = fetcher(handler).fetch(URL)
    assert result.redirect_to == "https://linkedin.com/x"
    assert calls == [URL]


@pytest.mark.parametrize(
    ("headers", "body"),
    [
        ({"Content-Type": "text/html; charset=ISO-8859-1"}, "Geschäftsführer".encode("latin-1")),
        ({"Content-Type": "text/html"},
         '<meta charset="iso-8859-1">Geschäftsführer'.encode("latin-1")),
        ({"Content-Type": "text/html"}, "Geschäftsführer".encode("utf-8")),
        ({"Content-Type": "text/html; charset=nonsense"}, "Geschäftsführer".encode("utf-8")),
        ({"Content-Type": "text/html"}, "Geschäftsführer".encode("utf-8-sig")),
    ],
)
def test_umlauts_survive_decoding(headers, body):
    assert "Geschäftsführer" in answering(200, headers=headers, content=body).fetch(URL).text


@pytest.mark.parametrize("charset", ["base64", "rot13", "hex", "zlib", "idna", "undefined"])
@pytest.mark.parametrize("where", ["header", "meta"])
def test_a_charset_that_cannot_decode_is_a_clear_error(charset, where):
    headers = {"Content-Type": "text/html"}
    body = b"<p>a..\xff</p>"
    if where == "header":
        headers["Content-Type"] += f"; charset={charset}"
    else:
        body = f'<meta charset="{charset}">'.encode() + body
    with pytest.raises(FetchError) as error:
        answering(200, headers=headers, content=body).fetch(URL)
    assert error.value.kind == "decode"


def test_half_characters_are_replaced():
    headers = {"Content-Type": "text/html; charset=utf-7"}
    text = answering(200, headers=headers, content=b"a+2AA-b").fetch(URL).text
    text.encode("utf-8")  # would raise on a lone surrogate
    assert text.startswith("a") and text.endswith("b")


def test_a_broken_content_encoding_is_a_decode_error():
    broken = answering(200, headers={"Content-Type": "text/html", "Content-Encoding": "gzip"},
                       content=iter([b"not gzip at all"]))
    with pytest.raises(FetchError) as error:
        broken.fetch(URL)
    assert error.value.kind == "decode"


FILES = [
    (b"%PDF-1.7\n%\xe2\xe3", "application/pdf"),
    (b"\x89PNG\r\n\x1a\n\x00\x00", "image/png"),
    (b"GIF89a\x01\x00", "image/gif"),
    (b"GIF87a\x01\x00", "image/gif"),
    (b"\xff\xd8\xff\xe0\x00\x10JFIF", "image/jpeg"),
    (b"RIFF\x00\x00\x00\x00WEBPVP8 ", "image/webp"),
    (b"PK\x03\x04\x14\x00", "application/zip"),
    (b"\x1f\x8b\x08\x00", "application/gzip"),
    (b"\x00\x00\x00\x18ftypmp42", "video/mp4"),
    (b"ID3\x03\x00\x00", "audio/mpeg"),
    (b"\x7fELF\x02\x01", "application/x-executable"),
    (b"\xd0\xcf\x11\xe0\xa1\xb1\x1a\xe1", "application/msword"),
    (b"Rar!\x1a\x07\x00", "application/vnd.rar"),
    (b"7z\xbc\xaf\x27\x1c\x00\x04", "application/x-7z-compressed"),
    (b"ID3\x02\x00\x00", "audio/mpeg"),
    (b"ID3\x04\x00\x00", "audio/mpeg"),
    (b"OggS\x00\x02", "audio/ogg"),
    (b"\x00\x00\x01\x00\x01\x00", "image/x-icon"),
    (b"\x00asm\x01\x00\x00\x00", "application/wasm"),
]


@pytest.mark.parametrize(("body", "kind"), FILES)
@pytest.mark.parametrize("label", ["text/html", "text/html; charset=utf-8", "application/xhtml+xml",
                                   "text/plain", None])
def test_a_file_labelled_as_a_page_is_reported_as_what_it_is(body, kind, label):
    headers = {"Content-Type": label} if label else {}
    result = answering(200, headers=headers, content=body).fetch(URL)
    assert (result.status, result.content_type, result.text) == (200, kind, "")


@pytest.mark.parametrize(
    "body",
    [b"<!DOCTYPE html><title>x</title>", b"\xef\xbb\xbf<html>", b"  \n<html>", b"ID3 tags explained",
     b"GIF89 is a format", b"%PDF is a format", b"PKI is hard", b"RIFF is a format",
     "<html><title>Grüße</title>".encode("utf-16"), b"plain words"],
)
def test_real_pages_are_not_mistaken_for_files(body):
    headers = {"Content-Type": "text/html; charset=utf-16"} if body[:2] in (b"\xff\xfe",) else {
        "Content-Type": "text/html"}
    result = answering(200, headers=headers, content=body).fetch(URL)
    assert result.content_type.startswith("text/html") and result.text


def test_robots_txt_is_never_sniffed():
    body = b"ID3\x03\nUser-agent: *\nDisallow: /x\n"
    result = answering(200, headers={"Content-Type": "application/octet-stream"},
                       content=body).fetch_text(URL)
    assert "Disallow: /x" in result.text


def test_binary_bodies_are_not_read():
    result = answering(200, headers={"Content-Type": "image/png"}, content=b"\x89PNG").fetch(URL)
    assert (result.content_type, result.text) == ("image/png", "")


def test_a_huge_page_is_refused():
    big = answering(200, html="a" * (MAX_PAGE_BYTES + 1))
    with pytest.raises(FetchError) as error:
        big.fetch(URL)
    assert error.value.kind == "too_large"


def test_a_server_that_drips_bytes_hits_the_deadline():
    clock = Clock()

    def drip():
        for _ in range(100):
            clock.now += 4
            yield b"<p>"

    slow = fetcher(lambda request: httpx.Response(200, content=drip(),
                                                  headers={"Content-Type": "text/html"}),
                   clock=clock)
    with pytest.raises(FetchError) as error:
        slow.fetch(URL)
    assert error.value.kind == "timeout"
    assert clock.now < 1000 + 24


def raising(error, cause=None):
    def handler(request):
        if cause:
            raise error from cause
        raise error

    return fetcher(handler)


@pytest.mark.parametrize(
    ("error", "cause", "kind"),
    [
        (httpx.ConnectError("x"), socket.gaierror(11001, "getaddrinfo failed"), "dns"),
        (httpx.ConnectError("x"), ssl.SSLCertVerificationError("bad cert"), "tls"),
        (httpx.ConnectError("x"), ConnectionRefusedError(), "connect"),
        (httpx.ConnectTimeout("x"), None, "connect_timeout"),
        (httpx.ReadTimeout("x"), None, "timeout"),
        (httpx.RemoteProtocolError("x"), None, "protocol"),
    ],
)
def test_network_failures_are_classified(error, cause, kind):
    with pytest.raises(FetchError) as raised:
        raising(error, cause).fetch(URL)
    assert raised.value.kind == kind


@pytest.mark.parametrize(
    ("low_level", "kind"),
    [
        (socket.gaierror(11001, "getaddrinfo failed"), "dns"),
        (ConnectionRefusedError(10061, "refused"), "connect"),
        (TimeoutError("timed out"), "connect_timeout"),
    ],
)
def test_classification_through_the_real_httpx_stack(monkeypatch, low_level, kind):
    """The mocks above assume how httpx chains errors; this checks it really does."""

    def fail(*args, **kwargs):
        raise low_level

    for name in ("HTTP_PROXY", "HTTPS_PROXY", "ALL_PROXY"):
        monkeypatch.delenv(name, raising=False)
    monkeypatch.setattr(socket, "create_connection", fail)
    with pytest.raises(FetchError) as raised:
        HttpxFetcher(AGENT, resolve=resolver()).fetch(URL)
    assert raised.value.kind == kind


# --- where a name points ---------------------------------------------------


def resolving(answer):
    """A fetcher whose DNS gives `answer` for acme.ae, and the requests it then made."""
    sent = []

    def handler(request):
        sent.append(request)
        return httpx.Response(200, html="ok")

    return fetcher(handler, resolve=resolver({"acme.ae": answer})), sent


@pytest.mark.parametrize(
    "answer",
    [
        ["127.0.0.1"], ["127.8.8.8"], ["::1"], ["10.0.0.1"], ["172.16.5.5"], ["192.168.1.1"],
        ["fd00::1"], ["169.254.169.254"], ["fe80::1"], ["0.0.0.0"], ["::"], ["100.64.0.1"],
        ["240.0.0.1"], ["4000::1"], ["224.0.0.1"], ["::ffff:127.0.0.1"], ["64:ff9b::a00:1"],
        ["93.184.216.34", "10.0.0.1"],  # one bad address is enough
    ],
)
@pytest.mark.parametrize("method", ["fetch", "fetch_text"])
def test_a_name_that_points_at_a_private_address_is_never_connected_to(answer, method):
    http, sent = resolving(answer)
    with pytest.raises(FetchError) as error:
        getattr(http, method)(URL)
    assert error.value.kind == "local_address"
    assert error.value.detail == f"acme.ae resolves to {answer[-1]}"
    assert sent == []


@pytest.mark.parametrize(
    "address",
    ["93.184.216.34", "2606:4700::6810:84e5", "::ffff:93.184.216.34", "64:ff9b::5db8:d822"],
)
def test_a_public_address_is_fetched(address):
    http, sent = resolving([address])
    assert http.fetch(URL).text == "ok"
    assert len(sent) == 1


def test_a_name_that_does_not_resolve_is_a_dns_error():
    http, sent = resolving(socket.gaierror(11001, "getaddrinfo failed"))
    with pytest.raises(FetchError) as error:
        http.fetch(URL)
    assert error.value.kind == "dns" and sent == []


def test_the_resolver_is_asked_for_the_ascii_name_and_the_port():
    asked = []

    def resolve(host, port):
        asked.append((host, port))
        return ["93.184.216.34"]

    http = fetcher(lambda request: httpx.Response(200), resolve=resolve)
    for url in ["https://xn--zrich-kva.ch/", "http://acme.ae/", "http://acme.ae:8080/"]:
        http.fetch(url)
    assert asked == [("xn--zrich-kva.ch", 443), ("acme.ae", 80), ("acme.ae", 8080)]


def test_by_default_the_system_resolver_is_used(monkeypatch):
    answer = [(socket.AF_INET, socket.SOCK_STREAM, 6, "", ("127.0.0.1", 443))]
    monkeypatch.setattr(socket, "getaddrinfo", lambda *args, **kwargs: answer)
    sent = []
    transport = httpx.MockTransport(lambda request: sent.append(request) or httpx.Response(200))
    with pytest.raises(FetchError) as error:
        HttpxFetcher(AGENT, transport=transport).fetch(URL)
    assert error.value.kind == "local_address" and sent == []


# --- TinyFish --------------------------------------------------------------


class Api:
    """Plays back one response per call, and records the requests and waits."""

    def __init__(self, *responses):
        self.responses = list(responses)
        self.requests = []
        self.waits = []
        self.fetcher = TinyFishFetcher(
            KEY, AGENT, transport=httpx.MockTransport(self.handle), sleep=self.waits.append
        )

    def handle(self, request):
        self.requests.append(request)
        response = self.responses.pop(0)
        if isinstance(response, Exception):
            raise response
        return response


def success(**extra):
    result = {"url": URL, "final_url": URL + "/", "text": "<h1>Hi</h1>", "title": "Hi"} | extra
    return httpx.Response(200, json={"results": [result], "errors": []})


def failure(error, **extra):
    entry = {"url": URL, "error": error} | extra
    return httpx.Response(200, json={"results": [], "errors": [entry]})


def api_error(status, code, details=None, headers=None):
    body = {"error": {"code": code, "message": "m", "details": details}}
    return httpx.Response(status, json=body, headers=headers)


def test_request_matches_the_documented_api():
    api = Api(success(links=[URL, 5]))
    result = api.fetcher.fetch(URL)

    [request] = api.requests
    assert (request.method, str(request.url)) == ("POST", "https://api.fetch.tinyfish.ai")
    assert request.headers["x-api-key"] == KEY
    assert request.headers["content-type"] == "application/json"
    assert json.loads(request.content) == {
        "urls": [URL], "format": "html", "links": True, "ttl": 0, "per_url_timeout_ms": 15000,
    }
    assert (result.text, result.final_url, result.links) == ("<h1>Hi</h1>", URL + "/", (URL,))
    assert result.status is None  # TinyFish doesn't report it
    assert api.waits == []


@pytest.mark.parametrize("code", ["target_http_error", "bot_blocked", "timeout", "empty_content"])
def test_a_page_level_error_is_not_retried(code):
    api = Api(failure(code, status=403))
    with pytest.raises(FetchError) as error:
        api.fetcher.fetch(URL)
    assert error.value.kind == code
    assert len(api.requests) == 1


@pytest.mark.parametrize(
    "first",
    [
        api_error(429, "RATE_LIMIT_EXCEEDED"),
        api_error(500, "INTERNAL_ERROR"),
        api_error(503, "SERVICE_BUSY"),
        httpx.Response(502, text="<html>Bad gateway</html>"),
        httpx.Response(200, text="not json"),
        httpx.Response(200, json={"results": [], "errors": []}),
        httpx.Response(200, json={"results": [{"text": None}], "errors": []}),
        failure("proxy_error"),
        httpx.ReadTimeout("slow"),
        httpx.ConnectError("down"),
    ],
)
def test_a_service_failure_is_retried_once(first):
    api = Api(first, success())
    assert api.fetcher.fetch(URL).text == "<h1>Hi</h1>"
    assert len(api.requests) == 2 and len(api.waits) == 1


def test_failing_twice_gives_up():
    api = Api(api_error(500, "INTERNAL_ERROR"), api_error(500, "INTERNAL_ERROR"), success())
    with pytest.raises(TinyFishUnavailable, match="HTTP 500 INTERNAL_ERROR"):
        api.fetcher.fetch(URL)
    assert len(api.requests) == 2


@pytest.mark.parametrize(("header", "wait"), [("7", 7.0), ("600", 30.0), ("soon", 2.0)])
def test_429_waits_as_asked_within_limits(header, wait):
    api = Api(api_error(429, "RATE_LIMIT_EXCEEDED", headers={"Retry-After": header}), success())
    api.fetcher.fetch(URL)
    assert api.waits == [wait]


@pytest.mark.parametrize(
    "response",
    [
        api_error(401, "INVALID_API_KEY"),
        api_error(402, "INSUFFICIENT_CREDITS"),
        api_error(403, "FORBIDDEN"),
        api_error(429, "RATE_LIMIT_EXCEEDED", {"reason": "free_allowance_exhausted"}),
    ],
)
def test_failures_that_will_not_pass_are_not_retried(response):
    api = Api(response)
    with pytest.raises(TinyFishUnavailable) as error:
        api.fetcher.fetch(URL)
    assert len(api.requests) == 1 and api.waits == []
    assert KEY not in str(error.value)


# --- building them ---------------------------------------------------------


def test_without_a_key_there_is_no_tinyfish():
    http, tinyfish = build_fetchers(Settings(_env_file=None))
    assert isinstance(http, HttpxFetcher) and tinyfish is None


def test_with_a_key_there_is():
    _, tinyfish = build_fetchers(Settings(_env_file=None, tinyfish_api_key=KEY))
    assert tinyfish._client.headers["x-api-key"] == KEY


@pytest.mark.parametrize(
    ("name", "expected"),
    [("TestApp", "TestApp/1.0"), ("Prüf\r\nTool", "PrfTool/1.0"), ("é", "site-auditor/1.0")],
)
def test_user_agent_is_a_safe_header(name, expected):
    assert user_agent(name) == f"{expected} (website audit crawler)"


def test_user_agent_carries_the_contact_url_from_config():
    settings = Settings(
        _env_file=None, app_name="TestApp", crawler_contact_url=" https://agency.example/ "
    )
    http, _ = build_fetchers(settings)
    assert http._client.headers["user-agent"] == (
        "TestApp/1.0 (website audit crawler; +https://agency.example/)"
    )


@pytest.mark.parametrize(
    "url", ["agency.example", "ftp://a.example", "https://a b", "https://a.example/)(",
            "https://a.example/\r\nX-Evil: 1", "https://zürich.example"]
)
def test_a_contact_url_that_would_break_the_header_is_refused(url):
    with pytest.raises(ValueError, match="crawler_contact_url"):
        Settings(_env_file=None, crawler_contact_url=url)
