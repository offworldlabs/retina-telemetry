"""Wiring, signals, and the five loops.

This is the only module that imports from all three layers, because assembling
them is precisely its job: ``collect`` reads the node, ``wire`` turns that into
payloads, ``comms`` sends them. Nothing here decides anything the other layers
have not already decided — if a rule lives here, it is in the wrong place.

## The loops guard themselves rather than being gated at startup

An earlier design had a supervisor withhold the threads until registration
succeeded. Guarding inside each loop turns out to be both simpler and more
robust: a node that becomes registered an hour later, or has its token revoked
and restored, needs no threads started or stopped, and there is no window where
a state change is missed because the supervisor was between checks.

Each loop is written to be safe when its preconditions do not hold:

    poll        always runs. Its liveness answer is worth having even when
                nothing can be sent, and it costs one local request.
    send        checks may_stream, and drains the slot regardless so a resumed
                node does not flush a stale frame.
    heartbeat   checks may_heartbeat.
    config      waits for the resend event, or notices a local edit.
    status      always runs. A node that can do nothing else must still say so.

## A desktop is the same service with another way in

A Pi is registered under the identity Mender gave it. A desktop has none: its
owner links it with a code, so the ``link`` loop runs in place of
``registration``. Which of the two this is gets decided once, in
``Service.__init__``, and from then on ``Service.linker`` is there only on a
desktop. A linked computer whose token was refused holds no token at all, so
the loops above fall silent by their own rules.

## Nothing here retries

Retry policy is ``comms``'. These loops call into it and take whatever comes
back, which is what keeps the disciplines in one place.
"""

from __future__ import annotations

import contextlib
import logging
import random
import signal
import threading
import time
from collections.abc import Callable
from datetime import UTC, datetime
from typing import Any

import pydantic

from retina_telemetry.collect import claim as claim_reader
from retina_telemetry.collect import consent as consent_reader
from retina_telemetry.collect import contact as contact_reader
from retina_telemetry.collect import identity as identity_reader
from retina_telemetry.collect import node_config as config_reader
from retina_telemetry.collect import wizard as wizard_reader
from retina_telemetry.collect.blah2 import Blah2Client
from retina_telemetry.collect.claim import Nomination
from retina_telemetry.collect.consent import Consent
from retina_telemetry.collect.contact import Contact
from retina_telemetry.collect.desktop import read_ask, read_computer
from retina_telemetry.collect.host import HostReader
from retina_telemetry.collect.identity import DeviceKeyUnavailable, IdentityUnavailable
from retina_telemetry.collect.node_config import ConfigUnavailable, NodeConfigRaw
from retina_telemetry.collect.tracker import TrackerClient, TrackerFrame
from retina_telemetry.comms.client import Client, Kind, Outcome
from retina_telemetry.comms.levels import apply_response
from retina_telemetry.comms.lifecycle import NodeState, Registrar, derive_state, explain
from retina_telemetry.comms.link import Linker, LinkView, refused_setting
from retina_telemetry.comms.reliable import is_fatal_for_config, send_until_delivered
from retina_telemetry.comms.stream import DetectionStream, Slot
from retina_telemetry.errors import Errors
from retina_telemetry.linked import LinkedState
from retina_telemetry.settings import Settings
from retina_telemetry.state import State, with_uptime_fallback
from retina_telemetry.status import StatusWriter
from retina_telemetry.wire.claim import build_claim
from retina_telemetry.wire.config import build_node_config
from retina_telemetry.wire.contact import build_contact
from retina_telemetry.wire.detection import build_detection_frame
from retina_telemetry.wire.heartbeat import build_heartbeat
from retina_telemetry.wire.link import build_link_start, build_linked_registration
from retina_telemetry.wire.models import NodeConfig
from retina_telemetry.wire.registration import IncompletePayload, build_registration
from retina_telemetry.wire.serialise import to_wire
from retina_telemetry.wire.tracks import TrackLedger
from retina_telemetry.wording import (
    SETTINGS_UNREADABLE,
    desktop_detail,
    desktop_trouble,
    setting_refused,
)

log = logging.getLogger("retina_telemetry")

#: How recent an ask for another claim link has to be before we act on it.
#:
#: The ask is an event left in a file we poll, and nothing records that we
#: acted on it anywhere durable. Without a window, every restart of this
#: container would re-read whatever the file last held and mail the owner
#: another link, for ever.
#:
#: Short on purpose. Somebody is looking at a page when they press that button,
#: so an ask this service was not running to see is one they will simply make
#: again; acting on an hour-old press would mail a link nobody is waiting for.
#: The cost of the window is at most one duplicate, from a restart inside it.
CLAIM_ASK_FRESH_FOR_S = 300.0

#: How long the config loop pauses when it was asked for a configuration while
#: this computer holds no token.
UNLINKED_PAUSE_S = 1.0


