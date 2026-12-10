"""The PageFetcher interface and its two implementations (spec Section 6).

HttpxFetcher is the primary: it returns the site's own HTML, which the audits need.
TinyFishFetcher is only for pages that load but are empty without JavaScript. It is
never used to get past a block (spec Section 3, rule 7). It returns *cleaned* HTML,
so a tag missing from it proves nothing about the site.

TinyFish Fetch API: https://docs.tinyfish.ai/fetch-api/reference (read 2026-12-07).
"""

import codecs
import re
import socket
import ssl
import time
from abc import ABC, abstractmethod
from dataclasses import dataclass, field

import httpx

from app.config import MAX_PAGE_BYTES, PAGE_TIMEOUT_SECONDS
from app.services.urls import is_public_address

TINYFISH_URL = "https://api.fetch.tinyfish.ai"
_TINYFISH_WAIT = 2.0
_TINYFISH_MAX_WAIT = 30.0

_META_CHARSET = re.compile(rb"<meta[^>]+charset\s*=\s*[\"']?\s*([\w.:-]+)", re.IGNORECASE)


class FetchError(Exception):
    """One URL could not be fetched. `kind` says why."""

    def __init__(self, kind: str, detail: str = "") -> None:
        super().__init__(f"{kind}: {detail}" if detail else kind)
        self.kind = kind
        self.detail = detail


class TinyFishUnavailable(Exception):
    """TinyFish itself failed. Stop using it for the rest of this audit."""


@dataclass(frozen=True)
class FetchResult:
    url: str
    status: int | None = None  # TinyFish doesn't report the status of a page it got
    content_type: str = ""
    text: str = ""
    headers: dict = field(default_factory=dict)  # lowercase names
    redirect_to: str | None = None  # a redirect that was not followed
    final_url: str | None = None  # where TinyFish ended up
    links: tuple[str, ...] = ()


class PageFetcher(ABC):
    name: str  # the value stored in pages.fetched_via

    @abstractmethod
    def fetch(self, url: str) -> FetchResult:
        """Fetch one URL. Raises FetchError."""

    def fetch_text(self, url: str) -> FetchResult:
        """Fetch a text file such as robots.txt, whatever Content-Type it claims."""
        return self.fetch(url)

    def head(self, url: str) -> FetchResult:
        """A HEAD request: the status and headers only, no body. For checking a link or image."""
        raise FetchError("unsupported", f"{self.name} cannot make HEAD requests")

    def close(self) -> None:
        pass


# The first bytes of files that are sometimes served as text/html.
_SIGNATURES = (
    (b"%PDF-", "application/pdf"),
    (b"\x89PNG\r\n\x1a\n", "image/png"),
    (b"GIF87a", "image/gif"),
    (b"GIF89a", "image/gif"),
    (b"\xff\xd8\xff", "image/jpeg"),
    (b"PK\x03\x04", "application/zip"),
    (b"\x1f\x8b", "application/gzip"),
    (b"Rar!\x1a\x07", "application/vnd.rar"),
    (b"7z\xbc\xaf\x27\x1c", "application/x-7z-compressed"),
    (b"\xd0\xcf\x11\xe0\xa1\xb1\x1a\xe1", "application/msword"),
    (b"ID3\x02", "audio/mpeg"),
    (b"ID3\x03", "audio/mpeg"),
    (b"ID3\x04", "audio/mpeg"),
    (b"OggS\x00", "audio/ogg"),
    (b"\x7fELF", "application/x-executable"),
    (b"\x00\x00\x01\x00", "image/x-icon"),
    (b"\x00asm", "application/wasm"),
)


def _sniff(body: bytes) -> str | None:
    """The type of a file by its first bytes, or None if it could be a web page."""
    for signature, kind in _SIGNATURES:
        if body.startswith(signature):
            return kind
    if body[:4] == b"RIFF" and body[8:12] in (b"WEBP", b"WAVE", b"AVI "):
        return {b"WEBP": "image/webp", b"WAVE": "audio/wav", b"AVI ": "video/avi"}[body[8:12]]
    if body[4:8] == b"ftyp":
        return "video/mp4"
    return None


def _is_text(content_type: str) -> bool:
    return content_type == "" or content_type.startswith("text/") or "html" in content_type


