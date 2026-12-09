"""The little the crawler needs from a page's HTML."""

import re
from dataclasses import dataclass

from bs4 import BeautifulSoup

from app.services.urls import absolute_url

_FOOTER = re.compile("footer", re.IGNORECASE)
# content="0; url=..." (the "url=" is optional). A bare number only reloads the page.
_REFRESH = re.compile(r"\s*[\d.]*\s*[;,\s]\s*(?:url\s*=\s*)?(.+)", re.IGNORECASE | re.DOTALL)
# location = "...", location.href = "...", location.replace("..."), location.assign("...")
_SCRIPT_REDIRECT = re.compile(
    r"""\blocation(?:\s*\.\s*href)?\s*=\s*(["'`])(.*?)\1"""
    r"""|\blocation\s*\.\s*(?:replace|assign)\s*\(\s*(["'`])(.*?)\3"""
)


@dataclass(frozen=True)
class Link:
    url: str
    text: str = ""
    in_footer: bool = False


@dataclass(frozen=True)
class ParsedPage:
    title: str | None
    meta_description: str | None
    h1_count: int
    word_count: int
    has_script: bool
    links: tuple[Link, ...]
    redirects: tuple[str, ...]  # where a meta refresh or inline script would send a browser
    readable_text: str  # what a visitor can read, <noscript> included; no script or title


def _clean(text: str) -> str | None:
    return " ".join(text.split()) or None


def _in_footer(anchor) -> bool:
    for parent in anchor.parents:
        if parent.name in ("body", "html", None):
            return False
        names = " ".join([parent.get("id") or "", *(parent.get("class") or [])])
        if parent.name == "footer" or parent.get("role") == "contentinfo" or _FOOTER.search(names):
            return True
    return False


def _redirects(soup: BeautifulSoup, base: str) -> tuple[str, ...]:
    """Only what is written out in the page: a computed address or a .js file isn't seen."""
    targets = []
    for meta in soup.find_all("meta", attrs={"http-equiv": re.compile("^refresh$", re.I)}):
        if found := _REFRESH.match(meta.get("content") or ""):
            targets.append(found[1].strip().strip("\"'"))
    scripts = [script.get_text() for script in soup.find_all("script")]
    scripts += [tag["onload"] for tag in soup.find_all(onload=True)]
    for code in scripts:
        for found in _SCRIPT_REDIRECT.finditer(code.replace("\\/", "/")):
            targets.append(found[2] or found[4] or "")
    return tuple(u for target in targets if (u := absolute_url(base, target)))


def parse_page(html: str, url: str) -> ParsedPage:
    soup = BeautifulSoup(html, "lxml")

    base_tag = soup.find("base", href=True)
    base = (absolute_url(url, base_tag["href"]) or url) if base_tag else url
    links = []
    for anchor in soup.find_all("a", href=True):
        target = absolute_url(base, anchor["href"])
        if not target:
            continue
        words = [anchor.get_text(" "), anchor.get("title") or "", anchor.get("aria-label") or ""]
        words += [image.get("alt") or "" for image in anchor.find_all("img")]
        text = next((cleaned for w in words if (cleaned := _clean(w))), "")
        links.append(Link(target, text, _in_footer(anchor)))

    # An <svg> can have its own <title>, which is not the page's.
    title_tag = next((t for t in soup.find_all("title") if not t.find_parent("svg")), None)
    meta = soup.find("meta", attrs={"name": re.compile(r"^description$", re.IGNORECASE)})
    has_script = any(s.get("type") != "application/ld+json" for s in soup.find_all("script"))
    redirects = _redirects(soup, base)

    title = _clean(title_tag.get_text()) if title_tag else None
    description = _clean(meta.get("content") or "") if meta else None
    for tag in soup(["script", "style", "template", "svg", "title"]):
        tag.decompose()
    # <noscript> is what a client without JavaScript, like ours, is shown.
    readable_text = soup.get_text(" ")
    for tag in soup("noscript"):
        tag.decompose()
    return ParsedPage(
        title=title,
        meta_description=description,
        h1_count=len(soup.find_all("h1")),
        word_count=len(soup.get_text(" ").split()),
        has_script=has_script,
        links=tuple(links),
        redirects=redirects,
        readable_text=readable_text,
    )
