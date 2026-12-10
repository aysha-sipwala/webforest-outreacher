"""Which email addresses on a page are presented as the business's own contact (spec Section 10).

An address merely being on a page proves nothing: it may be a customer's in a testimonial, an
example in a form's help text, or someone else's in an article. One counts only if

- it is on a contact page, or
- the page presents it as the contact: in the footer, the site header, an <address> or contact
  block; after a label such as "Email:" or "Contact us at"; or as the business's `email` in
  structured data.

Never from a testimonial, review, comment, quotation or code sample, never one written as an
example, and never a placeholder such as yourname@. When in doubt the address does not count.
"""

import json
import re
from urllib.parse import unquote, urlsplit

EMAIL = re.compile(r"[A-Za-z0-9._%+\-]+@[A-Za-z0-9\-]+(?:\.[A-Za-z0-9\-]+)+")

# Where an address was found, the most telling first. PAGE is anywhere else: it counts only on
# a contact page.
CONTACT_PAGE, FOOTER, HEADER, ADDRESS, BLOCK, LABEL, DATA, PAGE = range(8)

_PLACEHOLDERS = {
    "example", "name", "yourname", "your.name", "your-name", "your_name", "you", "email",
    "youremail", "your.email", "your-email", "user", "username", "someone", "test",
    "john.doe", "johndoe", "jane.doe", "firstname.lastname", "abc", "xyz",
}
_CONTACT_NAME = (
    r"(?:contacts?(?:[-_ ]?us)?|get[-_ ]in[-_ ]touch|reach[-_ ]us|kontakt|"
    r"nous[-_ ]contacter|contactez[-_ ]nous|contatti|contacto)"
)
_CONTACT_PAGE = re.compile(_CONTACT_NAME, re.IGNORECASE)
_NOT_OURS = re.compile(
    r"testimonial|(?<![a-z])reviews?(?![a-z])|(?<![a-z])comments?(?![a-z])|customer[-_]?say",
    re.IGNORECASE,
)
_QUOTING_TAGS = {"blockquote", "q", "code", "pre", "samp"}
_SITE_HEADER_NAMES = {"header", "site-header", "masthead", "topbar", "top-bar"}
_CONTACT_BLOCK = re.compile(r"(?<![a-z])(?:contacts?|contactus|kontakt)(?![a-z])(?![-_]lens)",
                            re.IGNORECASE)
_EXAMPLE_BEFORE = re.compile(
    r"(?:e\.g\.|\beg\b|\bexample\b|\bsample\b|\bsuch as\b|\bz\.\s?b\.|\bpar exemple\b)"
    r"[^@]{0,20}$",
    re.IGNORECASE,
)
# The whole of what stands before the address is a label ...
_LABEL = re.compile(
    r"(?:our )?(?:e-?mail|mail|courriel|contact|kontakt|enquiries|inquiries|bookings|appointments)"
    r"(?: (?:us|id|address))?(?: (?:at|on))? ?:?",
    re.IGNORECASE,
)
# ... or it ends by inviting the reader to write to "us".
_WRITE_TO_US = re.compile(
    r"(?:\b(?:e-?mail|mail|contact|reach|write to) us(?: today)?(?: (?:at|on|via e-?mail(?: at)?))?"
    r"|\bour e-?mail(?: address)? is|\bsend us an? e-?mail(?: (?:at|to))?) ?:?$",
    re.IGNORECASE,
)
_LINK_WORDS = re.compile(
    r"(?:e-?mail|contact|write to|mail|reach) us(?: today| now)?|get in touch|"
    r"send(?: us)? an? e-?mail",
    re.IGNORECASE,
)
# Structured data about these is not about the business.
_NOT_THE_BUSINESS = {
    "person", "review", "comment", "article", "blogposting", "newsarticle", "jobposting", "event",
}


def is_contact_page(url: str, title: str, headings: list[str]) -> bool:
    """By its address (/contact, /contact-us, /kontakt ...), title or main heading."""
    last = unquote(urlsplit(url).path).rstrip("/").rsplit("/", 1)[-1]
    last = re.sub(r"\.(?:html?|php|aspx?)$", "", last, flags=re.IGNORECASE)
    names = [last, *re.split(r"\s*[|\-–—:·]\s+|\s+[|\-–—:·]\s*|\|", title), *headings]
    return any(_CONTACT_PAGE.fullmatch(" ".join(n.split())) for n in names if n)


def _ancestors(element):
    while element is not None and element.name not in (None, "body", "html", "[document]"):
        yield element
        element = element.parent


def _names(element) -> list[str]:
    return [n for n in (element.get("id"), *(element.get("class") or [])) if n]