def _refusal_detail(outcome: Outcome) -> str:
    """A sentence for the status document when registration is refused.

    The two refusals mean opposite things and point at different people, so
    they do not share wording. A ``400`` names a field and cannot clear without
    somebody editing the configuration. A ``403`` is deliberately opaque and is
    the *normal* answer while Mender acceptance propagates, so it has to carry
    that reassurance itself: it is shown from the first refusal, and a newly
    flashed node will show it for a while without anything being wrong.
    """
    if outcome.kind is Kind.INVALID:
        field = (outcome.body or {}).get("detail")
        named = f": {field}" if isinstance(field, str) and field else ""
        return (
            f"the server rejected this node's registration{named}. It names one field at a "
            "time, so there may be more behind this one. Correct it on the Configuration "
            "page; the node keeps trying and will register on its own once the value is "
            "accepted."
        )
    if outcome.kind in (Kind.REFUSED, Kind.RATE_LIMITED):
        return (
            "the server has refused to register this node, without saying why. This is normal "
            "on a newly flashed node and clears on its own once Mender has accepted it, so it "
            "is worth leaving alone for an hour or so. If it persists beyond that, the node is "
            "probably not accepted in Mender, or is waiting on an operator to open the "
            "24-hour window a reflashed board needs."
        )
    return (
        f"cannot reach the server to register: {outcome.describe()}. Nothing is wrong with "
        "this node and it keeps trying; if it persists, check the node's own connectivity "
        "before anything else."
    )


def _invalid_setting(exc: ValueError) -> str | None:
    """The field of the configuration that a payload could not be built with."""
    if isinstance(exc, pydantic.ValidationError) and exc.title == NodeConfig.__name__:
        return str(exc.errors()[0]["loc"][0])
    return None


