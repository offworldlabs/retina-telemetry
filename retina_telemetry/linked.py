"""The identity of a computer that was linked to its owner by a code.

A Pi has its id from Mender and only its token from us. A desktop gets both in
one answer, and they are worth something only together and only on the computer
they were given to. So one file holds them: the id, the token, which computer
they belong to, and whether the server has since refused the token.

**The token is in memory only while it may be used.** A token that was refused,
or that came here in a folder copied from another computer, never gets as far
as a snapshot, so every loop that checks for one stays silent by itself.
"""

from __future__ import annotations

import contextlib
import json
import logging
import os
import re
from dataclasses import asdict, dataclass, field, fields, replace
from pathlib import Path
from typing import Any

from retina_telemetry.state import TOKEN_MODE, State

log = logging.getLogger(__name__)

DEFAULT_IDENTITY_PATH = Path("/data/retina-telemetry/identity.json")

#: Beside the identity, for the rest of the node: the id and nothing else.
NODE_ID_NAME = "node_id"
NODE_ID_MODE = 0o644

_NODE_ID = re.compile(r"dsk[0-9a-f]{8}")
_MACHINE_ID = re.compile(r"[0-9a-f]{64}")
#: What fits into a header. Anything else would fail on every request.
_TOKEN = re.compile(r"[!-~]+")


@dataclass(frozen=True)
class Identity:
    """What the server gave this computer, and what became of it."""

    node_id: str
    token: str = field(repr=False)
    node_ref: str
    #: The computer it was given to.
    machine_id: str
    linked_at: str
    #: The server refused the token. Kept with the id, so that a restart
    #: doesn't try it again.
    revoked: bool = False


def read_identity(document: Any) -> Identity | None:
    """An identity from parsed JSON, or None unless every part of it is sound.

    A key we don't know is left out: a later version's file must not cost the
    computer its link.
    """
    if not isinstance(document, dict):
        return None
    identity = Identity(**{part.name: document.get(part.name) for part in fields(Identity)})
    *texts, revoked = asdict(identity).values()
    sound = (
        all(isinstance(text, str) for text in texts)
        and isinstance(revoked, bool)
        and _NODE_ID.fullmatch(identity.node_id)
        and _TOKEN.fullmatch(identity.token)
        and _MACHINE_ID.fullmatch(identity.machine_id)
    )
    return identity if sound else None


def write_atomically(path: Path, text: str, mode: int = TOKEN_MODE) -> None:
    """Replace ``path`` whole, or raise ``OSError`` and leave it as it was."""
    path.parent.mkdir(parents=True, exist_ok=True)
    temporary = path.with_name(path.name + ".tmp")
    descriptor = os.open(temporary, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, mode)
    with os.fdopen(descriptor, "w", encoding="utf-8") as handle:
        # Whatever the umask, and before there is anything to read. A mounted
        # folder that can't do it is no reason to lose an identity.
        with contextlib.suppress(OSError):
            os.fchmod(descriptor, mode)
        handle.write(text)
        handle.flush()
        os.fsync(handle.fileno())
    os.replace(temporary, path)
    # The rename itself, or a power cut could bring the old file back.
    with contextlib.suppress(OSError):
        folder = os.open(path.parent, os.O_RDONLY)
        try:
            os.fsync(folder)
        finally:
            os.close(folder)


class LinkedState(State):
    """State of a computer that was linked by a code. identity.json holds it all."""

    def __init__(self, path: Path, machine_id: str | None) -> None:
        self._machine_id = machine_id if _MACHINE_ID.fullmatch(machine_id or "") else None
        self._identity: Identity | None = None
        super().__init__(path)

    @property
    def machine_id(self) -> str | None:
        return self._machine_id

    @property
    def identity(self) -> Identity | None:
        """What identity.json holds, whether or not it may be used."""
        return self._identity

    @property
    def other_computer(self) -> bool:
        """Whether there is an identity and it was given to another computer."""
        identity = self._identity
        return identity is not None and identity.machine_id != self._machine_id

    def is_current(self, token: str | None) -> bool:
        return token is not None and token == self._token

    def store_token(self, token: str, *, node_ref: str, config_version: int) -> None:
        raise TypeError("a linked computer gets its token through adopt()")

    def adopt(self, identity: Identity, *, config_version: int) -> None:
        """Become the node the server just made of this computer.

        On disk first and in use after that: a token that was used once can't be
        asked for again. If it can't be saved this raises ``OSError``, and
        whatever was in use before still is.
        """
        with self._lock:
            self._save(identity)
            self._take(identity)
            # All of it was about the node this computer was before.
            self._config_version = config_version
            self._config_stale = False
            self._streaming_allowed = True
            self._claim = None
            self.config_resend.set()

    def reject_token(self, token: str | None = None) -> None:
        """Record that the server refused the token, for good.

        Unlike on a Pi nothing goes on beating: the owner sees on this computer
        that it has to be linked again.
        """
        with self._lock:
            identity = self._identity
            if identity is None or self._token is None:
                return
            if token is not None and not self.is_current(token):
                return
            log.error("the server refused our token; nothing is sent until we are linked again")
            revoked = replace(identity, revoked=True)
            self._take(revoked)
            self.config_resend.clear()
            try:
                self._save(revoked)
            except OSError as exc:
                # A restart tries the token once more and is refused again.
                log.error("cannot write %s: %s", self._token_path, exc)

    # ── the identity on disk ─────────────────────────────────────────

    def _load(self) -> None:
        try:
            document = json.loads(self._token_path.read_text(encoding="utf-8"))
        except FileNotFoundError:
            document = None
        except OSError as exc:
            log.error("cannot read %s: %s; this computer counts as unlinked", self._token_path, exc)
            return
        except ValueError:
            document = {}

        identity = read_identity(document)
        if identity is None and document is not None:
            log.error("%s holds no usable identity; ignoring it", self._token_path)
        self._write_node_id(identity)
        if identity is not None:
            self._take(identity)
        if self._token is not None:
            self.config_resend.set()

    def _take(self, identity: Identity) -> None:
        """Adopt an identity in memory, and its token only if it may be used."""
        ours = identity.machine_id == self._machine_id
        self._identity = identity
        self._node_ref = identity.node_ref
        self._token = identity.token if ours and not identity.revoked else None
        self._token_rejected = identity.revoked

    def _save(self, identity: Identity) -> None:
        write_atomically(self._token_path, json.dumps(asdict(identity)) + "\n")
        self._write_node_id(identity)

    def _write_node_id(self, identity: Identity | None) -> None:
        """Bring node_id in step with identity.json. It is a copy, so failing
        at it is only logged; the next start puts it right."""
        path = self._token_path.with_name(NODE_ID_NAME)
        try:
            if identity is None:
                path.unlink(missing_ok=True)
            else:
                write_atomically(path, f"{identity.node_id}\n", NODE_ID_MODE)
        except OSError as exc:
            log.error("cannot write %s: %s", path, exc)