def _quoted(element) -> bool:
    """Inside a testimonial, review, comment, quotation or code sample."""
    return any(
        e.name in _QUOTING_TAGS
        or "review" in str(e.get("itemtype") or "").lower()
        or any(_NOT_OURS.search(n) for n in _names(e))
        for e in _ancestors(element)
    )


def _block(element) -> int | None:
    """The part of the page that presents contact details, if the element is in one."""
    chain = list(_ancestors(element))
    in_article = any(e.name == "article" for e in chain)
    for e in chain:
        names = _names(e)
        role = e.get("role")
        if not in_article and (
            e.name == "footer" or role == "contentinfo" or any("footer" in n.lower() for n in names)
        ):
            return FOOTER
        if not in_article and (
            (e.name == "header" and not e.find_parent(["main", "section"])) or role == "banner"
            or any(n.lower() in _SITE_HEADER_NAMES for n in names)
        ):
            return HEADER
        if e.name == "address":
            return ADDRESS
        if any(_CONTACT_BLOCK.search(n) for n in names):
            return BLOCK
    return None


def _before(prefix: str, previous) -> str:
    """What stands just before an address: the rest of its own piece of text, or else the piece
    before it (not a link: "Contact" in a menu labels nothing)."""
    text = re.split(r"[|•·;,]", prefix)[-1]
    text = " ".join(text.split()).strip(" -–—>()[]✉📧")
    if not text and previous is not None and not previous.find_parent("a"):
        text = " ".join(previous.split()).strip(" -–—>|•·()[]✉📧")
    return text


def _labelled(before: str) -> bool:
    return bool(_LABEL.fullmatch(before) or _WRITE_TO_US.search(before))


def _structured(data) -> list[str]:
    """The `email` values that structured data gives for the business itself."""
    nodes = data if isinstance(data, list) else [data]
    nodes = [n for top in nodes if isinstance(top, dict) for n in [top, *_list(top.get("@graph"))]]
    values = []
    for node in nodes:
        if not isinstance(node, dict):
            continue
        kinds = {str(k).lower() for k in _list(node.get("@type"))}
        if kinds & _NOT_THE_BUSINESS:
            continue
        for owner in (node, node.get("publisher")):
            if isinstance(owner, dict):
                for holder in (owner, *_list(owner.get("contactPoint"))):
                    if isinstance(holder, dict):
                        values += [v for v in _list(holder.get("email")) if isinstance(v, str)]
    return values


def _list(value) -> list:
    if value is None:
        return []
    return value if isinstance(value, list) else [value]


def find_emails(soup) -> list[tuple[str, int]]:
    """(address, where) for each address on the page that could count, the best place of each."""
    found: dict[str, int] = {}

    def add(address: str, where: int) -> None:
        address = address.lower()
        if address.split("@", 1)[0] in _PLACEHOLDERS:
            return
        found[address] = min(where, found.get(address, PAGE))

    body = soup.body or soup
    skip = ("script", "style", "noscript", "template")
    previous = None
    before_link: dict[int, str] = {}  # id(<a>) -> what stands before it
    for text in body.strings:
        if text.parent.name in skip or not text.strip():
            continue
        anchor = text.find_parent("a")
        if anchor is not None:
            before_link.setdefault(id(anchor), _before("", previous))
        for match in EMAIL.finditer(text):
            element = text.parent
            before = _before(text[: match.start()], previous)
            raw_before = text[: match.start()].strip() or str(previous or "")
            if _quoted(element) or _EXAMPLE_BEFORE.search(raw_before):
                continue
            where = _block(element)
            add(match.group(), where if where is not None else LABEL if _labelled(before) else PAGE)
        previous = text

    for anchor in body.find_all("a", href=re.compile(r"^\s*mailto:", re.IGNORECASE)):
        if _quoted(anchor):
            continue
        address = unquote(anchor["href"].split(":", 1)[1].split("?")[0]).strip()
        words = " ".join(anchor.get_text(" ").split()).strip(" -–—>→»✉📧")
        before = before_link.get(id(anchor), "")
        if _EXAMPLE_BEFORE.search(before):
            continue
        where = _block(anchor)
        if where is None:
            invited = _labelled(before) or _LINK_WORDS.fullmatch(words) or _LABEL.fullmatch(words)
            where = LABEL if invited else PAGE
        for one in EMAIL.findall(address):
            add(one, where)

    for script in soup.find_all("script", type=re.compile(r"ld\+json", re.IGNORECASE)):
        try:
            data = json.loads(script.get_text())
        except (ValueError, RecursionError):
            continue  # unreadable: it presents nothing
        for value in _structured(data):
            for one in EMAIL.findall(value):
                add(one, DATA)
    return list(found.items())
