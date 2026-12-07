"""Settings from backend/.env, plus the YAML files in app/config_files/."""

from pathlib import Path
from typing import Literal
from zoneinfo import ZoneInfo

import yaml
from pydantic import BaseModel, ConfigDict, Field, SecretStr, ValidationError, field_validator
from pydantic_settings import BaseSettings, SettingsConfigDict

BACKEND_DIR = Path(__file__).resolve().parent.parent
CONFIG_FILES_DIR = BACKEND_DIR / "app" / "config_files"
REGIONS_PATH = CONFIG_FILES_DIR / "regions.yaml"
EMAIL_PROVIDERS_PATH = CONFIG_FILES_DIR / "email_providers.yaml"


class ConfigError(RuntimeError):
    """A configuration file is missing or invalid."""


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
    app_name: str = Field("[APP_NAME]", min_length=1)
    default_region: str = "uae"
    sender_name: str = ""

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
            except (KeyError, ValueError) as exc:
                raise ValueError(f"unknown time zone {value!r}") from exc
        return value


class _KeywordDefaults(_Strict):
    page_keywords: list[str]
    role_keywords: list[str]


class _RegionsFile(_Strict):
    defaults: _KeywordDefaults
    regions: dict[str, Region] = Field(min_length=1)


class _EmailProvidersFile(_Strict):
    free_email_domains: list[str] = Field(min_length=1)

    @field_validator("free_email_domains")
    @classmethod
    def _lowercase_domains(cls, domains: list[str]) -> list[str]:
        for domain in domains:
            if domain != domain.strip().lower() or "@" in domain or "." not in domain:
                raise ValueError(f"{domain!r} is not a lowercase domain")
        return domains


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
    try:
        data = yaml.load(path.read_text(encoding="utf-8"), Loader=_UniqueKeyLoader)
        return model.model_validate(data)
    except (OSError, UnicodeDecodeError, yaml.YAMLError, ValidationError) as exc:
        raise ConfigError(f"Invalid config file {path.name}: {exc}") from exc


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
