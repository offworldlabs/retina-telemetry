"""What a response means, applied once for every endpoint.

Every response carries derived state, restated in full each time. Anything the
server needs to tell the node is a **level rather than an edge** — repeated
until the node notices — so there is no need to catch a particular response and
no harm in reading the same value twice.

That is why this is one function rather than four handlers. `config_stale`
arrives identically on a detection ack and a heartbeat response, and a node
that ignored it on one of them would be relying on the other to repeat it.

Two rules here are worth more than the rest of the module:

**A 401 is not a reason to re-register.** Revocation is a `401` rather than a
control field precisely because it has to work whether or not the node is
cooperating, and a node that answers it by registering again turns one
deliberate revocation into a registration storm. The token is kept, the stream
stops, the heartbeat continues so the failure stays visible.

**A 409 is not a reason to retry the frame.** It says the server does not
recognise our `config_version`, so the same request would fail identically
until a configuration resend has happened.

**Except on the claim paths, where a 409 means something else entirely.** There
it says the node already has an owner, which has nothing to do with our
configuration, and it is the one refusal in the contract that carries a
`ClaimResponse` rather than an `Error`. The node reconciles from the body
instead of correcting and retrying. That is why `Outcome` carries the path it
answered: a status code alone cannot tell these two apart, and answering the
second with a configuration resend would put a `PUT /nodes/config` on the wire
every time somebody offered an address for a node that already has an owner.
"""

from __future__ import annotations

import logging
from datetime import datetime
from typing import Any

from retina_telemetry.comms.client import Kind, Outcome
from retina_telemetry.state import Claim, State

log = logging.getLogger(__name__)

#: How far the node clock may drift from the server's before it is worth
#: saying so. Detection timestamps are node-clock and a Pi 5 has no
#: battery-backed RTC, so a freshly flashed board can be badly wrong until NTP
#: settles — but a second or two of ordinary skew is not news.
CLOCK_WARN_S = 5.0

#: Matches every claim endpoint: ``PUT``/``GET /nodes/claim`` and
#: ``POST /nodes/claim/resend``.
CLAIM_PATH = "/nodes/claim"


def apply_response(outcome: Outcome, state: State, token: str | None = None) -> None:
    """Adopt everything a response implies, whatever endpoint produced it.

    Safe to call for any outcome, including failures — a body that carries no
    levels simply applies none.

    ``token`` is the one the request carried, so that an answer to an earlier
    one can't be taken for news about the present one.
    """
    if outcome.kind is Kind.UNAUTHORIZED:
        # Never re-register. See the module docstring.
        state.reject_token(token)
        return

    if CLAIM_PATH in outcome.path:
        _apply_claim_answer(outcome, state)
        return

    if outcome.kind is Kind.CONFLICT:
        state.request_config_resend(token)
        return

    body = outcome.body or {}
    server_time = _server_time(body.get("server_time"))

    state.apply_levels(
        config_version=_int_or_none(body.get("config_version")),
        config_stale=_bool_or_none(body.get("config_stale")),
        streaming_allowed=_bool_or_none(body.get("streaming_allowed")),
        node_ref=_str_or_none(body.get("node_ref")),
        server_time=server_time,
        claim=_claim(body),
        token=token,
    )

    if server_time is not None:
        _warn_on_clock_offset(state)


def _apply_claim_answer(outcome: Outcome, state: State) -> None:
    """Adopt what a claim endpoint answered, whatever its status.

    These paths speak ``ClaimResponse``, which names the three fields without
    the ``claim_`` prefix the heartbeat and contact responses use, and they
    speak it on a refusal too: the 409 for a node that already has an owner is
    the one refusal in the contract that does not wear ``Error``. It carries
    the address that won precisely so the node can reconcile without a second
    call, so it is adopted exactly as a 200 would be.

    Nothing here ever asks for a configuration resend. A 409 on this path says
    nothing whatever about our ``config_version``.

    A refusal that does carry ``Error`` (``invalid_claim``, a 429, a 5xx) has
    no ``state``, so it applies nothing and leaves the last known claim alone.
    """
    claim = _claim_response(outcome.body or {})
    if claim is not None:
        state.apply_levels(claim=claim)


def _claim_response(body: dict[str, Any]) -> Claim | None:
    """A ``ClaimResponse`` body, gated on ``state`` for the reasons in :func:`_claim`."""
    state = body.get("state")
    if not isinstance(state, str) or not state:
        return None

    return Claim(
        state=state,
        email=_str_or_none(body.get("email")),
        undeliverable=body.get("undeliverable") is True,
    )


def _claim(body: dict[str, Any]) -> Claim | None:
    """The claim block, if this response carried one.

    Read as a unit, and gated on ``claim_state`` alone, because that is the
    field whose presence says the block is there at all: it is required and
    non-nullable everywhere it appears, while ``claim_email`` is required and
    *nullable*, so its ``null`` is a value (nobody has offered an address)
    rather than an absence.

    Reading the three independently would confuse those two cases in the
    direction that loses information. A detection ack carries none of them, so
    an absent ``claim_email`` would look exactly like a cleared one and the
    ack would wipe an address the heartbeat reported a second earlier.

    An unrecognised ``claim_state`` is passed through rather than rejected.
    This is a display value, and a server that grows a fourth one should show
    up in the status document as itself rather than vanish.
    """
    state = body.get("claim_state")
    if not isinstance(state, str) or not state:
        return None

    return Claim(
        state=state,
        email=_str_or_none(body.get("claim_email")),
        undeliverable=body.get("claim_undeliverable") is True,
    )


def _warn_on_clock_offset(state: State) -> None:
    offset = state.snapshot().clock_offset_s
    if offset is not None and abs(offset) > CLOCK_WARN_S:
        log.warning(
            "node clock is %.1f s %s the server; detection timestamps are node-clock",
            abs(offset),
            "ahead of" if offset > 0 else "behind",
        )


def _server_time(raw: Any) -> datetime | None:
    """Parse RFC 3339, tolerating the ``Z`` suffix Python did not accept before 3.11."""
    if not isinstance(raw, str) or not raw:
        return None
    try:
        return datetime.fromisoformat(raw.replace("Z", "+00:00"))
    except ValueError:
        log.warning("ignoring unparseable server_time: %r", raw)
        return None


def _int_or_none(value: Any) -> int | None:
    return value if isinstance(value, int) and not isinstance(value, bool) else None


def _bool_or_none(value: Any) -> bool | None:
    """``None`` where the field was absent, which is not the same as false."""
    return value if isinstance(value, bool) else None


def _str_or_none(value: Any) -> str | None:
    return value if isinstance(value, str) and value else None