def _whole_characters(text: str) -> str:
    """Replace half characters (lone surrogates), which the HTML parser can't take."""
    return text.encode("utf-8", errors="replace").decode("utf-8")


def _decode(body: bytes, header_charset: str | None, *, lenient: bool = False) -> str:
    """Header charset, then <meta charset>, then UTF-8. Umlauts in names must survive.

    A name Python doesn't know is passed over. One it knows but can't decode with
    (charset=base64) fails the page, unless `lenient`.
    """
    if body.startswith(codecs.BOM_UTF8):
        return body.decode("utf-8-sig", errors="replace")
    declared = _META_CHARSET.search(body[:4096])
    for name in (header_charset, declared and declared[1].decode("ascii")):
        if not name:
            continue
        try:
            encoding = codecs.lookup(name).name
        except (LookupError, ValueError):
            continue
        # Browsers read "latin-1" as Windows-1252.
        encoding = "cp1252" if encoding == "iso8859-1" else encoding
        try:
            return _whole_characters(body.decode(encoding, errors="replace"))
        except (LookupError, ValueError) as exc:  # ValueError includes UnicodeError
            if not lenient:
                raise FetchError("decode", f"unusable charset {encoding}") from exc
    return body.decode("utf-8", errors="replace")


def _connect_failure(error: BaseException) -> str:
    seen = set()
    while error is not None and id(error) not in seen:
        seen.add(id(error))
        if isinstance(error, socket.gaierror):
            return "dns"
        if isinstance(error, ssl.SSLError):
            return "tls"
        error = error.__cause__ or error.__context__
    return "connect"


def resolve_host(host: str, port: int) -> list[str]:
    """Every IP address the name points to. Raises OSError if there is none."""
    return [info[4][0] for info in socket.getaddrinfo(host, port, type=socket.SOCK_STREAM)]


class HttpxFetcher(PageFetcher):
    name = "httpx"

    def __init__(
        self, user_agent: str, *, transport=None, clock=time.monotonic, resolve=resolve_host
    ) -> None:
        self._clock = clock
        self._resolve = resolve
        self._client = httpx.Client(
            headers={
                "User-Agent": user_agent,
                "Accept": "text/html,application/xhtml+xml;q=0.9,*/*;q=0.8",
            },
            timeout=PAGE_TIMEOUT_SECONDS,
            follow_redirects=False,
            transport=transport,
        )

    def close(self) -> None:
        self._client.close()

    def fetch(self, url: str) -> FetchResult:
        """One request. Redirects are returned, so the crawler can check every hop."""
        return self._get(url, any_type=False)

    def fetch_text(self, url: str) -> FetchResult:
        return self._get(url, any_type=True)

    def head(self, url: str) -> FetchResult:
        """HEAD, with every safeguard of `fetch`: no private address, redirects returned."""
        return self._get(url, any_type=False, method="HEAD")

    def _refuse_private(self, url: httpx.URL) -> None:
        """A public name can point at this machine or its network: look before connecting."""
        host = url.raw_host.decode("ascii")
        try:
            addresses = self._resolve(host, url.port or (443 if url.scheme == "https" else 80))
        except OSError as exc:  # socket.gaierror
            raise FetchError("dns", str(exc)) from exc
        for address in addresses:
            if not is_public_address(address):
                raise FetchError("local_address", f"{host} resolves to {address}")

    def _get(self, url: str, *, any_type: bool, method: str = "GET") -> FetchResult:
        # httpx's timeout is per read; the deadline stops a server that drips bytes.
        deadline = self._clock() + PAGE_TIMEOUT_SECONDS
        try:
            self._refuse_private(httpx.URL(url))
            with self._client.stream(method, url) as response:
                headers = {k.lower(): v for k, v in response.headers.items()}
                content_type = headers.get("content-type", "").split(";")[0].strip().lower()
                status = response.status_code
                if status in (301, 302, 303, 307, 308) and headers.get("location"):
                    return FetchResult(url, status, redirect_to=headers["location"])
                text = ""
                if method == "HEAD":
                    return FetchResult(url, status, content_type, "", headers)
                if any_type or _is_text(content_type):
                    body = bytearray()
                    for chunk in response.iter_bytes():
                        body += chunk
                        if len(body) > MAX_PAGE_BYTES:
                            raise FetchError("too_large")
                        if self._clock() > deadline:
                            raise FetchError("timeout")
                    # A file labelled as a page is not one. (robots.txt is read as it is.)
                    kind = None if any_type else _sniff(bytes(body))
                    if kind:
                        return FetchResult(url, status, kind, "", headers)
                    # A bad charset must not cost us the rules in robots.txt.
                    text = _decode(bytes(body), response.charset_encoding, lenient=any_type)
                return FetchResult(url, status, content_type, text, headers)
        except httpx.ConnectTimeout as exc:
            raise FetchError("connect_timeout") from exc
        except httpx.TimeoutException as exc:
            raise FetchError("timeout") from exc
        except httpx.ConnectError as exc:
            raise FetchError(_connect_failure(exc), str(exc)) from exc
        except httpx.DecodingError as exc:
            raise FetchError("decode", "bad content encoding") from exc
        except (httpx.HTTPError, httpx.InvalidURL, UnicodeError) as exc:
            raise FetchError("protocol", type(exc).__name__) from exc


