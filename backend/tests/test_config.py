import re

import pytest
import yaml

from app.config import (
    BACKEND_DIR,
    EMAIL_PROVIDERS_PATH,
    REGIONS_PATH,
    ConfigError,
    Settings,
    load_email_providers,
    load_regions,
)

REQUIRED_REGION_FIELDS = {
    "name",
    "timezone",
    "send_window",
    "workweek",
    "page_keywords",
    "role_keywords",
    "compliance_notes",
    "require_extra_confirm",
    "sensitive_industries",
}

ENV_VARIABLES = {
    "TINYFISH_API_KEY",
    "TINYFISH_DAILY_LIMIT",
    "CRAWL_TIME_BUDGET_SECONDS",
    "CRAWLER_CONTACT_URL",
    "PAGESPEED_API_KEY",
    "GOOGLE_OAUTH_CLIENT_SECRETS_PATH",
    "GMAIL_TOKEN_PATH",
    "DAILY_SEND_CAP",
    "MIN_SECONDS_BETWEEN_SENDS",
    "SMTP_VERIFY_ENABLED",
    "APP_NAME",
    "DEFAULT_REGION",
    "SENDER_NAME",
}


def spec_yaml(first_key):
    """The YAML block in PROJECT_SPEC.md (Section 20a) that starts with first_key."""
    spec = (BACKEND_DIR.parent / "PROJECT_SPEC.md").read_text(encoding="utf-8")
    [block] = [
        block
        for block in re.findall(r"```yaml\n(.*?)```", spec, re.S)
        if block.startswith(first_key)
    ]
    return yaml.safe_load(block)


@pytest.mark.parametrize(
    ("path", "first_key"),
    [(REGIONS_PATH, "defaults:"), (EMAIL_PROVIDERS_PATH, "free_email_domains:")],
)
def test_config_file_matches_the_spec_exactly(path, first_key):
    # To change a value on purpose, change it in the spec too.
    assert yaml.safe_load(path.read_text(encoding="utf-8")) == spec_yaml(first_key)


def test_duplicate_region_block_is_rejected(tmp_path):
    original = REGIONS_PATH.read_text(encoding="utf-8")
    duplicate = """  ch:
    name: Switzerland again
    timezone: Europe/Zurich
    send_window: null
    workweek: null
    page_keywords: []
    role_keywords: []
    compliance_notes: "x"
    require_extra_confirm: false
    sensitive_industries: []
"""
    path = tmp_path / "regions.yaml"
    path.write_text(original + duplicate, encoding="utf-8")
    with pytest.raises(ConfigError, match=r"regions\.yaml: duplicate key 'ch'"):
        load_regions(path)


@pytest.mark.parametrize(
    ("loader", "text", "key"),
    [
        (load_regions, "defaults: {page_keywords: [], page_keywords: []}", "page_keywords"),
        (
            load_email_providers,
            "free_email_domains: [a.com]\nfree_email_domains: [b.com]",
            "free_email_domains",
        ),
    ],
)
def test_duplicate_key_is_rejected_in_any_config_file(tmp_path, loader, text, key):
    path = tmp_path / "config.yaml"
    path.write_text(text, encoding="utf-8")
    with pytest.raises(ConfigError, match=f"duplicate key '{key}'"):
        loader(path)


@pytest.mark.parametrize("code", ["uae", "ch", "other"])
def test_each_profile_has_every_required_field(code):
    raw = yaml.safe_load(REGIONS_PATH.read_text(encoding="utf-8"))
    assert set(raw["regions"][code]) == REQUIRED_REGION_FIELDS


