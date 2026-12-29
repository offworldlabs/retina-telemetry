"""Linking a computer by a code, against the mock over real HTTP.

The server and the computer share one clock, wound by hand.
"""

import json
import stat
import threading

import pytest

from retina_telemetry.comms.client import Client, Kind
from retina_telemetry.comms.levels import apply_response
from retina_telemetry.comms.link import Linker
from retina_telemetry.comms.reliable import send_until_delivered
from retina_telemetry.linked import LinkedState
from tests.comms.conftest import CONFIG, REGISTRATION
from tests.test_mock_server import Clock
from tools.mock_server import MockServer

MACHINE = "5e" * 32
AGREEMENTS = {name: REGISTRATION["agreements"][name] for name in ("licence", "publication")}


class Computer:
    """One data folder, and the service that works in it."""

    def __init__(self, folder, server, clock):
        self.folder, self.server, self.clock = folder, server, clock
        self.config = CONFIG
        self.errors = []
        self.restart()

    def restart(self, machine=MACHINE):
        self.state = LinkedState(self.folder / "identity.json", machine)
        self.client = Client(self.server.url, machine_id=machine)
        self.linker = Linker(
            self.client,
            self.state,
            self.folder / "link.json",
            start_payload={"machine_id": machine, "device_type": "desktop-linux-amd64"},
            on_error=self.errors.append,
            clock=self.clock,
        )

    def registration(self, device_code):
        return {
            "device_code": device_code,
            "machine_id": MACHINE,
            "board_model": "desktop-linux-amd64",
            "agreements": AGREEMENTS,
            "config": self.config,
        }

    def step(self, ask="first", after=0):
        self.clock.advance(after)
        self.linker.step(ask, self.registration)
        return self.linker.view()

    def approve(self, ask="first"):
        """Up to the approval. The next step registers."""
        assert self.step(ask).state == "waiting"
        self.server.answer_link("approved")
        assert self.step(ask, after=5).state == "approved"

    def saved(self):
        return json.loads((self.folder / "identity.json").read_text())


@pytest.fixture
def clock():
    return Clock()


@pytest.fixture
def server(clock):
    with MockServer(clock=clock) as running:
        running.linking = True
        yield running


@pytest.fixture
def computer(tmp_path, server, clock):
    return Computer(tmp_path, server, clock)


def test_a_denied_request_is_over_until_the_owner_asks_again(computer, server):
    first = computer.step("first")
    server.answer_link("denied")
    assert computer.step("first", after=5).state == "denied"

    computer.step("first", after=60)
    computer.restart()
    assert computer.step("first", after=60).state == "denied"
    assert len(server.received("link")) == 1

    second = computer.step("second")
    assert second.state == "waiting"
    assert second.user_code != first.user_code


def test_a_code_that_ran_out_is_replaced_by_a_new_ask(computer, server):
    server.link_expires_in = 60
    first = computer.step("first")

    ended = computer.step("first", after=60)
    assert (ended.state, ended.user_code) == ("expired", None)
    computer.step("first", after=60)
    assert len(server.received("link_poll")) == 1

    second = computer.step("second")
    assert second.state == "waiting"
    assert second.user_code != first.user_code


def test_slow_down_lengthens_the_interval_for_good(computer, server):
    computer.step()
    next(iter(server.state.links.values())).interval = 8

    computer.step(after=5)  # too soon for the server, which now wants 13 s
    computer.step(after=12)
    assert len(server.received("link_poll")) == 1

    assert computer.step(after=1).state == "waiting"
    computer.step(after=12)
    assert len(server.received("link_poll")) == 2


def test_a_lost_connection_keeps_the_code(computer, server):
    code = computer.step().user_code
    server.lose_answers("link_poll", 2)

    for offline in (True, True, False):
        view = computer.step(after=30)
        assert (view.state, view.offline, view.user_code) == ("waiting", offline, code)

    server.answer_link("approved")
    computer.step(after=30)
    assert computer.step().state == "linked"
    assert len(server.received("link")) == 1


def test_a_lost_registration_answer_makes_no_second_node(computer, server, caplog):
    caplog.set_level("DEBUG")
    server.lose_answers("link_register")
    computer.approve()
    assert computer.step().state == "approved"
    assert computer.step(after=30).state == "linked"

    codes = [request.body["device_code"] for request in server.received("link_register")]
    assert len(codes) == 2
    assert codes[0] == codes[1]

    saved = computer.saved()
    assert list(server.state.nodes) == [saved["node_id"]]
    assert list(server.state.tokens) == [saved["token"]]
    assert computer.state.snapshot().token == saved["token"]
    assert (computer.folder / "node_id").read_text() == f"{saved['node_id']}\n"

    modes = {path.name: stat.S_IMODE(path.stat().st_mode) for path in computer.folder.iterdir()}
    assert modes == {"identity.json": 0o600, "link.json": 0o600, "node_id": 0o644}

    told = f"{caplog.text} {computer.errors} {computer.state!r} {computer.state.identity!r}"
    assert computer.errors
    assert codes[0] not in told
    assert saved["token"] not in told


