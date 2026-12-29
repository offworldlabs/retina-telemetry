"""Linking a computer to its owner by a code, after RFC 8628.

A desktop has nobody to vouch for it the way Mender vouches for a Pi, so its
owner does. The server gives us a short code to show and a long one to keep.
The owner confirms the short one on the website while we ask every few seconds
whether they have, and with the long one we then register.

:class:`Linker` holds one request at a time and is stepped about once a second
by one thread. A step makes at most one request and never sleeps, so a new ask
from the owner is noticed at once whatever we were waiting for.

**What the owner asked is written down before the server hears of it**, and so
is the long code as soon as there is one. A restart then goes on with the code
that is on somebody's screen, and never repeats an ask that was answered.

Neither the long code nor the token is ever logged or reported. A server's
answer may quote what it was sent, so of a refusal only its short name is used.
"""

from __future__ import annotations

import json
import logging
import re
import time
from collections.abc import Callable
from dataclasses import asdict, dataclass, field, replace
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any

from retina_telemetry.comms.client import REGISTER_TIMEOUT_S, Backoff, Client, Kind, Outcome
from retina_telemetry.linked import LinkedState, read_identity, write_atomically

log = logging.getLogger(__name__)

LINK_PATH = "/nodes/link"
POLL_PATH = "/nodes/link/poll"
REGISTER_PATH = "/nodes/link/register"

#: Somebody is watching a page while this runs, so far shorter than a
#: registration's waits on a Pi.
BACKOFF_BASE_S = 2.0
BACKOFF_MAX_S = 30.0

#: How often to ask again for a place in an account that is full. The owner makes
#: one on the website, and nothing tells us when.
FULL_ACCOUNT_RETRY_S = 300.0

#: RFC 8628: what to assume when the server names no interval, and how much
#: longer to wait after a ``slow_down`` that doesn't say.
DEFAULT_INTERVAL_S = 5
SLOW_DOWN_S = 5

_STATES = {"starting", "waiting", "approved", "denied", "expired", "refused", "unavailable"}
_REASONS = {"desktop_limit", "config", "server_off"}
#: A refusal's name, or the name of the field it is about. Never a sentence.
_NAME = re.compile(r"[A-Za-z0-9_.]{1,64}")


@dataclass(frozen=True)
class LinkView:
    """Where the linking stands, for the status document and its wording."""

    state: str
    user_code: str | None = None
    verification_uri: str | None = None
    verification_uri_complete: str | None = None
    expires_at: str | None = None
    asked_at: str | None = None
    offline: bool = False
    reason: str | None = None
    #: Not for the document: the setting the server named, or why the identity
    #: could not be saved.
    note: str | None = None

    def block(self) -> dict[str, Any]:
        """The ``link`` object of status.json."""
        document = asdict(self)
        del document["note"]
        return document


@dataclass(frozen=True)
class _Record:
    """One request, as link.json holds it. Replaced whole, never changed, so
    another thread always reads one that is consistent."""

    machine_id: str | None = None
    #: The last ask handled, which outlives the request it started.
    asked_at: str | None = None
    state: str | None = None
    reason: str | None = None
    note: str | None = None
    device_code: str | None = field(default=None, repr=False)
    user_code: str | None = None
    verification_uri: str | None = None
    verification_uri_complete: str | None = None
    expires_at: str | None = None
    interval: int = DEFAULT_INTERVAL_S
    #: When the code runs out by our own clock. Means nothing after a restart,
    #: so it isn't saved.
    deadline: float | None = None


