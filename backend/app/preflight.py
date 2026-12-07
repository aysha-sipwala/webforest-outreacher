"""Startup checks, run before the server starts (spec Section 20a).

Every known problem is a ConfigError whose message is one line: what is wrong, which
file or setting, and how to fix it. Setting values are never repeated, as some are
secret. Anything else is left to propagate, so its traceback gets logged.
"""

import sqlite3
from dataclasses import dataclass
from pathlib import Path

from pydantic import ValidationError

from app.config import ConfigError, Region, Settings, load_email_providers, load_regions
from app.db import DATA_DIR, MigrationError, check_database

_NOT_UTF8 = "backend/.env is not UTF-8 text. Open it in your editor and save it as UTF-8."

# Text in SQLite's error message -> how to fix it.
_DATABASE_FIXES = {
    "locked": "Close the other copy of the app, or the tool that has the file open.",
    "readonly": "Remove the read-only setting from the file.",
    "not a database": "Restore a backup. Don't delete it: it holds send history and suppressions.",
    "malformed": "Restore a backup. Don't delete it: it holds send history and suppressions.",
    "unable to open": "Check that the file and its folder can be read and written.",
    "disk is full": "Free some disk space.",
    "disk I/O error": "Check the disk, and that no sync or antivirus tool is holding the file.",
}


@dataclass(frozen=True)
class Preflight:
    settings: Settings
    regions: dict[str, Region]
    free_email_domains: frozenset[str]
    db_path: Path
    schema_version: int


def load_settings() -> Settings:
    env_file = Path(Settings.model_config["env_file"])
    try:
        # UTF-16 without a byte-order mark decodes "successfully" into nonsense.
        if env_file.is_file() and b"\x00" in env_file.read_bytes():
            raise ConfigError(_NOT_UTF8)
        return Settings()
    except UnicodeDecodeError:
        raise ConfigError(_NOT_UTF8) from None
    except ValidationError as exc:
        problems = "; ".join(
            f"{str(error['loc'][0]).upper()} (setting {error['loc'][0]}): {error['msg']}"
            for error in exc.errors()
        )
        raise ConfigError(
            f"Invalid setting in backend/.env: {problems}. Correct it (see .env.example)."
        ) from None
    except OSError as exc:
        raise ConfigError(
            f"Cannot read backend/.env: {exc.strerror}. Check the file's permissions."
        ) from None


def _check_database(db_path: Path) -> int:
    try:
        return check_database(db_path)
    except sqlite3.Error as exc:
        fix = next((fix for text, fix in _DATABASE_FIXES.items() if text in str(exc)), None)
        if fix is None:
            raise  # not a problem with the file, such as broken SQL in a migration
        raise ConfigError(f"Cannot use the database {db_path}: {exc}. {fix}") from None
    except OSError as exc:
        raise ConfigError(
            f"Cannot use the database {db_path}: {exc}. "
            "Check that the file and its folder can be read and written."
        ) from None
    except MigrationError as exc:
        raise ConfigError(f"Cannot use the database {db_path}: {exc}") from None


def run_preflight(settings: Settings | None = None, data_dir: Path = DATA_DIR) -> Preflight:
    """Check settings, both YAML files and the database (which this also migrates)."""
    settings = settings or load_settings()
    if not settings.sender_name.strip():
        raise ConfigError(
            "SENDER_NAME is missing or empty. Set it in backend/.env (copy .env.example "
            "if the file doesn't exist): it is the name recipients see."
        )
    regions = load_regions()
    if settings.default_region not in regions:
        raise ConfigError(
            f"DEFAULT_REGION={settings.default_region!r} is not a region in regions.yaml. "
            f"Set DEFAULT_REGION in backend/.env to one of: {', '.join(regions)}."
        )
    free_email_domains = load_email_providers()
    db_path = data_dir / "app.db"
    return Preflight(settings, regions, free_email_domains, db_path, _check_database(db_path))
