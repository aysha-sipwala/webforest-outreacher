"""PageSpeed Insights API v5 client (spec Sections 6, 10 and 17).

Google runs Lighthouse on the page and returns scores and measurements. It is free with an
API key. Mobile and desktop are two separate runs, made at the same time.

The same answer carries the homepage screenshots (checked against a live response, 2026-12-10,
Lighthouse 13.7.0): `audits.final-screenshot` is the first screen, a small JPEG, and
`fullPageScreenshot` (not an audit) is the whole page, a WebP.

Anything that goes wrong (no key, an HTTP error, a timeout, an answer without a score) makes
that strategy "not measured", with a short reason. A score is never guessed (Section 3).

The key travels in a header, never in the address. Google can still quote it back in an error
message, so every string of an answer has the key (as written and URL-encoded) replaced with
"[redacted]" before anything reads it, and unexpected errors are logged without their message
text. The tests do this with a dummy key and faked answers; they do not cover a key written some
other way (shortened, base64), or what the HTTP library logs on a real connection.

API: https://developers.google.com/speed/docs/insights/v5/get-started (read 2026-12-09).
"""

import base64
import binascii
import logging
import re
import traceback
from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass, field
from urllib.parse import quote, quote_plus

import httpx

from app.config import PAGESPEED_TIMEOUT_SECONDS, PAGESPEED_URL

logger = logging.getLogger("app.pagespeed")

STRATEGIES = ("mobile", "desktop")
# A data: address longer than this is not a screenshot.
_MAX_IMAGE_CHARS = 16 * 1024 * 1024
# A smaller file is not a picture of a web page, only the shell of one.
_MIN_IMAGE_BYTES = 500
REDACTED = "[redacted]"
# What an API key can be made of, and no shorter. Other characters would make the HTTP library
# quote the header in its own error message; a very short value would be "redacted" out of
# ordinary words and addresses.
_KEY_SHAPE = re.compile(r"[!-~]{8,}")


def safe_traceback(exc: BaseException) -> str:
    """Where an error happened, without its message: the message may quote a secret."""
    return "".join(traceback.format_tb(exc.__traceback__))


class PsiError(Exception):
    """One PageSpeed run gave nothing usable. The message is fit to show."""


@dataclass(frozen=True)
class Screenshot:
    extension: str  # "jpg", "png" or "webp", from the bytes themselves
    data: bytes


@dataclass(frozen=True)
class PsiStrategyResult:
    """What one run (mobile or desktop) measured. None means that part was not measured."""

    performance: int | None  # 0-100
    seo: int | None  # 0-100
    lcp_seconds: float | None
    cls: float | None
    images: tuple[tuple[str, int], ...] | None  # (address, bytes) of every image loaded
    final_urls: tuple[str, ...] = ()  # where Lighthouse says it ended up
    screenshot: Screenshot | None = None  # the first screen
    full_screenshot: Screenshot | None = None  # the whole page


@dataclass
class PsiReport:
    url: str
    results: dict[str, PsiStrategyResult] = field(default_factory=dict)
    errors: dict[str, str] = field(default_factory=dict)  # strategy -> why it has no result

    def why_not(self, strategy: str) -> str:
        return self.errors.get(strategy) or f"PageSpeed did not measure {strategy}"


def _percent(category) -> int | None:
    score = category.get("score") if isinstance(category, dict) else None
    if isinstance(score, bool) or not isinstance(score, (int, float)):
        return None
    return round(score * 100)


def _number(audit) -> float | None:
    value = audit.get("numericValue") if isinstance(audit, dict) else None
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        return None
    return float(value)


def _images(audit) -> tuple[tuple[str, int], ...] | None:
    try:
        items = audit["details"]["items"]
    except (KeyError, TypeError):
        return None
    found = []
    for item in items if isinstance(items, list) else []:
        if not isinstance(item, dict) or not isinstance(item.get("url"), str):
            continue
        kind = str(item.get("resourceType") or "").lower()
        if kind != "image" and not str(item.get("mimeType") or "").lower().startswith("image/"):
            continue
        size = item.get("transferSize") or item.get("resourceSize")
        if isinstance(size, (int, float)) and not isinstance(size, bool) and size > 0:
            found.append((item["url"], int(size)))
    return tuple(found)


def _screenshot(data) -> Screenshot | None:
    """The picture in a `data:...;base64,` address, or None if it is not a whole image.

    Whole means: the right first bytes, the right last bytes (for WebP, the length it states
    for itself), and not too small to be a picture. The pixels are not decoded.
    """
    if not isinstance(data, str) or len(data) > _MAX_IMAGE_CHARS:
        return None
    header, comma, body = data.partition(",")
    if not comma or not header.startswith("data:image/") or not header.endswith(";base64"):
        return None
    try:
        raw = base64.b64decode(body, validate=True)
    except (binascii.Error, ValueError):
        return None
    if len(raw) < _MIN_IMAGE_BYTES:
        return None
    if raw.startswith(b"\xff\xd8\xff") and raw.endswith(b"\xff\xd9"):
        return Screenshot("jpg", raw)
    if raw.startswith(b"\x89PNG\r\n\x1a\n") and raw.endswith(b"IEND\xaeB`\x82"):
        return Screenshot("png", raw)
    if (raw[:4] == b"RIFF" and raw[8:12] == b"WEBP"
            and int.from_bytes(raw[4:8], "little") + 8 == len(raw)):
        return Screenshot("webp", raw)
    return None