class Service:
    """Everything, assembled."""

    def __init__(self, settings: Settings | None = None) -> None:
        self.settings = settings or Settings()
        self.stop = threading.Event()

        self.errors = Errors()
        #: What links this computer to its owner. ``None`` on a Pi, and every
        #: difference between the two asks this.
        self.linker: Linker | None = None
        if self.settings.desktop:
            self._start_as_desktop()
        else:
            self.state = State(self.settings.token_path)
            self.client = Client(self.settings.api_url)
        #: Loops that raised and will not come back. Reported in the status
        #: document, because a stopped loop is otherwise indistinguishable
        #: from a node that is simply quiet.
        self._dead_loops: set[str] = set()
        self.status = StatusWriter(self.settings.status_path)
        #: Held from reading the state to replacing the file, so that a loop
        #: that read earlier cannot overwrite a newer document.
        self._status_lock = threading.Lock()
        #: The link and the node id the document says now. Desktop only.
        self._shown_link: tuple[LinkView, str | None] | None = None
        self.slot = Slot()

        self.blah2 = Blah2Client(self.settings.blah2_url)
        self.tracker = TrackerClient(self.settings.tracker_url)
        #: What earlier frames told the server about each track, so a track
        #: that died between two polls is still sent once as deleted. Touched
        #: only by the poll loop.
        self.tracks = TrackLedger()
        self.host = HostReader(disk_path=self.settings.disk_path)

        self.registrar = Registrar(self.client, self.state)
        self.stream = DetectionStream(self.client, self.state, self.slot)

        self._registering = threading.Event()
        # Two separate faults, because they clear on different events: a read
        # error goes away when the file becomes readable, a rejection only when
        # the server accepts a configuration. Sharing one field meant a
        # successful re-read wiped a rejection the operator still had to fix.
        self._config_unreadable: str | None = None
        self._config_rejected: str | None = None
        #: The configuration `_config_rejected` is about and the setting it
        #: names, together because two loops write them and others read them.
        self._rejected: tuple[NodeConfigRaw, str | None] | None = None
        #: The contact document as last accepted by the server, so the next
        #: read can tell whether anything changed. Process-local like `seq`:
        #: nothing but the token is persisted, so a restart re-sends once,
        #: which the endpoint's wholesale replace makes idempotent.
        self._contact_sent: Contact | None = None
        #: The address last offered to the server, and the last ask for another
        #: link that was acted on. Process-local, like everything else here.
        #: A restart re-offers the address once, which is harmless because
        #: offering one the server already holds changes nothing and mails
        #: nothing. The ask is guarded by CLAIM_ASK_FRESH_FOR_S instead,
        #: because re-acting on that one *would* mail somebody.
        self._claim_sent: str | None = None
        self._claim_asked: datetime | None = None
        #: Why the server last refused to register this node. Separate from
        #: `_config_rejected`, which is a PUT answering about a configuration
        #: the node is already registered to send.
        self._registration_refused: str | None = None

    def _start_as_desktop(self) -> None:
        self.computer = computer = read_computer(
            self.settings.machine_id, self.settings.device_type, self.settings.app_version
        )
        self.state = LinkedState(self.settings.identity_path, computer.machine_id)
        self.client = Client(self.settings.api_url, machine_id=computer.machine_id)

        # Without a machine id nothing is ever asked, so there is no body.
        start: dict[str, Any] = {}
        if computer.machine_id is not None:
            try:
                start = build_link_start(
                    machine_id=computer.machine_id,
                    device_type=computer.device_type,
                    app_version=computer.app_version,
                )
            except ValueError:
                # The server refuses the empty body, and that refusal is what
                # the owner sees. Raising here would leave no status document.
                fault = f"DEVICE_TYPE {computer.device_type!r} is not one a desktop can have"
                self.errors.add(f"link: {fault}")
                log.error("%s; this computer cannot be linked", fault)
        self.linker = Linker(
            self.client,
            self.state,
            self.settings.identity_path.with_name("link.json"),
            start_payload=start,
            on_error=self.errors.add,
        )

    # ── node facts, re-read rather than cached ───────────────────────
    #
    # Cheap file reads, and re-reading means an operator fixing a problem takes
    # effect without a restart — which for the consent record is the difference
    # between opting in and having to bounce the container.

    def node_id(self) -> str | None:
        if self.linker is not None:
            identity = self.state.identity
            return identity.node_id if identity else None
        try:
            return identity_reader.read_node_id(self.settings.node_id_path)
        except IdentityUnavailable as exc:
            self.errors.add(f"identity: {exc}")
            return None

    def device_signer(self) -> Callable[[bytes], bytes] | None:
        try:
            return identity_reader.read_device_key(self.settings.device_key_path)
        except DeviceKeyUnavailable as exc:
            self.errors.add(f"device key: {exc}; registering without a signature")
            return None

    def consent(self) -> Consent:
        return consent_reader.read_consent(self.settings.consent_path)

    def setup_complete(self) -> bool:
        return wizard_reader.setup_complete(self.settings.wizard_flag_path)

    def node_config(self) -> NodeConfigRaw | None:
        try:
            config = config_reader.read_config(self.settings.config_path)
        except ConfigUnavailable as exc:
            self._config_unreadable = str(exc)
            self.errors.add(f"config: {exc}")
            return None
        self._config_unreadable = None
        return config

    def current_state(self) -> NodeState:
        if self.linker is not None:
            return self._desktop_state(self.linker.view())
        record = self.consent()
        return derive_state(
            self.state.snapshot(),
            has_identity=self.node_id() is not None,
            # The licence is what the spec says gates streaming; the other two
            # gate registration, and `complete` is what build_registration needs.
            licence_accepted=record.may_stream,
            all_records_present=record.complete,
            setup_complete=self.setup_complete(),
            registering=self._registering.is_set(),
            detections_flowing=self.blah2.last_poll_ok,
            ever_detected=self.blah2.has_produced,
        )

    def _desktop_state(self, link: LinkView, trouble: str | None = None) -> NodeState:
        """``trouble`` is what is in the way of a registration, if anything is.

        retina-gui shows no detail beside ``registering``, which it takes for a
        state that passes by itself.
        """
        record = self.consent()
        state = derive_state(
            self.state.snapshot(),
            # Never a fault here: the id comes from the server, with the link.
            has_identity=True,
            licence_accepted=record.may_stream,
            # Nobody but the owner manages a desktop, so nobody is asked for
            # the third record.
            all_records_present=record.may_stream and record.publication is not None,
            setup_complete=self.setup_complete(),
            registering=link.state == "approved" and trouble is None,
            detections_flowing=self.blah2.last_poll_ok,
            ever_detected=self.blah2.has_produced,
        )
        if state is NodeState.UNREGISTERED and link.state == "link_again":
            # The refused token is gone, so the snapshot cannot say it.
            return NodeState.REVOKED
        return state

    def _settings_fault(self, config: NodeConfigRaw | None) -> str | None:
        if config is None:
            return SETTINGS_UNREADABLE
        # Only while the file still holds what was rejected. A correction is
        # not sent while nothing is linked, and an undone edit never is, so
        # nothing else would take the sentence away.
        rejected = self._rejected if self._config_rejected else None
        if rejected is None or rejected[0] != config:
            return None
        return setting_refused(rejected[1])

    # ── the loops ────────────────────────────────────────────────────

    def poll_loop(self) -> None:
        """Poll blah2, build a frame, publish it. Always runs.

        ``seq`` is taken here rather than at send time on purpose: a gap in it
        should mean a frame existed and did not arrive, which is what the
        server reads it for.
        """
        while not self.stop.is_set():
            poll = self.blah2.poll_detection()
            if poll is not None:
                snapshot = self.state.snapshot()
                if snapshot.config_version is not None:
                    try:
                        frame = build_detection_frame(
                            poll,
                            seq=self.state.next_seq(),
                            boot_id=snapshot.boot_id,
                            config_version=snapshot.config_version,
                            tracker=self._tracker_frame(poll.timestamp_ms),
                            ledger=self.tracks,
                        )
                    except pydantic.ValidationError as exc:
                        # The spec bounds every field, so a value outside them
                        # now fails here rather than at the server. Dropping the
                        # frame is the discipline anyway; letting it escape
                        # would take the poll loop with it.
                        self.errors.add(f"frame rejected before sending: {exc.errors()[0]['msg']}")
                        log.warning("discarding an unsendable frame: %s", exc)
                    else:
                        self.slot.put(to_wire(frame))
            elif self.blah2.last_error:
                self.errors.add(self.blah2.last_error)
            self.stop.wait(self.settings.poll_interval_s)

    def _tracker_frame(self, timestamp_ms: int) -> TrackerFrame | None:
        """The tracker's result for this frame, noting a tracker that failed.

        Asked only once a frame will actually be built: the answer is paired
        to this frame's arrays and means nothing for any other.
        """
        frame = self.tracker.frame(timestamp_ms)
        if self.tracker.last_error:
            self.errors.add(self.tracker.last_error)
        return frame

    def send_loop(self) -> None:
        while not self.stop.is_set():
            if not self.stream.send_pending(timeout=self.settings.poll_interval_s) and (
                error := self.stream.last_error
            ):
                self.errors.add(error)

    def heartbeat_loop(self) -> None:
        # A uniform random phase offset within the interval, so that a fleet
        # restarting together does not settle into one bucket and post
        # simultaneously every minute. Same reasoning as the registration
        # jitter, and the spec asks for it explicitly.
        if self.stop.wait(random.uniform(0, self.settings.heartbeat_interval_s)):
            return
        while not self.stop.is_set():
            if self.state.snapshot().may_heartbeat:
                self._beat()
            self.stop.wait(self.settings.heartbeat_interval_s)

    def config_loop(self) -> None:
        """Push what changed locally: the configuration, the contact details
        and the claim.

        Nothing pushes at us, so a local edit is noticed by re-reading. The
        server asking arrives immediately through the resend event.

        Both documents ride the same tick because both are "noticed by
        re-reading a file retina-gui wrote" and neither has a cadence of its
        own. The configuration can also be asked for; the contact details
        cannot, since nothing on the server requests them and no response marks
        them stale.
        """
        last_sent: NodeConfigRaw | None = None
        contact_token: str | None = None
        while not self.stop.is_set():
            requested = self.state.config_resend.wait(self.settings.config_poll_s)
            if self.stop.is_set():
                return

            # Nothing to send with until registration has happened, and the
            # request would only earn a 401. The resend event stays set, so the
            # first pass after a token arrives sends immediately.
            token = self.state.snapshot().token
            if token is None:
                if requested:
                    # Still set, so without a pause this would spin. A Pi never
                    # gets here: its token does not go away.
                    self.stop.wait(min(self.settings.config_poll_s, UNLINKED_PAUSE_S))
                continue
            if token != contact_token:
                # A computer that was linked again may be another node, which
                # holds none of what the last one was told.
                contact_token = token
                self._contact_sent = None

            # Before the configuration, and deliberately not behind it: a node
            # whose config.yml is unreadable can still say who owns it, and
            # that is exactly the node somebody needs to ring.
            self._send_contact_if_changed()
            if self.linker is None:
                # A desktop has its owner from the moment it is linked.
                self._send_claim_if_needed()

            config = self.node_config()
            if config is None:
                self.state.config_resend.clear()
                continue

            if (requested or config != last_sent) and self._send_config(config):
                last_sent = config

    def status_loop(self) -> None:
        """Always runs. A node that can do nothing else must still say so."""
        while not self.stop.is_set():
            self.write_status()
            if self.linker is None:
                self.stop.wait(self.settings.status_interval_s)
                continue
            # The link loop shows its own changes, but one request can hold it
            # for half a minute, and what it is asking for is worth showing.
            due = time.monotonic() + self.settings.status_interval_s
            while time.monotonic() < due and not self.stop.wait(self.settings.link_poll_s):
                self._show_link()

    def registration_loop(self) -> None:
        """Register once, then stop. Never re-registers.

        A revoked token is deliberately not a reason to come back here: that
        would turn one revocation into a registration storm.
        """
        while not self.stop.is_set():
            if self.state.snapshot().registered:
                return

            payload = self._registration_payload()
            if payload is None:
                # Blocked on something local: the wizard flag, identity, a
                # consent record, or an unreadable config. Not the geometry,
                # which has travelled as null since v1.2.0. Re-checked rather
                # than abandoned, so fixing it takes effect without a restart.
                self.stop.wait(self.settings.config_poll_s)
                continue

            self._registering.set()
            try:
                # The key is read for each attempt and not kept between them.
                outcome = self.registrar.attempt(payload, sign=self.device_signer())
            finally:
                self._registering.clear()

            if outcome.ok:
                self._registration_refused = None
                return
            self.errors.add(outcome.describe())
            # From the first refusal, not after a threshold. `errors[]` already
            # carried this and nothing reads it: retina-gui renders `detail` and
            # ignores the list, so a node refused for days showed its owner a
            # blank line. The 403 wording carries its own "this is normal on a
            # new node" rather than the delay doing that job.
            self._registration_refused = _refusal_detail(outcome)
            if self.stop.wait(self.registrar.delay_before_retry(outcome)):
                return

    def link_loop(self) -> None:
        """What a desktop runs in place of ``registration_loop``.

        It never ends, because a link can: the owner unlinks the computer, or
        links it again.
        """
        assert self.linker is not None
        while not self.stop.is_set():
            self.linker.step(read_ask(self.settings.link_request_path), self._link_registration)
            self._show_link()
            self.stop.wait(self.settings.link_poll_s)

    def _show_link(self) -> None:
        """Write the status document now if the link is not what it says.

        Somebody is looking at a page while a computer is linked. This also
        catches what other loops find out, like a token that was refused.
        """
        assert self.linker is not None
        if (self.linker.view(), self.node_id()) != self._shown_link:
            self.write_status()

    # ── payloads ─────────────────────────────────────────────────────

    def _link_registration(self, device_code: str) -> dict[str, Any] | None:
        """The body that turns an approved link into a node.

        Built from the files on every try, about once a second, so finishing
        the setup or correcting a value takes effect by itself. ``None`` while
        something is missing, for the same reasons as on a Pi; the status
        document names them, so nothing is logged each time.
        """
        machine_id = self.computer.machine_id
        if machine_id is None or not self.setup_complete():
            return None
        config = self.node_config()
        if config is None:
            return None
        try:
            payload = build_linked_registration(
                device_code=device_code,
                machine_id=machine_id,
                device_type=self.computer.device_type,
                consent=self.consent(),
                config=config,
            )
        except IncompletePayload:
            return None
        except ValueError as exc:
            rejected = f"configuration rejected: {exc}"
            if rejected != self._config_rejected:
                self.errors.add(f"registration: {exc}")
                log.warning("cannot build a registration payload: %s", exc)
            self._rejected = (config, _invalid_setting(exc))
            self._config_rejected = rejected
            return None
        self._config_rejected = None
        return payload

    def _registration_payload(self) -> dict[str, Any] | None:
        # Checked before anything is read: until the wizard is finished, the
        # config is the shipped Greenwich/Crystal Palace default, and a payload
        # built from it would tell the server something false that only a
        # later config change would correct — and only for an owner who goes
        # back and finishes. See collect/wizard.py.
        if not self.setup_complete():
            return None
        node_id = self.node_id()
        config = self.node_config()
        if node_id is None or config is None:
            return None
        # No geometry gate. An unsited node registers with six explicit nulls
        # since spec v1.2.0: the server counts it, streams from it and simply
        # places nothing on the map until a position arrives. Holding here was
        # the interim while the wire could not carry a null, and it cost the
        # fleet any sight of a node nobody had configured.
        try:
            return to_wire(
                build_registration(
                    node_id=node_id,
                    board_model=identity_reader.read_board_model(self.settings.device_type_path),
                    consent=self.consent(),
                    config=config,
                )
            )
        except IncompletePayload as exc:
            log.info("cannot register yet: %s", exc)
            return None
        except ValueError as exc:
            # The same widening as _send_config, and it should have been done at
            # both call sites at once. pydantic's ValidationError is a
            # ValueError, so a config that parses but violates the spec's bounds
            # — a latitude past 90, an fc_hz below the minimum — used to escape
            # here and kill the registration loop for the lifetime of the
            # process, with nothing written anywhere to say why.
            self._config_rejected = f"configuration rejected: {exc}"
            self.errors.add(f"registration: {exc}")
            log.warning("cannot build a registration payload: %s", exc)
            return None

    def _beat(self) -> None:
        batch = self.errors.take()

        def payload() -> dict[str, Any] | None:
            # No config_version guard. It was here because the field was
            # required and non-null; v1.1.1 made it nullable precisely so a node
            # that has never held one still beats. Removing the guard is
            # the whole of that fix.
            snapshot = self.state.snapshot()
            host = self.host.read()
            return to_wire(
                build_heartbeat(
                    state=self.current_state().wire,
                    uptime_s=with_uptime_fallback(snapshot, host.host_uptime_s),
                    config_version=snapshot.config_version,
                    boot_id=snapshot.boot_id,
                    host=host,
                    blah2_up=self.blah2.last_poll_ok,
                    adsb_present=self.blah2.last_adsb_present,
                    owl_os=self.settings.owl_os,
                    retina_node=self.settings.retina_node,
                    blah2_image=self.settings.blah2_image,
                    retina_tracker=self.settings.retina_tracker,
                    errors=batch.messages,
                )
            )

        outcome = send_until_delivered(
            self.client,
            "POST",
            "/nodes/heartbeat",
            payload,
            state=self.state,
            stop=self.stop,
            token=self.state.snapshot().token,
            max_attempts=3,
        )
        if outcome is not None and outcome.ok:
            # Only now, and only what this beat carried. The spec is explicit
            # that the list is cleared once a beat is acknowledged.
            batch.commit()

    def _send_claim_if_needed(self) -> None:
        """Offer the address that owns this node, or ask for its link again.

        Two different calls, chosen here rather than by retina-gui, because
        this is the only side that knows where the claim stands and what the
        server does with each. The file it writes says what the owner wants,
        not which request to make. See ``collect/claim.py``.

        **A changed address is offered.** That is ``PUT /nodes/claim``, and it
        is the call that makes the server mail a link. retina-gui stamps an ask
        on every press, so a changed address normally arrives with one, and
        the offer answers it.

        **An unchanged address with a fresh ask is resent.** This is the case
        that needs the second call to exist at all: offering an address the
        node already holds is accepted, changes nothing and mails nothing, so a
        node whose link was declined sits at ``unclaimed`` with the address
        still on file and no ``PUT`` will ever move it.

        **Except on a node that was released, where the ask is an offer.** A
        release from the dashboard clears the address as well as the owner, so
        a resend would have nothing on file to mail. The address has to be
        offered again, but only when the owner asks: they may have released
        the node to give it away, and mailing them a link to take it back
        would be the wrong answer to that.

        Nothing here gates anything. A node nobody claims registers, streams
        and beats exactly as a claimed one does, so every failure below goes to
        ``errors[]`` and never to the status document's ``detail``.
        """
        nomination = claim_reader.read_nomination(self.settings.claim_path)

        if nomination.email is None:
            # Nobody is claiming this node, or the owner cleared the box. There
            # is nothing to send either way: releasing an existing claim is the
            # owner's to do from the dashboard and no endpoint here can do it.
            # Forgetting what we sent means putting the same address back later
            # counts as a change and is offered again.
            self._claim_sent = None
            return

        if nomination.email != self._claim_sent:
            self._offer_claim(nomination)
            return

        if not self._ask_is_new(nomination.send_requested_at):
            return

        held = self.state.snapshot().claim
        if held is not None and held.email is None:
            # The server holds no address, so a resend would mail nothing.
            # A release does this, unlike a declined link, which keeps the
            # address. Recorded either way, like a resend, so that a failed
            # offer is left for the owner to ask again rather than repeated.
            self._offer_claim(nomination)
            self._claim_asked = nomination.send_requested_at
            return

        self._resend_claim(nomination.send_requested_at)

    def _ask_is_new(self, asked: datetime | None) -> bool:
        """Whether this is an ask for another link that we have not acted on.

        Guarded by age as well as by novelty, because acting twice on the same
        ask mails somebody twice. Nothing durable records what we have acted
        on, so without the window every restart would re-send whatever the file
        last held. See CLAIM_ASK_FRESH_FOR_S.
        """
        if asked is None or asked == self._claim_asked:
            return False
        age = (datetime.now(UTC) - asked).total_seconds()
        if age > CLAIM_ASK_FRESH_FOR_S:
            # Adopted without acting, so it is not reconsidered every tick.
            self._claim_asked = asked
            log.info("ignoring a %.0fs-old ask for another claim link", age)
            return False
        return True

    def _offer_claim(self, nomination: Nomination) -> None:
        """``PUT /nodes/claim``, for an address the server has not been told."""
        try:
            payload = to_wire(build_claim(nomination))
        except ValueError as exc:
            # retina-gui checks the same bound at the box, so this means the
            # file was hand-edited. Dropped rather than retried: the next read
            # is identical and would fail identically.
            self.errors.add(f"claim: {exc}")
            log.warning("cannot build a claim payload: %s", exc)
            self._claim_sent = nomination.email
            return

        outcome = send_until_delivered(
            self.client,
            "PUT",
            "/nodes/claim",
            lambda: payload,
            state=self.state,
            stop=self.stop,
            token=self.state.snapshot().token,
            max_attempts=3,
        )
        if outcome is None:
            return

        if outcome.ok or outcome.kind is Kind.CONFLICT:
            # A 409 says the node already has an owner, which is settled rather
            # than something to keep offering; `apply_response` has already
            # adopted the ClaimResponse it carried. Either way the address is
            # now the server's, and any ask stored beside it has been answered
            # by the link this call just sent, so it must not fire a resend.
            self._claim_sent = nomination.email
            self._claim_asked = nomination.send_requested_at
            return

        self.errors.add(f"claim: {outcome.describe()}")
        if outcome.kind is Kind.INVALID:
            # `invalid_claim`. Repeating it cannot help, so it is recorded as
            # sent and a corrected address is what tries again.
            self._claim_sent = nomination.email

    def _resend_claim(self, asked: datetime | None) -> None:
        """``POST /nodes/claim/resend``, for a link that never arrived.

        Sent directly rather than through ``send_until_delivered``, for two
        reasons. The endpoint takes no body, and that wrapper has no way to
        make a request without one; passing an empty object instead would be a
        shape this has never been checked against.

        And the retry belongs to the owner. The spec says this happens "when
        somebody asks for the mail again, and never automatically", so a
        failure is reported and left: the person who pressed the button is
        looking at the page and can press it again, which is a better retry
        than one that might mail them while they are not.
        """
        outcome = self.client.request(
            "POST", "/nodes/claim/resend", None, token=self.state.snapshot().token
        )
        # Not called for us, unlike the wrapper above, and it is what adopts
        # the ClaimResponse this answers with.
        apply_response(outcome, self.state)

        # Recorded either way. A failed ask that stayed unrecorded would be
        # retried on every tick from here on, mailing the owner once it began
        # working.
        self._claim_asked = asked
        if not outcome.ok:
            self.errors.add(f"claim resend: {outcome.describe()}")

    def _send_contact_if_changed(self) -> None:
        """``PUT /nodes/contact``, on local change and never otherwise.

        Nothing on the server asks for this and no response marks it stale, so
        a change in the file is the only thing that sends it. The document is
        compared whole, the same way ``NodeConfigRaw`` is.

        **A node with nothing to report never calls the endpoint.** The spec
        says so, and it matters: an empty document is a valid payload that
        *clears* whatever the server holds, which is right for an owner who
        deleted their details and wrong for one who never gave any. Those are
        told apart by whether we have sent anything this process.

        Failures are recorded in ``errors[]`` and nowhere else. A rejected or
        undelivered contact document breaks nothing: the node registers,
        streams and heartbeats exactly as before, and the only loss is a way to
        ring the owner. That does not belong in the status document's `detail`,
        which is reserved for the things stopping a node working.
        """
        contact = contact_reader.read_contact(self.settings.contact_path)
        if contact == self._contact_sent:
            return
        if contact.is_empty and self._contact_sent is None:
            # Never sent one and there is nothing to send. Sending an empty
            # document here would be the node volunteering to clear a record it
            # has never written.
            return

        try:
            payload = to_wire(build_contact(contact))
        except ValueError as exc:
            # retina-gui checks the same caps at the box, so a value past them
            # means the file was hand-edited. Dropped rather than retried: the
            # next read is identical and would fail identically.
            self.errors.add(f"contact: {exc}")
            log.warning("cannot build a contact payload: %s", exc)
            self._contact_sent = contact
            return

        outcome = send_until_delivered(
            self.client,
            "PUT",
            "/nodes/contact",
            lambda: payload,
            state=self.state,
            stop=self.stop,
            token=self.state.snapshot().token,
            max_attempts=3,
        )
        if outcome is None:
            return
        if outcome.ok:
            self._contact_sent = contact
            return

        self.errors.add(f"contact: {outcome.describe()}")
        if outcome.kind is Kind.INVALID:
            # The server refused the document itself, so repeating it cannot
            # help. Recorded as sent so the loop stops offering it every tick;
            # editing the file produces a different document and tries again.
            self._contact_sent = contact

    def _send_config(self, config: NodeConfigRaw) -> bool:
        try:
            payload = to_wire(build_node_config(config))
        except ValueError as exc:
            # Wider than the IncompleteConfig it replaces, and deliberately so.
            # pydantic's ValidationError is a ValueError, so this now also
            # catches a config that violates the spec's own bounds — a latitude
            # past 90, an fc_hz below the minimum. Those could previously kill
            # this loop, and a node that cannot report its configuration is
            # exactly the node worth hearing from.
            self._rejected = (config, _invalid_setting(exc))
            self._config_rejected = str(exc)
            self.errors.add(f"config: {exc}")
            self.state.config_resend.clear()
            return False

        token = self.state.snapshot().token
        outcome = send_until_delivered(
            self.client,
            "PUT",
            "/nodes/config",
            lambda: payload,
            state=self.state,
            stop=self.stop,
            token=token,
        )
        if outcome is None:
            return False

        if outcome.ok:
            version = (outcome.body or {}).get("config_version")
            if isinstance(version, int):
                self.state.config_resent(version, token)
            self._config_rejected = None
            return True

        if is_fatal_for_config(outcome):
            # The node cannot stream at all until somebody edits the
            # configuration, so this has to reach the status document rather
            # than be retried into silence.
            self._rejected = (config, refused_setting(outcome))
            self._config_rejected = f"the server rejected this configuration: {outcome.describe()}"
            self.errors.add(self._config_rejected)
            self.state.config_resend.clear()
        return False

    def write_status(self) -> None:
        with self._status_lock:
            if self.linker is None:
                self._write_status()
            else:
                self._write_desktop_status(self.linker.view())

    def _write_desktop_status(self, link: LinkView) -> None:
        config = self.node_config()
        trouble = desktop_trouble(
            link,
            part_stopped=bool(self._dead_loops),
            settings_fault=self._settings_fault(config),
        )
        state = self._desktop_state(link, trouble)
        node_id = self.node_id()
        self.status.write(
            state=str(state),
            snapshot=self.state.snapshot(),
            node_id=node_id,
            detail=trouble
            or desktop_detail(state, link, located=config is None or config.is_located),
            errors=self.errors.snapshot(),
            link=link.block(),
        )
        self._shown_link = (link, node_id)

    def _write_status(self) -> None:
        state = self.current_state()
        self.status.write(
            state=str(state),
            snapshot=self.state.snapshot(),
            node_id=self.node_id(),
            detail=self._dead_loop_detail()
            or self._config_rejected
            or self._config_unreadable
            # Above the unsited line, because a node the server will not accept
            # has a more urgent thing to say than one it would accept but
            # cannot place.
            or self._registration_refused
            or self._unsited_detail()
            or explain(state),
            errors=self.errors.snapshot(),
        )

    def _unsited_detail(self) -> str | None:
        """A node with no geometry is not broken, it just has not been sited.

        Reported through `detail` rather than as a NodeState because it does
        not change what the node is doing: everything else about it is normal,
        and since v1.2.0 that includes registering and streaming.

        Kept after the registration gate went, and worth keeping. An unsited
        node now looks entirely healthy from here: registered, streaming,
        heartbeating, while contributing nothing to the map. This sentence
        is the only thing that tells an operator why.
        """
        config = self.node_config()
        if config is None or config.is_located:
            return None
        return (
            "no receiver or transmitter position is configured. This node registers and "
            "streams normally, but nothing it detects can be placed until it knows where "
            "it is. Choose a tower in retina-gui."
        )

    def _dead_loop_detail(self) -> str | None:
        """Takes precedence over every other detail. A stopped loop means the
        node is not doing what the rest of the document claims it is."""
        if not self._dead_loops:
            return None
        return (
            f"internal fault: the {', '.join(sorted(self._dead_loops))} "
            f"loop{'s have' if len(self._dead_loops) > 1 else ' has'} stopped. "
            "Restart the container; this will not recover on its own."
        )

    # ── lifecycle ────────────────────────────────────────────────────

    def _supervised(self, name: str, loop: Callable[[], None]) -> Callable[[], None]:
        """Wrap a loop so an unexpected exception is loud rather than fatal.

        Every loop already guards the failures it expects. This is for the ones
        nobody thought of, and it exists because the alternative is silence: a
        daemon thread that raises writes nothing to ``errors[]``, nothing to the
        status document, and leaves the process alive with one fewer loop. A
        node that has stopped heartbeating looks exactly like a node that has
        lost power.

        Two real cases got here. A ``rx_lat`` outside the spec's bounds raised
        ``ValidationError`` out of the registration payload builder, and one
        fault longer than 508 characters seen twice rendered to 517 and failed
        ``HeartbeatRequest``'s ``maxLength``. Both killed their loop for the
        lifetime of the process; both are fixed at source, and this is what
        makes the next one visible instead.

        Restarting the loop is deliberately not attempted. A thread that died on
        a deterministic input would spin, and the useful outcome is that a human
        sees which loop stopped and why.
        """

        def supervised() -> None:
            try:
                loop()
            except BaseException as exc:  # noqa: BLE001 - the point is to catch everything
                self._dead_loops.add(name)
                self.errors.add(f"{name} loop stopped: {type(exc).__name__}: {exc}")
                log.exception("%s loop stopped and will not restart", name)
                # Written immediately rather than waiting for the status loop,
                # which may itself be the loop that died.
                with contextlib.suppress(Exception):
                    self.write_status()

        return supervised

    def run(self) -> int:
        log.info("starting; api=%s blah2=%s", self.settings.api_url, self.settings.blah2_url)
        self.write_status()

        way_in = (
            ("registration", self.registration_loop)
            if self.linker is None
            else ("link", self.link_loop)
        )
        threads = [
            threading.Thread(target=self._supervised(name, loop), name=name, daemon=True)
            for name, loop in (
                ("poll", self.poll_loop),
                ("send", self.send_loop),
                ("heartbeat", self.heartbeat_loop),
                ("config", self.config_loop),
                ("status", self.status_loop),
                way_in,
            )
        ]
        for thread in threads:
            thread.start()

        self.stop.wait()
        log.info("stopping")

        for thread in threads:
            thread.join(timeout=5)
        self.blah2.close()
        self.tracker.close()
        self.write_status()
        return 0

    def shutdown(self, *_: Any) -> None:
        self.stop.set()


def main() -> int:
    settings = Settings()
    logging.basicConfig(
        level=settings.log_level,
        format="%(asctime)s %(levelname)-7s %(name)s: %(message)s",
    )

    service = Service(settings)
    for received in (signal.SIGTERM, signal.SIGINT):
        signal.signal(received, service.shutdown)
    return service.run()


if __name__ == "__main__":
    raise SystemExit(main())
