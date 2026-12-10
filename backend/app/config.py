"""Settings from backend/.env, plus the YAML files in app/config_files/."""

import re
from pathlib import Path
from typing import Literal
from zoneinfo import ZoneInfo

import yaml
from pydantic import (
    BaseModel,
    ConfigDict,
    Field,
    SecretStr,
    ValidationError,
    field_validator,
    model_validator,
)
from pydantic_settings import BaseSettings, SettingsConfigDict

BACKEND_DIR = Path(__file__).resolve().parent.parent
CONFIG_FILES_DIR = BACKEND_DIR / "app" / "config_files"
REGIONS_PATH = CONFIG_FILES_DIR / "regions.yaml"
EMAIL_PROVIDERS_PATH = CONFIG_FILES_DIR / "email_providers.yaml"
FINDING_TEXTS_PATH = CONFIG_FILES_DIR / "finding_texts.yaml"

# Crawl limits (spec Sections 3 and 17).
MAX_PAGES = 15  # per site, including the homepage
PAGE_TIMEOUT_SECONDS = 15
SECONDS_BETWEEN_REQUESTS = 1.0
MAX_REDIRECTS = 10
MAX_PAGE_BYTES = 5_000_000
# A page with scripts and fewer visible words than this may only be a JavaScript shell.
JS_SHELL_MAX_WORDS = 50
# TinyFish's text must add at least this many words (and double the count) to be used.
JS_SHELL_MIN_GAIN_WORDS = 30
# Legal-notice pages. Fetched first when the region's page_keywords list them.
IMPRINT_KEYWORDS = ("impressum", "mentions légales", "note legali")
# Query parameters that only say where a visitor came from. They never change the page, so
# they are dropped from every address (the name is percent-decoded and lowercased first).
TRACKING_PARAMETERS = frozenset(
    {
        "fbclid", "gclid", "gclsrc", "gbraid", "wbraid", "dclid", "msclkid", "yclid", "twclid",
        "ttclid", "li_fat_id", "igshid", "srsltid", "mc_cid", "mc_eid", "_hsenc", "_hsmi", "_ga",
        "_gl", "mkt_tok", "vero_id",
    }
)
TRACKING_PREFIXES = ("utm_", "hsa_")
# Links still holding an unrendered template are not addresses.
TEMPLATE_MARKERS = ("{{", "{%", "<%", "${")
# Root-level pages that are very often the homepage again (/index.html and the like are
# always treated as it).
HOMEPAGE_ALIASES = ("/home", "/index", "/home-page")
# A homepage with fewer visible words than this (in its own HTML) that links to one of those
# is a splash page ("Click to enter"): the link leads to the real homepage.
SPLASH_MAX_WORDS = 10
# Never requested: log-in, account and admin areas, logging out, and baskets. Each must
# be a whole path segment (or query name or value), so /cartilage and /blog-outreach are
# still crawled.
SKIP_LINK_SEGMENTS = frozenset(
    {
        "login", "wp-login", "signin", "sign-in", "logout", "log-out", "signout",
        "account", "my-account", "admin", "wp-admin",
        "cart", "add-to-cart", "checkout", "basket",
        "anmelden", "konto", "mein-konto", "warenkorb", "kasse",  # German
        "connexion", "mon-compte", "panier",  # French
        "accedi", "il-mio-account", "carrello",  # Italian
    }
)