def test_a_restart_goes_on_with_the_code_on_the_screen(computer, server):
    code = computer.step().user_code

    computer.restart()
    again = computer.step()
    assert (again.state, again.user_code) == ("waiting", code)
    assert server.received("link_poll") == []  # not before the interval has passed

    server.answer_link("approved")
    computer.step(after=5)
    assert computer.step().state == "linked"
    assert len(server.received("link")) == 1


def test_a_server_without_linking_is_asked_once_per_ask(computer, server):
    server.linking = False
    for _ in range(3):
        view = computer.step("first", after=600)
        assert (view.state, view.reason) == ("unavailable", "server_off")
    assert len(server.received("link")) == 1

    server.linking = True
    assert computer.step("second").state == "waiting"


def test_a_refused_configuration_goes_out_again_once_it_changed(computer, server, caplog):
    computer.config = CONFIG | {"rx_lat": 95.0}
    computer.approve()
    for _ in range(2):
        view = computer.step(after=60)
        assert (view.state, view.reason, view.note) == ("refused", "config", "rx_lat")
    assert len(server.received("link_register")) == 1

    # A refusal may quote the whole body back.
    sent = server.received("link_register")[0].body
    server.enqueue("link_register", 422, body={"detail": [{"input": sent}]})
    computer.config = CONFIG | {"cpi_s": 0.25}
    assert computer.step().note is None
    assert sent["device_code"] not in f"{caplog.text} {computer.errors}"

    computer.config = CONFIG
    assert computer.step().state == "linked"
    assert len(server.received("link")) == 1


def test_a_full_account_links_by_itself_once_there_is_room(computer, server):
    server.enqueue("link_register", 403, body={"error": "desktop_limit"}, count=3)
    server.enqueue("link_register", 503)
    computer.approve()

    def refused(after, tries):
        view = computer.step(after=after)
        assert (view.state, view.reason) == ("refused", "desktop_limit")
        assert len(server.received("link_register")) == tries

    refused(after=0, tries=1)
    refused(after=299, tries=1)
    refused(after=1, tries=2)
    computer.restart()
    refused(after=0, tries=3)
    assert len(set(computer.errors)) == 1
    refused(after=300, tries=4)  # no answer this time

    assert computer.step(after=300).state == "linked"
    assert len({request.body["device_code"] for request in server.received("link_register")}) == 1
    assert len(server.received("link")) == 1


def test_an_answer_to_the_earlier_token_leaves_the_new_identity_alone(computer, server):
    computer.approve("first")
    computer.step("first")
    earlier = computer.saved()["token"]

    def put(token):
        return computer.client.request("PUT", "/nodes/config", CONFIG, token=token)

    server.revoke_tokens()
    apply_response(put(earlier), computer.state, earlier)
    computer.restart()
    assert computer.step("first").state == "link_again"
    assert not computer.state.snapshot().registered

    computer.approve("second")
    computer.step("second")
    late = put(earlier)
    assert late.kind is Kind.UNAUTHORIZED
    apply_response(late, computer.state, earlier)
    assert computer.state.snapshot().may_stream

    sent = len(server.received("config"))
    retry = {"state": computer.state, "stop": threading.Event(), "token": earlier}
    send_until_delivered(computer.client, "PUT", "/nodes/config", lambda: CONFIG, **retry)
    assert len(server.received("config")) == sent

    computer.restart()
    assert computer.step("second").state == "linked"
    assert put(computer.state.snapshot().token).ok


def test_a_folder_from_another_computer_sends_nothing(computer):
    computer.approve()
    computer.step()
    before = computer.saved()

    computer.restart(machine="c4" * 32)
    assert computer.step().state == "other_computer"
    assert not computer.state.snapshot().registered
    assert computer.saved() == before


def test_retry_after_is_waited_out_even_by_a_new_ask(computer, server):
    server.enqueue("link", 429, body={"error": "rate_limited"}, retry_after=120)
    assert computer.step("first").state == "starting"

    computer.step("first", after=60)
    assert computer.step("second", after=59).state == "starting"
    assert len(server.received("link")) == 1

    assert computer.step("second", after=1).state == "waiting"
