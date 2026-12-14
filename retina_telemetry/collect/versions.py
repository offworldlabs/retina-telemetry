"""The OS release, read from the file Mender keeps on the node.

``versions.owl_os`` had no source: compose can pass an image tag, but the OS is
not an image and nothing on the node hands its release to a container. Mender
does keep it, in ``/etc/mender/artifact_info``, a plain ``artifact_name=…``
file that is part of the root filesystem and so is replaced with every OS
update. retina-node mounts ``/etc/mender`` read-only for this.

The release is reported as Mender's own inventory reports it
(``rootfs-image.owl-os-pi5.version``, e.g. ``v0.20.0``), so the server can set
the node's word beside Mender's and compare them as they are.

Best-effort, like every host read: a missing or unreadable file is ``None``
and the field is omitted. Nothing waits on it.
"""

from __future__ import annotations

import re
from pathlib import Path

DEFAULT_ARTIFACT_INFO_PATH = Path("/host/etc-mender/artifact_info")

_ARTIFACT_NAME = re.compile(r"^\s*artifact_name\s*=\s*(\S+)\s*$", re.MULTILINE)
#: ``owl-os-<device>-<release>``. The device part has no hyphen-v in it, so the
#: release is everything from the first ``-v``.
_OWL_OS = re.compile(r"^owl-os-.+?-(v\d.*)$")
#: The spec's bound on a version string.
_MAX_CHARS = 64


def read_os_release(path: Path | str = DEFAULT_ARTIFACT_INFO_PATH) -> str | None:
    """The installed OS release, e.g. ``v0.20.0``, or None when it cannot be read.

    An artifact name that is not an owl-os one is returned whole rather than
    dropped: a node on an unexpected image is the one worth hearing about.
    """
    try:
        raw = Path(path).read_text(encoding="utf-8")
    except (OSError, UnicodeDecodeError):
        return None
    found = _ARTIFACT_NAME.search(raw)
    if not found:
        return None
    name = found.group(1)
    release = _OWL_OS.match(name)
    return (release.group(1) if release else name)[:_MAX_CHARS]
