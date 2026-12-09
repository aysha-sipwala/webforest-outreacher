"""URL normalisation. `normalise_url` is the one definition of a site's domain.

POST /audits (B6) and the CSV import (B9) must use it too, so dedupe matches.
"""

import ipaddress
import re
from dataclasses import dataclass
from urllib.parse import unquote, unquote_plus, urljoin, urlsplit

import idna

from app.config import TEMPLATE_MARKERS, TRACKING_PARAMETERS, TRACKING_PREFIXES

MAX_URL_LENGTH = 2000

# Never fetched (spec Sections 3 and 5), including their short-link domains.
SOCIAL_DOMAINS = (
    "linkedin.com",
    "lnkd.in",
    "facebook.com",
    "fb.com",
    "fb.me",
    "instagram.com",
    "instagr.am",
)

# Names that only mean something on this machine or its network.
_LOCAL_SUFFIXES = ("localhost", "local", "internal", "lan", "home.arpa")

# IPv6 addresses that stand for an IPv4 one on IPv6-only networks.
_NAT64 = ipaddress.ip_network("64:ff9b::/96")

_HOST = re.compile(r"^[a-z0-9_-]+(\.[a-z0-9_-]+)+$")
_INDEX_FILE = re.compile(r"/index\.(html?|php|aspx?)$", re.IGNORECASE)


class InvalidUrl(ValueError):
    """The text is not a website address that may be crawled."""


def is_tracking(parameter: str) -> bool:
    """`name=value` (or just `name`): does it only record where the visitor came from?"""
    name = unquote_plus(parameter.split("=", 1)[0]).strip().lower()  # utm%5Fsource too
    return name in TRACKING_PARAMETERS or name.startswith(TRACKING_PREFIXES)


def unquote_path(text: str) -> str:
    """Percent-decoded as UTF-8, or as Latin-1 for an old site whose addresses aren't UTF-8."""
    try:
        return unquote(text, errors="strict")
    except UnicodeDecodeError:
        return unquote(text, encoding="latin-1")


def strip_www(host: str) -> str:
    return host[4:] if host.startswith("www.") and "." in host[4:] else host


def ascii_host(host: str) -> str:
    """Lowercase, no trailing dot, and punycode for names such as zürich.ch."""
    host = host.strip().rstrip(".").lower()
    if not host.isascii():
        try:
            host = idna.encode(host, uts46=True).decode("ascii")
        except idna.IDNAError as exc:
            raise InvalidUrl(f"{host!r} is not a valid domain name") from exc
    return host


def is_social(host: str) -> bool:
    host = host.rstrip(".").lower()
    return any(host == domain or host.endswith("." + domain) for domain in SOCIAL_DOMAINS)


def is_local_or_ip(host: str) -> bool:
    """This machine or its network, or an address instead of a name. Never fetched."""
    host = host.rstrip(".").lower()
    # "localhost", "router", IPv6, and anything still percent-encoded.
    if "." not in host or ":" in host or "%" in host:
        return True
    # 127.0.0.1, also when written 127.1 or 0x7f.0.0.0x1.
    if re.fullmatch(r"\d+|0x[0-9a-f]*", host.rsplit(".", 1)[-1]):
        return True
    return any(host == suffix or host.endswith("." + suffix) for suffix in _LOCAL_SUFFIXES)


def is_public_address(address: str) -> bool:
    """False for loopback, private, link-local, reserved and other non-internet IPs."""
    ip = ipaddress.ip_address(address)
    if ip.version == 6:
        if ip in _NAT64:
            ip = ipaddress.ip_address(int(ip) & 0xFFFFFFFF)
        elif ip.ipv4_mapped:
            ip = ip.ipv4_mapped
    return ip.is_global and not (ip.is_reserved or ip.is_multicast)