class _Retryable(Exception):
    def __init__(self, reason: str, wait: float = _TINYFISH_WAIT) -> None:
        super().__init__(reason)
        self.wait = wait


def _retry_after(response: httpx.Response) -> float:
    try:
        seconds = float(response.headers.get("retry-after", ""))
    except ValueError:
        return _TINYFISH_WAIT
    return min(max(seconds, 1.0), _TINYFISH_MAX_WAIT)


class TinyFishFetcher(PageFetcher):
    name = "tinyfish"

    def __init__(self, api_key: str, user_agent: str, *, transport=None, sleep=time.sleep) -> None:
        self._sleep = sleep
        self._client = httpx.Client(
            headers={"X-API-Key": api_key, "User-Agent": user_agent},
            timeout=PAGE_TIMEOUT_SECONDS + 5,  # room for the API around the page load
            transport=transport,
        )

    def close(self) -> None:
        self._client.close()

    def fetch(self, url: str) -> FetchResult:
        """Raises FetchError for a bad page, TinyFishUnavailable if the service fails."""
        try:
            return self._attempt(url)
        except _Retryable as first:
            self._sleep(first.wait)
        try:
            return self._attempt(url)
        except _Retryable as second:
            raise TinyFishUnavailable(str(second)) from second

    def _attempt(self, url: str) -> FetchResult:
        body = {
            "urls": [url],
            "format": "html",
            "links": True,
            "ttl": 0,  # a live fetch: findings must describe the site as it is now
            "per_url_timeout_ms": PAGE_TIMEOUT_SECONDS * 1000,
        }
        try:
            response = self._client.post(TINYFISH_URL, json=body)
        except httpx.HTTPError as exc:
            raise _Retryable(type(exc).__name__) from exc

        if response.status_code != 200:
            try:
                error = response.json()["error"]
                code, details = str(error.get("code")), error.get("details") or {}
                exhausted = details.get("reason") == "free_allowance_exhausted"
            except (ValueError, KeyError, TypeError, AttributeError):
                code, exhausted = "unknown", False
            reason = f"HTTP {response.status_code} {code}"
            # A bad key, an empty wallet or a used-up day won't change in two seconds.
            if response.status_code in (401, 402, 403) or exhausted:
                raise TinyFishUnavailable(reason)
            raise _Retryable(reason, _retry_after(response))

        try:
            data = response.json()
            if data["results"]:
                result = data["results"][0]
                if not isinstance(result["text"], str):
                    raise TypeError("text is not a string")
                return FetchResult(
                    url,
                    content_type="text/html",
                    text=_whole_characters(result["text"]),
                    final_url=result.get("final_url") or url,
                    links=tuple(x for x in result.get("links") or [] if isinstance(x, str)),
                )
            failure = data["errors"][0]
            code, status = str(failure["error"]), failure.get("status")
        except (ValueError, KeyError, IndexError, TypeError, AttributeError) as exc:
            raise _Retryable("unexpected response format") from exc
        if code == "proxy_error":  # TinyFish's own network, not the site
            raise _Retryable(code)
        raise FetchError(code, f"HTTP {status}" if status else "")