class Linker:
    """Owns the three requests under ``/nodes/link``.

    Args:
        path: link.json, beside the identity.
        start_payload: the body that asks for a code, already built.
        on_error: gets a line about every failure, for ``errors[]``.
    """

    def __init__(
        self,
        client: Client,
        state: LinkedState,
        path: Path,
        *,
        start_payload: dict[str, Any],
        on_error: Callable[[str], None],
        clock: Callable[[], float] = time.monotonic,
    ) -> None:
        self._client = client
        self._state = state
        self._path = path
        self._start_payload = start_payload
        self._on_error = on_error
        self._clock = clock
        self._backoff = Backoff(base_s=BACKOFF_BASE_S, maximum_s=BACKOFF_MAX_S)
        #: No request before this moment, and none before the second one
        #: either, which the server named itself: a new ask resets only the
        #: first.
        self._due = self._held = clock()
        #: The registration the server refused. Not sent again unchanged.
        self._refused: dict[str, Any] | None = None

        self._record = _Record(machine_id=state.machine_id)
        self._load()
        if self._record.state == "waiting":
            self._due += self._record.interval

    # ── from any thread ──────────────────────────────────────────────

    def view(self) -> LinkView:
        # The record before the identity: a registration writes them the other
        # way round, so this can't catch the moment between the two.
        record, offline = self._record, self._client.offline

        def seen(state: str, **shown: Any) -> LinkView:
            return LinkView(state=state, asked_at=record.asked_at, offline=offline, **shown)

        if self._state.machine_id is None:
            return seen("unavailable", reason="no_machine_id")
        if self._state.snapshot().registered:
            return seen("linked")
        if record.state == "waiting":
            if record.deadline is not None and self._clock() >= record.deadline:
                return seen("expired")
            return seen(
                "waiting",
                user_code=record.user_code,
                verification_uri=record.verification_uri,
                verification_uri_complete=record.verification_uri_complete,
                expires_at=record.expires_at,
            )
        if record.state is not None:
            return seen(record.state, reason=record.reason, note=record.note)
        if self._state.other_computer:
            return seen("other_computer")
        identity = self._state.identity
        return seen("link_again" if identity is not None and identity.revoked else "unlinked")

    # ── from the one thread that links ───────────────────────────────

    def step(self, ask: str | None, registration: Callable[[str], dict[str, Any] | None]) -> None:
        """Do what is due now, if anything: at most one request.

        Args:
            ask: when the owner last asked for a code, in retina-gui's own
                words. Compared as text, because clocks jump.
            registration: builds the body to register with from the long code,
                or None while something on this computer is missing.
        """
        if self._state.machine_id is None:
            return
        linked = self._state.snapshot().registered
        if ask is not None and ask != self._record.asked_at:
            if linked or self._record.state == "approved":
                self._keep(replace(self._record, asked_at=ask))
            else:
                self._keep(self._blank(asked_at=ask, state="starting"))
                self._due = self._clock()
                self._backoff.reset()
        if linked or self._clock() < max(self._due, self._held):
            return

        record = self._record
        if record.state == "starting":
            self._start()
        elif record.state == "waiting":
            self._poll({"device_code": record.device_code})
        elif record.device_code is not None:  # approved, or refused for now
            body = registration(record.device_code)
            if body is not None and body != self._refused:
                self._register(body)

    def _start(self) -> None:
        outcome = self._client.post(LINK_PATH, self._start_payload)
        body = outcome.body or {}
        if outcome.ok:
            texts = {
                name: body.get(name)
                for name in (
                    "device_code",
                    "user_code",
                    "verification_uri",
                    "verification_uri_complete",
                )
            }
            lasts = _seconds(body.get("expires_in"))
            if lasts is None or not all(isinstance(text, str) and text for text in texts.values()):
                self._retry(outcome)
                return
            interval = _seconds(body.get("interval")) or DEFAULT_INTERVAL_S
            now = self._clock()
            self._keep(
                self._blank(
                    state="waiting",
                    **texts,
                    # By this computer's clock, which the page counting down
                    # runs on as well.
                    expires_at=_utc(datetime.now(UTC) + timedelta(seconds=lasts)),
                    interval=interval,
                    deadline=now + lasts,
                )
            )
            self._due = now + interval
            self._backoff.reset()
        elif outcome.status == 404:
            self._end(outcome, "unavailable", "server_off")
        elif _unanswered(outcome):
            self._retry(outcome)
        else:
            self._end(outcome, "refused", "config")

    def _poll(self, body: dict[str, Any]) -> None:
        outcome = self._client.post(POLL_PATH, body)
        record = self._record
        if outcome.ok:
            answer = outcome.body or {}
            status = answer.get("status")
            if status in ("denied", "expired"):
                self._keep(self._blank(state=status))
                return
            self._backoff.reset()
            if status == "approved":
                self._keep(replace(record, state="approved", deadline=None))
                self._due = self._clock()
                return
            interval = _seconds(answer.get("interval")) or record.interval
            if status == "slow_down" and interval <= record.interval:
                interval = record.interval + SLOW_DOWN_S
            self._keep(replace(record, interval=interval))
            self._due = self._clock() + interval
        elif outcome.status == 404:
            self._end(outcome, "unavailable", "server_off")
        elif _unanswered(outcome):
            # Kept past its time as well: the owner may have said yes just
            # before the network went.
            self._retry(outcome, at_least=record.interval)
        else:
            self._end(outcome, "expired")

    def _register(self, body: dict[str, Any]) -> None:
        full = self._record.reason == "desktop_limit"
        if self._record.reason == "config":  # and the configuration has changed since
            self._refused = None
            self._keep(replace(self._record, state="approved", reason=None, note=None))
        outcome = self._client.post(REGISTER_PATH, body, timeout_s=REGISTER_TIMEOUT_S)
        answer = outcome.body or {}
        error = answer.get("error")
        if outcome.ok:
            self._adopt(outcome, answer)
        elif outcome.status == 404:
            self._end(outcome, "unavailable", "server_off")
        elif outcome.status == 403 and error == "link_invalid":
            self._end(outcome, "expired")
        elif outcome.status == 403 and error == "desktop_limit":
            # Kept: the approval is still good, and the same code works once
            # the owner has unlinked another desktop.
            self._report(outcome)
            self._keep(replace(self._record, state="refused", reason="desktop_limit", note=None))
            self._due = self._clock() + FULL_ACCOUNT_RETRY_S
        elif outcome.status == 403 or _unanswered(outcome):
            # The answer may be all that was lost. The same code gets the same
            # node again, and a new token in place of the one we never saw.
            self._retry(outcome, at_least=FULL_ACCOUNT_RETRY_S if full else 0.0)
        else:
            # Kept as well: a corrected configuration goes out without asking
            # the owner again.
            self._report(outcome)
            self._refused = body
            named = refused_setting(outcome)
            self._keep(replace(self._record, state="refused", reason="config", note=named))

    def _adopt(self, outcome: Outcome, answer: dict[str, Any]) -> None:
        node_ref = answer.get("node_ref")
        identity = read_identity(
            {
                "node_id": answer.get("node_id"),
                "token": answer.get("token"),
                "node_ref": node_ref if isinstance(node_ref, str) else "",
                "machine_id": self._state.machine_id,
                "linked_at": _utc(datetime.now(UTC)),
                "revoked": False,
            }
        )
        version = answer.get("config_version")
        if identity is None or not isinstance(version, int) or isinstance(version, bool):
            self._retry(outcome)
            return
        try:
            self._state.adopt(identity, config_version=version)
        except OSError as exc:
            # Not used at all, so the same code gets another one later.
            why = exc.strerror or type(exc).__name__
            log.error("linked, but the identity could not be saved: %s", why)
            self._on_error(f"linked, but the identity could not be saved: {why}")
            self._keep(replace(self._record, state="approved", reason=None, note=why))
            self._due = self._clock() + self._backoff.next_delay()
            return
        log.info("linked as %s; config_version=%s", identity.node_id, version)
        self._keep(self._blank())
        self._backoff.reset()

    # ── waiting, and giving up ───────────────────────────────────────

    def _retry(self, outcome: Outcome, *, at_least: float = 0.0) -> None:
        """Leave the request as it is and try again later."""
        self._report(outcome)
        now = self._clock()
        self._due = now + max(self._backoff.next_delay(), at_least)
        if outcome.retry_after_s:
            self._due = now + at_least
            self._held = now + outcome.retry_after_s

    def _end(self, outcome: Outcome, state: str, reason: str | None = None) -> None:
        """Drop the request. Only a new ask starts another."""
        self._report(outcome)
        self._keep(self._blank(state=state, reason=reason))

    def _report(self, outcome: Outcome) -> None:
        if outcome.kind is Kind.UNREACHABLE:
            line = outcome.describe()
        else:
            error = _name((outcome.body or {}).get("error")) or "no usable answer"
            line = f"POST {outcome.path} → {outcome.status}: {error}"
        log.warning("linking: %s", line)
        self._on_error(line)

    # ── link.json ────────────────────────────────────────────────────

    def _blank(self, **values: Any) -> _Record:
        """A record with no request in it, but for ``values``."""
        kept = {"machine_id": self._state.machine_id, "asked_at": self._record.asked_at}
        return _Record(**(kept | values))

    def _keep(self, record: _Record) -> None:
        if record == self._record:
            return
        self._record = record
        document = asdict(record)
        del document["deadline"]
        try:
            write_atomically(self._path, json.dumps(document) + "\n")
        except OSError as exc:
            # Goes on from memory. A restart asks the server for a new code.
            log.error("cannot write %s: %s", self._path, exc)
            self._on_error(f"cannot save the link request: {exc.strerror}")

    def _load(self) -> None:
        try:
            saved = _read(json.loads(self._path.read_text(encoding="utf-8")))
        except FileNotFoundError:
            return
        except (OSError, ValueError, TypeError) as exc:
            log.error("cannot use %s: %s; forgetting it", self._path, type(exc).__name__)
            return

        self._record = saved
        if self._state.machine_id is None:
            return  # nothing is sent, so nothing in it needs deciding
        if saved.machine_id != self._state.machine_id or self._state.snapshot().registered:
            # Another computer's request, or one that already became this
            # node. Dropped on disk as well, so that it can't come back once
            # the token is refused.
            self._keep(self._blank())