def _resolve_dots(path: str) -> str:
    """Apply "." and ".." (also written %2e), so what is checked is what is requested."""
    segments = path.split("/")[1:]
    kept: list[str] = []
    for number, segment in enumerate(segments, start=1):
        dots = segment.lower().replace("%2e", ".")
        if dots not in (".", ".."):
            kept.append(segment)
            continue
        if dots == ".." and kept:
            kept.pop()
        if number == len(segments):
            kept.append("")  # /a/b/.. is the folder /a/
    return "/" + "/".join(kept)


@dataclass(frozen=True)
class SiteAddress:
    domain: str  # lowercase host without www: what dedupe compares
    host: str  # the host to request, with www if it was typed
    port: int | None = None

    @property
    def other_host(self) -> str:
        """The www or non-www twin of `host`."""
        return self.domain if self.host != self.domain else f"www.{self.host}"

    def homepage(self, scheme: str, host: str) -> str:
        port = f":{self.port}" if self.port else ""
        return f"{scheme}://{host}{port}/"


def normalise_url(text: str) -> SiteAddress:
    """Accept what a person types or pastes. The path and query are dropped."""
    text = (text or "").strip()
    if not text:
        raise InvalidUrl("Enter a website address")
    if len(text) > MAX_URL_LENGTH:
        raise InvalidUrl("That address is too long")
    if "://" not in text:
        text = "https://" + text.lstrip("/")
    try:
        parts = urlsplit(text)
        port = parts.port
        raw_host = parts.hostname or ""
    except ValueError as exc:
        raise InvalidUrl("That is not a valid website address") from exc
    if parts.scheme.lower() not in ("http", "https"):
        raise InvalidUrl("The address must start with http:// or https://")
    if parts.username is not None or parts.password is not None:
        raise InvalidUrl("Enter a website address, not an email address or a login link")

    host = ascii_host(raw_host)
    try:
        ipaddress.ip_address(host)
    except ValueError:
        pass
    else:
        raise InvalidUrl("Enter a domain name, not an IP address")
    if not _HOST.match(host) or not any(c.isalpha() for c in host.rsplit(".", 1)[-1]):
        raise InvalidUrl("That is not a valid website address")
    if is_social(host):
        raise InvalidUrl("LinkedIn, Facebook and Instagram pages are never fetched")
    return SiteAddress(
        domain=strip_www(host), host=host, port=None if port in (80, 443) else port
    )


def absolute_url(base: str, href: str) -> str | None:
    """Resolve a link. None if it isn't a fetchable web address (mailto:, #top, ...)."""
    href = (href or "").strip()
    if not href or href.startswith("#") or len(href) > MAX_URL_LENGTH:
        return None
    decoded = unquote(href)
    if any(marker in href or marker in decoded for marker in TEMPLATE_MARKERS):
        return None  # {{ url }}, <%= url %>, ${link}: never filled in, so not an address
    # As browsers do: before the query, a backslash is a forward slash.
    end = re.search(r"[?#]|$", href).start()
    href = href[:end].replace("\\", "/") + href[end:]
    try:
        parts = urlsplit(urljoin(base, href))
        if parts.scheme not in ("http", "https") or not parts.hostname:
            return None
        if parts.username is not None:
            return None
        port = f":{parts.port}" if parts.port else ""
        host = ascii_host(parts.hostname)
    except ValueError:  # includes InvalidUrl
        return None
    if ":" in host:
        host = f"[{host}]"  # IPv6
    query = "&".join(p for p in parts.query.split("&") if p and not is_tracking(p))
    path = _resolve_dots(parts.path or "/")
    return f"{parts.scheme}://{host}{port}{path}" + (f"?{query}" if query else "")


def host_of(url: str) -> str:
    return (urlsplit(url).hostname or "").lower()


def page_key(url: str) -> str:
    """Two URLs with the same key are the same page.

    The scheme, www, a final / and the order of the query parameters don't matter.
    """
    parts = urlsplit(url)
    path = _INDEX_FILE.sub("/", unquote(parts.path)).rstrip("/")
    query = "&".join(sorted(p for p in parts.query.split("&") if p))
    return strip_www((parts.hostname or "").lower()) + path + (f"?{query}" if query else "")