# SEO audit thresholds (spec Section 11). Every check reads its limit from here.
SEO_TITLE_MIN_LENGTH = 15  # a title shorter than this (characters) is flagged
SEO_TITLE_MAX_LENGTH = 65  # ... and one longer than this
SEO_ALT_MISSING_MAX_PERCENT = 30  # more than this share of images without alt text is flagged
SEO_THIN_CONTENT_MIN_WORDS = 250  # a homepage with fewer visible words is flagged
SEO_KEYWORDS_MAX_TERMS = 10  # a keywords tag with more terms than this is flagged
SEO_TITLE_BROAD_MIN_SEPARATORS = 3  # a title with this many separators lists 4+ topics
# A separator is a comma (not inside a number), "|", "&", or a dash with spaces around it.
SEO_TITLE_SEPARATOR_PATTERN = r"(?<!\d),|,(?!\d)|\||&|(?<=\s)[-–—](?=\s)"
SEO_PSI_SEO_MIN_SCORE = 80  # PageSpeed SEO score below this is flagged (used by ticket B3)
# Languages written without spaces between words, so a word count says nothing.
SEO_UNSPACED_LANGUAGES = ("zh", "ja", "ko", "th")
# Sitemap files fetched in all: the default /sitemap.xml and the ones robots.txt names together.
SEO_MAX_SITEMAPS_CHECKED = 3
SEO_FILE_MAX_REDIRECTS = 5  # for robots.txt and sitemaps
# Longest quote of a site's own text: in evidence, and in the one-sentence email detail.
SEO_EVIDENCE_QUOTE_MAX_CHARS = 120
SEO_EMAIL_QUOTE_MAX_CHARS = 40
SEO_EMAIL_QUOTE_MAX_WORDS = 5
# Spec Section 14.1: a short label, and one sentence of problem plus fix or benefit.
EMAIL_LABEL_MIN_WORDS = 2
EMAIL_LABEL_MAX_WORDS = 6
EMAIL_DETAIL_MAX_WORDS = 15
# Severity per SEO finding code (spec Section 11).
SEO_SEVERITIES = {
    "SEO_MISSING_TITLE": "high",
    "SEO_BAD_TITLE_LENGTH": "low",
    "SEO_DUPLICATE_TITLES": "medium",
    "SEO_MISSING_META_DESC": "medium",
    "SEO_NO_H1": "medium",
    "SEO_MULTIPLE_H1": "low",
    "SEO_MISSING_ALT": "medium",
    "SEO_NO_SITEMAP": "medium",
    "SEO_NO_ROBOTS": "low",
    "SEO_NOINDEX_HOMEPAGE": "high",
    "SEO_NO_CANONICAL": "low",
    "SEO_NO_SCHEMA": "medium",
    "SEO_NO_OG_TAGS": "low",
    "SEO_THIN_CONTENT": "medium",
    "SEO_META_KEYWORDS_STUFFED": "low",
    "SEO_TITLE_TOO_BROAD": "medium",
    "SEO_PSI_SEO_SCORE": "medium",
}
# Design audit thresholds (spec Section 10). Every check reads its limit from here.
DESIGN_SLOW_MIN_SCORE = 50  # a PageSpeed performance score below this is slow
DESIGN_POOR_LCP_SECONDS = 4  # mobile Largest Contentful Paint above this is poor
DESIGN_LAYOUT_SHIFT_MAX = 0.25  # a Cumulative Layout Shift above this is flagged
DESIGN_HEAVY_IMAGE_BYTES = 500 * 1024  # an image larger than this (500 KB, as PageSpeed counts)
DESIGN_COPYRIGHT_MAX_AGE_YEARS = 2  # a footer year this far (or more) behind this year is old
DESIGN_COPYRIGHT_MIN_YEAR = 1990  # a number below this next to a (c) sign is not a year
DESIGN_OLD_JQUERY_BELOW = 3  # jQuery with a lower major version is outdated
DESIGN_LAYOUT_TABLES_MIN = 2  # this many layout tables on a page count as table layout
# Link and image checks: HEAD requests only, one every second at most, so a cap keeps the
# audit short. The crawl time budget applies to all of them together.
DESIGN_LINK_CHECK_MAX_LINKS = 15
DESIGN_LINK_CHECK_MAX_IMAGES = 15
DESIGN_MAX_REDIRECTS = 5
# Only these answers show a link or image is gone. Every other status (log-in pages, bot
# blocks, a server that refuses HEAD, rate limits, 5xx errors that may pass) proves nothing.
DESIGN_BROKEN_STATUSES = (404, 410)
PAGESPEED_URL = "https://www.googleapis.com/pagespeedonline/v5/runPagespeed"
PAGESPEED_TIMEOUT_SECONDS = 60
# The only free providers DESIGN_FREE_EMAIL_ON_SITE reports (spec Section 10), with the name
# shown in the email. Not email_providers.yaml, which is for dedupe and suppression and also
# holds internet providers' addresses (Section 15).
DESIGN_FREE_EMAIL_PROVIDERS = {
    "gmail.com": "Gmail", "yahoo.com": "Yahoo", "hotmail.com": "Hotmail",
    "outlook.com": "Outlook", "rediffmail.com": "Rediffmail",
}
# Severity per design finding code (spec Section 10).
DESIGN_SEVERITIES = {
    "DESIGN_SLOW_MOBILE": "high",
    "DESIGN_SLOW_DESKTOP": "medium",
    "DESIGN_POOR_LCP": "high",
    "DESIGN_LAYOUT_SHIFT": "medium",
    "DESIGN_NO_VIEWPORT": "high",
    "DESIGN_NO_HTTPS": "high",
    "DESIGN_MIXED_CONTENT": "medium",
    "DESIGN_OLD_COPYRIGHT": "low",
    "DESIGN_BROKEN_LINKS": "medium",
    "DESIGN_BROKEN_IMAGES": "medium",
    "DESIGN_HEAVY_IMAGES": "medium",
    "DESIGN_OUTDATED_TECH": "low",
    "DESIGN_NO_FAVICON": "low",
    "DESIGN_FREE_EMAIL_ON_SITE": "medium",
}
# Every finding code that has email texts.
FINDING_SEVERITIES = SEO_SEVERITIES | DESIGN_SEVERITIES
# The {name} values each finding code's texts may use. A code not listed here may use none.
# The audit that makes the finding fills in exactly these (spec Section 14.1).
FINDING_TEXT_FIELDS = {
    "SEO_MISSING_TITLE": ("where",),
    "SEO_BAD_TITLE_LENGTH": ("where", "length", "min_length", "max_length"),
    "SEO_DUPLICATE_TITLES": ("count",),
    "SEO_MULTIPLE_H1": ("count",),
    "SEO_MISSING_ALT": ("percent",),
    "SEO_NO_OG_TAGS": ("missing",),
    "SEO_THIN_CONTENT": ("words",),
    "SEO_META_KEYWORDS_STUFFED": ("count",),
    "SEO_TITLE_TOO_BROAD": ("title",),
    "SEO_PSI_SEO_SCORE": ("score",),
    "DESIGN_SLOW_MOBILE": ("score",),
    "DESIGN_SLOW_DESKTOP": ("score",),
    "DESIGN_POOR_LCP": ("seconds",),
    "DESIGN_LAYOUT_SHIFT": ("cls", "device"),
    "DESIGN_MIXED_CONTENT": ("count",),
    "DESIGN_OLD_COPYRIGHT": ("year",),
    "DESIGN_BROKEN_LINKS": ("count",),
    "DESIGN_BROKEN_IMAGES": ("count",),
    "DESIGN_HEAVY_IMAGES": ("count", "limit_kb"),
    "DESIGN_OUTDATED_TECH": ("what",),
    "DESIGN_FREE_EMAIL_ON_SITE": ("provider",),
}