def test_regions_load_with_expected_values():
    regions = load_regions()
    assert set(regions) == {"uae", "ch", "other"}

    uae = regions["uae"]
    assert uae.timezone == "Asia/Dubai"
    assert (uae.send_window.start, uae.send_window.end) == ("09:00", "17:00")
    assert uae.workweek == ["mon", "tue", "wed", "thu", "fri"]
    assert uae.require_extra_confirm is False

    ch = regions["ch"]
    assert ch.timezone == "Europe/Zurich"
    assert (ch.send_window.start, ch.send_window.end) == ("08:30", "17:00")
    assert ch.require_extra_confirm is True
    assert "Anwälte" in ch.sensitive_industries


def test_default_keywords_are_added_to_every_region():
    regions = load_regions()
    for region in regions.values():
        assert "founder" in region.role_keywords
        assert "about" in region.page_keywords
        assert len(region.role_keywords) == len(set(region.role_keywords))
    assert "من نحن" in regions["uae"].page_keywords
    assert "Impressum" in regions["ch"].page_keywords
    assert "Impressum" not in regions["uae"].page_keywords


@pytest.mark.parametrize(
    "change",
    [
        lambda region: region.pop("require_extra_confirm"),
        lambda region: region.update(timezone="Europe/Atlantis"),
        lambda region: region.update(workweek=["monday"]),
        lambda region: region.update(send_window={"start": "9am", "end": "17:00"}),
        lambda region: region.update(complience_notes="misspelt key"),
    ],
)
def test_invalid_region_is_rejected(tmp_path, change):
    raw = yaml.safe_load(REGIONS_PATH.read_text(encoding="utf-8"))
    change(raw["regions"]["ch"])
    path = tmp_path / "regions.yaml"
    path.write_text(yaml.safe_dump(raw, allow_unicode=True), encoding="utf-8")
    with pytest.raises(ConfigError):
        load_regions(path)


def test_email_providers_load():
    providers = load_email_providers()
    assert {"gmail.com", "bluewin.ch", "gmx.ch", "rediffmail.com"} <= providers


@pytest.mark.parametrize("entry", ["Gmail.com", "me@gmail.com", "gmail"])
def test_invalid_email_provider_is_rejected(tmp_path, entry):
    path = tmp_path / "providers.yaml"
    path.write_text(f"free_email_domains: ['{entry}']", encoding="utf-8")
    with pytest.raises(ConfigError):
        load_email_providers(path)


def test_env_example_lists_every_variable_with_no_secrets():
    lines = (BACKEND_DIR / ".env.example").read_text(encoding="utf-8").splitlines()
    values = dict(line.split("=", 1) for line in lines if line and not line.startswith("#"))
    assert set(values) == ENV_VARIABLES
    assert {name.upper() for name in Settings.model_fields} == ENV_VARIABLES
    assert values["TINYFISH_API_KEY"] == values["PAGESPEED_API_KEY"] == ""


def test_env_example_has_no_app_name_only_a_blank_with_a_comment():
    lines = (BACKEND_DIR / ".env.example").read_text(encoding="utf-8").splitlines()
    [line] = [line for line in lines if line.startswith("APP_NAME=")]
    assert line.split("=", 1)[1].strip().startswith("#")  # nothing before the comment
    assert "crawler User-Agent and logs" in line
    assert Settings(_env_file=BACKEND_DIR / ".env.example").app_name == ""


def test_the_app_name_has_no_default():
    assert Settings(_env_file=None).app_name == ""


def test_env_example_is_a_valid_env_file():
    settings = Settings(_env_file=BACKEND_DIR / ".env.example")
    assert settings.daily_send_cap == 40
    assert settings.min_seconds_between_sends == 20
    assert settings.smtp_verify_enabled is False
    assert settings.gmail_token_path == BACKEND_DIR / "secrets" / "token.json"


def test_api_keys_are_hidden_when_settings_are_printed(monkeypatch):
    monkeypatch.setenv("TINYFISH_API_KEY", "super-secret-value")
    settings = Settings(_env_file=None)
    assert "super-secret-value" not in repr(settings)
    assert settings.tinyfish_api_key.get_secret_value() == "super-secret-value"
