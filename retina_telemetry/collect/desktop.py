"""What a desktop node is told about the computer it runs on.

A Pi reads its identity from Mender's files. A desktop has none: the app that
starts it hashes the computer's own id and passes the result in the
environment, at every start, so a data folder copied to another computer
arrives there with the other computer's value.

The second half is a file retina-gui writes when the owner presses the button
for a link code. It is an event left in a file, like the claim's ask, and read
the same way: tolerantly, because a bad file only costs another press.
"""

from __future__ import annotations

import json
import logging
import re
from dataclasses import dataclass
from pathlib import Path

log = logging.getLogger(__name__)

DEFAULT_LINK_REQUEST_PATH = Path("/data/retina-gui/link-request.json")

_MACHINE_ID = re.compile(r"[0-9a-f]{64}")
_APP_VERSION = re.compile(r"[0-9A-Za-z.+_-]{1,32}")

#: Far more than a timestamp needs. The value is stored and shown again, so a
#: broken file must not be able to grow it.
_MAX_ASK = 64


@dataclass(frozen=True)
class Computer:
    #: SHA-256 of the computer's own id in lowercase hex, or ``None`` when the
    #: app could not read one. Without it nothing can be linked.
    machine_id: str | None
    #: As given, e.g. ``desktop-macos-arm64``, and empty when absent.
    device_type: str
    #: Shown to the owner beside the code, so an unusable one is left out
    #: rather than allowed to stop the linking.
    app_version: str | None


def read_computer(
    machine_id: str | None, device_type: str | None, app_version: str | None
) -> Computer:
    """Check what the environment said. Never raises."""
    if machine_id and not _MACHINE_ID.fullmatch(machine_id):
        # The value itself stays out of the log: it identifies the computer.
        log.error("the machine id is not 64 hex characters; this computer cannot be linked")
        machine_id = None
    if app_version and not _APP_VERSION.fullmatch(app_version):
        log.warning("ignoring an unusable app version: %r", app_version[:64])
        app_version = None
    return Computer(
        machine_id=machine_id or None,
        device_type=device_type or "",
        app_version=app_version or None,
    )


def read_ask(path: Path | str = DEFAULT_LINK_REQUEST_PATH) -> str | None:
    """When the owner last asked for a code, exactly as retina-gui wrote it.

    Text and not a time, because only a change matters: comparing times would
    lose an ask whenever the computer's clock was set back.

    Read every second, so nothing is logged about a file that cannot be used.
    """
    try:
        document = json.loads(Path(path).read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return None
    asked = document.get("requested_at") if isinstance(document, dict) else None
    if not isinstance(asked, str) or not 0 < len(asked) <= _MAX_ASK:
        return None
    return asked