# What .env.example used to hold; a name still set to this was never chosen.
APP_NAME_PLACEHOLDER = "[APP_NAME]"


class ConfigError(RuntimeError):
    """The app cannot start: a setting, config file or database is unusable."""


class Settings(BaseSettings):
    model_config = SettingsConfigDict(
        env_file=BACKEND_DIR / ".env",
        # utf-8-sig also accepts the byte-order mark some Windows editors add.
        env_file_encoding="utf-8-sig",
        extra="ignore",
    )

    # SecretStr keeps keys out of logs and tracebacks.
    tinyfish_api_key: SecretStr = SecretStr("")
    pagespeed_api_key: SecretStr = SecretStr("")
    google_oauth_client_secrets_path: Path = Field(
        Path("secrets/client_secret.json"), validate_default=True
    )
    gmail_token_path: Path = Field(Path("secrets/token.json"), validate_default=True)
    daily_send_cap: int = Field(40, ge=0)
    min_seconds_between_sends: int = Field(20, ge=0)
    smtp_verify_enabled: bool = False
    # Only ever set in backend/.env. Startup refuses it empty or still the placeholder.
    app_name: str = ""
    default_region: str = "uae"
    sender_name: str = ""
    tinyfish_daily_limit: int = Field(500, ge=0)  # URLs per UTC day; 0 turns TinyFish off
    crawl_time_budget_seconds: int = Field(90, ge=1)
    crawler_contact_url: str = ""  # shown in the crawler's User-Agent

    @field_validator("crawler_contact_url")
    @classmethod
    def _plain_web_address(cls, value: str) -> str:
        value = value.strip()
        if value and not (value.isascii() and re.fullmatch(r"https?://[^\s();<>\"]+", value)):
            raise ValueError("must be a plain http:// or https:// address, or empty")
        return value

    @field_validator("google_oauth_client_secrets_path", "gmail_token_path")
    @classmethod
    def _relative_to_backend(cls, value: Path) -> Path:
        return value if value.is_absolute() else BACKEND_DIR / value


