"""Which internal links to crawl first (spec Sections 4 and 12). Lower rank goes first."""

import re
import unicodedata
from urllib.parse import urlsplit

from app.config import IMPRINT_KEYWORDS, SKIP_LINK_SEGMENTS
from app.services.page_parser import Link
from app.services.urls import unquote_path

IMPRINT, KEYWORD, FOOTER, OTHER = range(4)

_ASSET = re.compile(
    r"\.(pdf|jpe?g|png|gif|svg|webp|avif|ico|bmp|tiff?|zip|rar|gz|7z|docx?|xlsx?|pptx?|odt|csv|"
    r"mp[34]|m4a|mov|avi|webm|wav|css|js|json|xml|rss|atom|txt|woff2?|ttf|eot|exe|dmg|apk|ics|vcf)$",
    re.IGNORECASE,
)
_PAGE_EXTENSION = re.compile(r"\.(html?|php|aspx?)$")
_UMLAUTS = str.maketrans({"ä": "ae", "ö": "oe", "ü": "ue"})
# A keyword inside a long phrase ("ten facts about implants") is not a page name.
_MAX_WORDS = 5


def _variants(text: str) -> set[str]:
    """Plain forms of a name, so "Über uns" matches both /ueber-uns and /uber-uns."""
    forms = set()
    # U+0640 (tatweel) only stretches Arabic words: "مـن" is "من".
    lowered = unicodedata.normalize("NFC", text).casefold().replace("\u0640", "")
    for form in (lowered, lowered.translate(_UMLAUTS)):
        letters = unicodedata.normalize("NFKD", form)
        letters = "".join(c for c in letters if not unicodedata.combining(c))
        words = "".join(c if c.isalnum() else " " for c in letters)
        forms.add(" ".join(words.split()))
    return forms - {""}


def _matches(keyword: str, names: set[str]) -> bool:
    for wanted in _variants(keyword):
        joined = wanted.replace(" ", "")
        # "aboutus", "ourteam", "contactpage" and the like.
        glued = {joined, f"{joined}us", f"our{joined}", f"meet{joined}", f"{joined}page"}
        for name in names:
            if len(name.split()) <= _MAX_WORDS and f" {wanted} " in f" {name} ":
                return True
            if name.replace(" ", "") in glued:
                return True
    return False


def is_closed_area(url: str) -> bool:
    """A log-in, account, admin or basket address."""
    parts = urlsplit(url)
    names = [_PAGE_EXTENSION.sub("", s) for s in unquote_path(parts.path).lower().split("/")]
    names += re.split(r"[&=/]", unquote_path(parts.query).lower())
    return not SKIP_LINK_SEGMENTS.isdisjoint(names)


def should_skip(url: str) -> bool:
    """Never requested, whether it was a link or where a redirect points."""
    return bool(_ASSET.search(urlsplit(url).path)) or is_closed_area(url)


def rank(link: Link, page_keywords: list[str]) -> int:
    segments = unquote_path(urlsplit(link.url).path).split("/")
    names = set()
    for text in [link.text, *(_PAGE_EXTENSION.sub("", s) for s in segments)]:
        names |= _variants(text)

    wanted = {keyword.casefold() for keyword in page_keywords}
    if any(_matches(k, names) for k in IMPRINT_KEYWORDS if k in wanted):
        return IMPRINT
    if any(_matches(k, names) for k in page_keywords):
        return KEYWORD
    return FOOTER if link.in_footer else OTHER