def _read(document: Any) -> _Record:
    """The record in link.json. Raises ``ValueError`` or ``TypeError`` for a
    file that isn't one of ours."""
    record = _Record(**document)
    texts = {k: v for k, v in asdict(record).items() if k not in ("interval", "deadline")}
    if not all(text is None or isinstance(text, str) for text in texts.values()):
        raise ValueError("not text")
    if record.state is not None and record.state not in _STATES:
        raise ValueError("unknown state")
    if record.reason is not None and record.reason not in _REASONS:
        raise ValueError("unknown reason")
    if record.state in ("waiting", "approved") and not record.device_code:
        raise ValueError("no code")
    if _seconds(record.interval) is None or record.deadline is not None:
        raise ValueError("bad interval")
    return record


def refused_setting(outcome: Outcome) -> str | None:
    """The field of the configuration that a refusal names, if it names one."""
    answer = outcome.body or {}
    return _name(answer.get("detail")) if answer.get("error") == "invalid_config" else None


def _unanswered(outcome: Outcome) -> bool:
    """Whether the server hasn't said yes or no, so that asking again may help."""
    return outcome.kind in (Kind.UNREACHABLE, Kind.SERVER_ERROR, Kind.RATE_LIMITED)


def _seconds(value: Any) -> int | None:
    """A sane positive number of seconds, or None."""
    if not isinstance(value, int) or isinstance(value, bool):
        return None
    return value if 0 < value <= 10_000_000 else None


def _name(value: Any) -> str | None:
    return value if isinstance(value, str) and _NAME.fullmatch(value) else None


def _utc(moment: datetime) -> str:
    return moment.strftime("%Y-%m-%dT%H:%M:%SZ")