class _Strict(BaseModel):
    # A misspelt key in a YAML file should fail loudly, not be ignored.
    model_config = ConfigDict(extra="forbid")


class SendWindow(_Strict):
    start: str = Field(pattern=r"^([01]\d|2[0-3]):[0-5]\d$")
    end: str = Field(pattern=r"^([01]\d|2[0-3]):[0-5]\d$")


Weekday = Literal["mon", "tue", "wed", "thu", "fri", "sat", "sun"]


class Region(_Strict):
    """One country profile (spec Section 22a). Every field must be present."""

    name: str
    timezone: str | None
    send_window: SendWindow | None
    workweek: list[Weekday] | None
    page_keywords: list[str]
    role_keywords: list[str]
    compliance_notes: str
    require_extra_confirm: bool
    sensitive_industries: list[str]

    @field_validator("timezone")
    @classmethod
    def _known_timezone(cls, value: str | None) -> str | None:
        if value is not None:
            try:
                ZoneInfo(value)
            # OSError: a folder of zones such as "Europe".
            except (KeyError, ValueError, OSError) as exc:
                raise ValueError(f"unknown time zone {value!r}") from exc
        return value


class _KeywordDefaults(_Strict):
    page_keywords: list[str]
    role_keywords: list[str]


class _RegionsFile(_Strict):
    defaults: _KeywordDefaults
    regions: dict[str, Region] = Field(min_length=1)

    @model_validator(mode="before")
    @classmethod
    def _codes_are_text(cls, data):
        regions = data.get("regions") if isinstance(data, dict) else None
        for code in regions if isinstance(regions, dict) else []:
            if not isinstance(code, str):
                raise ValueError(
                    f"a region code was read as {code!r}, not as text. YAML reads unquoted "
                    'no, yes, on and off as true/false, so quote the code, e.g. "no":'
                )
        return data


class _EmailProvidersFile(_Strict):
    free_email_domains: list[str] = Field(min_length=1)

    @field_validator("free_email_domains")
    @classmethod
    def _lowercase_domains(cls, domains: list[str]) -> list[str]:
        for domain in domains:
            if domain != domain.strip().lower() or "@" in domain or "." not in domain:
                raise ValueError(f"{domain!r} is not a lowercase domain")
        return domains


class FindingText(_Strict):
    """The two fixed email texts of one finding code (spec Section 14.1).

    `{name}` marks a value filled in from the finding. For the length limits it counts as
    one word; the filled-in text is cut to a short quote so the sentence stays short.
    """

    email_label: str
    email_detail: str
    # Optional wording for a count of exactly 1 ("1 link leads to a missing page").
    email_label_one: str | None = None
    email_detail_one: str | None = None

    @field_validator("email_label", "email_label_one")
    @classmethod
    def _short_label(cls, value: str | None) -> str | None:
        if value is None:
            return value
        words = len(value.split())
        if not EMAIL_LABEL_MIN_WORDS <= words <= EMAIL_LABEL_MAX_WORDS:
            raise ValueError(
                f"the label must be {EMAIL_LABEL_MIN_WORDS}-{EMAIL_LABEL_MAX_WORDS} words, "
                f"not {words}"
            )
        if ":" in value:  # the email adds its own colon after the bold label
            raise ValueError("the label must not contain a colon")
        return value

    @field_validator("email_detail", "email_detail_one")
    @classmethod
    def _one_short_sentence(cls, value: str | None) -> str | None:
        if value is None:
            return value
        words = len(value.split())
        if not 1 <= words <= EMAIL_DETAIL_MAX_WORDS:
            raise ValueError(f"the detail must be 1-{EMAIL_DETAIL_MAX_WORDS} words, not {words}")
        return value


