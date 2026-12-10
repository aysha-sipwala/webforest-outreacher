"""Where homepage screenshots are kept (spec Sections 8 and 10).

The pictures come from the PageSpeed response (`pagespeed.py`); no browser runs on this machine.
They live in data/screenshots/<audit_id>/: `<device>.jpg` is the first screen, which the audit
row points at, and `<device>-full.webp` is the whole page, when PageSpeed sends one (a .png or
other of these three is kept as received).

A picture is first written under a temporary name and renamed only after the audit has been
stored, so a save that fails leaves the earlier files exactly as they were.
"""

import logging
import os
import re
import uuid
from dataclasses import dataclass
from pathlib import Path

from app.services.pagespeed import Screenshot

logger = logging.getLogger("app.screenshot")

DEVICES = ("desktop", "mobile")
EXTENSIONS = ("jpg", "png", "webp")
_SAFE_AUDIT_ID = re.compile(r"[A-Za-z0-9_-]{1,64}")


def safe_audit_id(audit_id: str) -> str:
    """The id, if it can sit in a file path (letters, digits, - and _ only). ValueError if not."""
    if not isinstance(audit_id, str) or not _SAFE_AUDIT_ID.fullmatch(audit_id):
        raise ValueError("the audit id is not safe to use in a file path")
    return audit_id


def screenshot_path(audit_id: str, device: str, extension: str, *, full: bool = False) -> str:
    """Where a screenshot lives, relative to the data folder."""
    safe_audit_id(audit_id)
    if device not in DEVICES:
        raise ValueError(f"unknown device {device!r}")
    if extension not in EXTENSIONS:
        raise ValueError(f"unknown image type {extension!r}")
    return f"screenshots/{audit_id}/{device}{'-full' if full else ''}.{extension}"


@dataclass(frozen=True)
class Staged:
    """One picture written under a temporary name, waiting to be put in place."""

    device: str
    full: bool
    relative: str  # the path it will have, relative to the data folder
    target: Path
    temporary: Path

    def publish(self) -> None:
        os.replace(self.temporary, self.target)  # whole, or not at all

    def discard(self) -> None:
        """Remove the temporary file, if it is still there."""
        _delete(self.temporary)


def stage(
    data_dir: Path, audit_id: str, device: str, image: Screenshot, *, full: bool = False
) -> Staged:
    """Write the picture under a temporary name. Raises OSError, leaving nothing behind."""
    relative = screenshot_path(audit_id, device, image.extension, full=full)
    target = data_dir / relative
    temporary = target.with_name(f"{target.name}.{uuid.uuid4().hex}.part")
    target.parent.mkdir(parents=True, exist_ok=True)
    try:
        temporary.write_bytes(image.data)
    except OSError:
        _delete(temporary)
        raise
    return Staged(device, full, relative, target, temporary)


def remove_screenshots(data_dir: Path, audit_id: str, device: str) -> None:
    """Delete this device's pictures from an earlier run, which would now be out of date."""
    for extension in EXTENSIONS:
        for full in (False, True):
            _delete(data_dir / screenshot_path(audit_id, device, extension, full=full))


def _delete(path: Path) -> None:
    try:
        path.unlink(missing_ok=True)
    except OSError:
        logger.warning("Could not delete %s", path.name, exc_info=True)