def _inside(value, *keys):
    for key in keys:
        if not isinstance(value, dict):
            return None
        value = value.get(key)
    return value


def parse_report(data) -> PsiStrategyResult:
    """The numbers from one PageSpeed answer. Raises PsiError if there is no score."""
    if not isinstance(data, dict):
        raise PsiError("PageSpeed gave an unreadable answer")
    if isinstance(data.get("error"), dict):
        message = str(data["error"].get("message") or data["error"].get("status") or "an error")
        raise PsiError(f"PageSpeed returned an error: {' '.join(message.split())[:150]}")
    lighthouse = data.get("lighthouseResult")
    if not isinstance(lighthouse, dict):
        raise PsiError("PageSpeed gave no Lighthouse result")
    if lighthouse.get("runtimeError"):
        code = str((lighthouse["runtimeError"] or {}).get("code") or "unknown")
        raise PsiError(f"Lighthouse could not load the page ({code})")
    categories = lighthouse.get("categories")
    categories = categories if isinstance(categories, dict) else {}
    performance = _percent(categories.get("performance"))
    if performance is None:
        raise PsiError("PageSpeed gave no performance score")
    audits = lighthouse.get("audits")
    audits = audits if isinstance(audits, dict) else {}
    lcp = _number(audits.get("largest-contentful-paint"))
    return PsiStrategyResult(
        performance=performance,
        seo=_percent(categories.get("seo")),
        lcp_seconds=None if lcp is None else lcp / 1000,
        cls=_number(audits.get("cumulative-layout-shift")),
        images=_images(audits.get("network-requests")),
        final_urls=tuple(dict.fromkeys(
            lighthouse[key] for key in ("finalDisplayedUrl", "finalUrl", "mainDocumentUrl")
            if isinstance(lighthouse.get(key), str) and lighthouse[key]
        )),
        screenshot=_screenshot(_inside(audits, "final-screenshot", "details", "data")),
        full_screenshot=_screenshot(
            _inside(lighthouse, "fullPageScreenshot", "screenshot", "data")
        ),
    )


class PageSpeedClient:
    def __init__(
        self, api_key: str, *, transport=None, timeout: float = PAGESPEED_TIMEOUT_SECONDS
    ) -> None:
        key = api_key.strip()
        self._unusable = None  # why no request is made
        if not key:
            self._unusable = "PAGESPEED_API_KEY is not set"
        elif not _KEY_SHAPE.fullmatch(key):
            self._unusable = "PAGESPEED_API_KEY does not look like an API key"
        forms = set() if self._unusable else {key, quote(key, safe=""), quote(key), quote_plus(key)}
        self._secret = re.compile(
            "|".join(re.escape(f) for f in sorted(forms, key=len, reverse=True)), re.IGNORECASE
        ) if forms else None
        self._client = httpx.Client(
            headers={} if self._unusable else {"X-Goog-Api-Key": key},
            timeout=timeout,
            transport=transport,
        )

    def close(self) -> None:
        self._client.close()

    def _scrub(self, value):
        """`value` (text, or parsed JSON) with the key replaced wherever it appears."""
        if self._secret is None:
            return value
        if isinstance(value, str):
            return self._secret.sub(REDACTED, value)
        if isinstance(value, list):
            return [self._scrub(item) for item in value]
        if isinstance(value, dict):
            return {self._scrub(k): self._scrub(v) for k, v in value.items()}
        return value

    def _run(self, url: str, strategy: str) -> PsiStrategyResult:
        params = [("url", url), ("strategy", strategy), ("category", "performance"),
                  ("category", "seo")]
        # Raised outside the except blocks, so the library's error is not chained to ours.
        problem = None
        try:
            response = self._client.get(PAGESPEED_URL, params=params)
        except httpx.TimeoutException as exc:
            problem = f"PageSpeed did not answer in time ({type(exc).__name__})"
        except httpx.HTTPError as exc:
            problem = f"PageSpeed could not be reached ({type(exc).__name__})"
        if problem:
            raise PsiError(problem)
        try:
            data = self._scrub(response.json())  # before anything reads or cuts a message
        except ValueError:
            data = None
        if response.status_code != 200:
            if isinstance(data, dict) and isinstance(data.get("error"), dict):
                parse_report(data)  # raises with Google's own message
            raise PsiError(f"PageSpeed returned HTTP {response.status_code}")
        return parse_report(data)

    def measure(self, url: str) -> PsiReport:
        """Both strategies, at the same time. Never raises."""
        report = PsiReport(url)
        if self._unusable:
            report.errors = {strategy: self._unusable for strategy in STRATEGIES}
            return report

        def one(strategy: str):
            try:
                return self._run(url, strategy)
            except PsiError as exc:
                return exc
            except Exception as exc:  # a bug here must not stop the audit
                logger.error("PageSpeed %s run failed unexpectedly (%s)\n%s",
                             strategy, type(exc).__name__, safe_traceback(exc))
                return PsiError(f"PageSpeed failed unexpectedly ({type(exc).__name__})")

        with ThreadPoolExecutor(max_workers=len(STRATEGIES)) as pool:
            outcomes = list(pool.map(one, STRATEGIES))
        for strategy, outcome in zip(STRATEGIES, outcomes):
            if isinstance(outcome, PsiError):
                report.errors[strategy] = str(outcome)
                logger.warning("PageSpeed %s not measured for %s: %s", strategy, url, outcome)
            else:
                report.results[strategy] = outcome
        return report