_TEXT_FIELD = re.compile(r"\{(\w+)\}")


class _FindingTextsFile(_Strict):
    findings: dict[str, FindingText] = Field(min_length=1)

    @model_validator(mode="after")
    def _only_values_the_code_provides(self):
        """A {name} the audit does not fill in would reach an email as it is, or crash."""
        for code, text in self.findings.items():
            allowed = FINDING_TEXT_FIELDS.get(code, ())
            for field in ("email_label", "email_detail", "email_label_one", "email_detail_one"):
                value = getattr(text, field)
                if value is None:
                    continue
                for name in _TEXT_FIELD.findall(value):
                    if name not in allowed:
                        provides = ", ".join("{" + a + "}" for a in allowed) or "no values"
                        raise ValueError(
                            f"{code} {field} uses {{{name}}}, which {code} does not provide "
                            f"(it provides {provides})"
                        )
                if "{" in _TEXT_FIELD.sub("", value) or "}" in _TEXT_FIELD.sub("", value):
                    raise ValueError(
                        f"{code} {field} has a stray brace; write values as {{name}} only"
                    )
        return self


class _UniqueKeyLoader(yaml.SafeLoader):
    """SafeLoader that refuses repeated keys instead of keeping the last one."""

    def construct_mapping(self, node, deep=False):
        seen = []
        for key_node, _ in node.value:
            if key_node.tag == "tag:yaml.org,2002:merge":
                continue
            key = self.construct_object(key_node, deep=True)
            if key in seen:
                raise yaml.constructor.ConstructorError(
                    None, None, f"duplicate key {key!r}", key_node.start_mark
                )
            seen.append(key)
        return super().construct_mapping(node, deep=deep)


def _load_yaml(path: Path, model: type[BaseModel]):
    """Read and validate a config file. Any failure is a one-line ConfigError."""
    try:
        data = yaml.load(path.read_text(encoding="utf-8"), Loader=_UniqueKeyLoader)
        return model.model_validate(data)
    # ValidationError and UnicodeDecodeError are ValueErrors, so they come first.
    except ValidationError as exc:
        reason = "; ".join(
            ".".join(str(part) for part in error["loc"] or ["file"])
            + ": "
            + error["msg"].removeprefix("Value error, ")
            for error in exc.errors()[:3]
        )
        fix = "Correct that entry (times such as \"17:00\" need quotes)"
    except UnicodeDecodeError:
        reason, fix = "the file is not UTF-8 text", "Save it as UTF-8"
    except ValueError as exc:  # e.g. 2026-02-30, which YAML tries to read as a date
        reason, fix = str(exc), "Fix the impossible value, or put quotes around it"
    except yaml.MarkedYAMLError as exc:
        mark = exc.problem_mark
        where = f" at line {mark.line + 1}, column {mark.column + 1}" if mark else ""
        reason, fix = f"{exc.problem}{where}", "Correct the YAML there"
    except yaml.YAMLError as exc:
        reason, fix = str(exc), "Correct the YAML"
    except OSError as exc:
        reason, fix = f"cannot read the file ({exc.strerror})", "Restore it (git checkout)"
    message = f"Invalid config file {path.name}: {reason}. {fix} in app/config_files/{path.name}."
    raise ConfigError(" ".join(message.split()))


def load_regions(path: Path = REGIONS_PATH) -> dict[str, Region]:
    """Return region code -> profile, with the shared default keywords merged in."""
    parsed = _load_yaml(path, _RegionsFile)
    merged = {}
    for code, region in parsed.regions.items():
        merged[code] = region.model_copy(
            update={
                "page_keywords": list(
                    dict.fromkeys(parsed.defaults.page_keywords + region.page_keywords)
                ),
                "role_keywords": list(
                    dict.fromkeys(parsed.defaults.role_keywords + region.role_keywords)
                ),
            }
        )
    return merged


def load_email_providers(path: Path = EMAIL_PROVIDERS_PATH) -> frozenset[str]:
    return frozenset(_load_yaml(path, _EmailProvidersFile).free_email_domains)


def load_finding_texts(path: Path = FINDING_TEXTS_PATH) -> dict[str, FindingText]:
    """Finding code -> its fixed email label and detail templates."""
    return _load_yaml(path, _FindingTextsFile).findings
