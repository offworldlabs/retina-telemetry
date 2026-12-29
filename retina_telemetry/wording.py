"""What the status document's ``detail`` says on a desktop.

retina-gui shows it verbatim to the owner, and the sentences written for a Pi send
people to things a desktop does not have. So these say, in the owner's words, what is
wrong and what to do about it.
"""

from __future__ import annotations

from retina_telemetry.comms.lifecycle import NodeState
from retina_telemetry.comms.link import LinkView

#: What the Configuration page calls the fields of the configuration, and names in
#: the same style for the two it doesn't show. The range follows from Maximum Delay.
_SETTINGS = {
    "rx_lat": "Receiver Latitude",
    "rx_lon": "Receiver Longitude",
    "rx_alt_ft": "Receiver Altitude",
    "tx_lat": "Transmitter Latitude",
    "tx_lon": "Transmitter Longitude",
    "tx_alt_ft": "Transmitter Altitude",
    "tx_callsign": "Transmitter Name",
    "fc_hz": "Center Frequency",
    "fs_hz": "Sample Rate",
    "max_range_km": "Maximum Delay",
    "cpi_s": "Integration Time",
    "delay_tolerance_us": "Delay Tolerance",
    "doppler_tolerance_hz": "Doppler Tolerance",
    "beam_width_deg": "Beam Width",
    "beam_azimuth_deg": "Beam Azimuth",
}

SETTINGS_UNREADABLE = (
    "The settings of this node can't be read. Save them again on the Configuration page."
)


def setting_refused(name: str | None) -> str:
    """``name`` is the contract's name of the setting, or None when it isn't known."""
    if name is None:
        return (
            "One of this node's settings isn't accepted. Correct it on the Configuration page "
            "and the settings are sent again by themselves."
        )
    return (
        f'The setting "{_SETTINGS.get(name, name)}" isn\'t accepted. Correct it on the '
        "Configuration page and it is sent again by itself."
    )


def desktop_trouble(
    link: LinkView, *, part_stopped: bool, settings_fault: str | None
) -> str | None:
    """What is in the node's way, or None when things only take their time.

    Ordered by what the owner has to act on first: a part that is gone, a link
    that will not mend itself, the settings, and then the connection.

    Args:
        part_stopped: a loop of this service raised and will not come back.
        settings_fault: one of the sentences about the settings above.
    """
    if part_stopped:
        return (
            "A part of this node has stopped working and doesn't start again by itself. "
            "Restart the RETINA Node app."
        )
    return _link_trouble(link) or settings_fault or _no_connection(link)


def desktop_detail(state: NodeState, link: LinkView, *, located: bool) -> str | None:
    """Where a computer with nothing in its way stands: the setup first, then the
    link in progress, and only then the radar. None when there is nothing to say.

    Args:
        located: False only when the configuration was read and has no position.
    """
    return (
        _setup_unfinished(state, approved=link.state == "approved")
        or _linking(link)
        or _running(state, located=located)
    )


def _link_trouble(link: LinkView) -> str | None:
    if link.state == "link_again":
        return (
            "This computer's link to your account was ended: it was unlinked, moved to "
            "another computer, a copy of it ran on another computer, or the account was "
            'deleted. Nothing is being sent. Open "Link this computer" and get a new code.'
        )
    if link.state == "other_computer":
        return (
            "This node was set up on another computer, so nothing is sent from here. The "
            "other computer isn't affected. To use this one, open "
            '"Link this computer" and get a code.'
        )
    if link.state == "unavailable":
        if link.reason == "no_machine_id":
            return (
                "This computer didn't say which computer it is. Restart the RETINA Node app. "
                "On Linux, if you run the node by hand, set RETINA_MACHINE_ID as DESKTOP.md "
                "describes."
            )
        return (
            "Linking isn't open on the server yet. Try again later: open "
            '"Link this computer" and press "Get a code".'
        )
    if link.state == "refused":
        if link.reason == "desktop_limit":
            return (
                "Your account already has ten desktops, which is the most it can have. "
                "Unlink one on the website and this computer is linked by itself within "
                "about five minutes. You don't need a new code."
            )
        if link.note:
            return setting_refused(link.note)
        return (
            "The server didn't accept what this computer sent. Update the RETINA Node app, "
            "then get a new code."
        )
    if link.state == "denied":
        return (
            "The request to link this computer was refused on the website, so nothing is "
            'sent. To try again, open "Link this computer" and get a new code.'
        )
    if link.state == "expired":
        return (
            "The code ran out before this computer was linked, so nothing is sent. Open "
            '"Link this computer" and get a new code.'
        )
    if link.state == "approved" and link.note:
        return (
            f"This computer is linked, but it couldn't save that: {link.note}. Check that "
            "there is free disk space. It keeps trying by itself."
        )
    return None


def _no_connection(link: LinkView) -> str | None:
    if link.offline and link.state in ("starting", "waiting", "approved", "linked"):
        return (
            "There is no connection to the server. Check the internet connection; this "
            "computer keeps trying by itself."
        )
    return None


def _setup_unfinished(state: NodeState, *, approved: bool) -> str | None:
    sentence = {
        NodeState.OPTED_OUT: (
            "The terms haven't been accepted, so nothing is sent. Accept them in the setup "
            "to start this node."
        ),
        NodeState.NO_AGREEMENT: (
            "The agreements step isn't complete, so this node can't start. Complete it in "
            "the setup."
        ),
        NodeState.SETUP_INCOMPLETE: (
            "The setup isn't finished, so this node isn't sending anything yet. Finish it, "
            "including the step where you choose a tower."
        ),
    }.get(state)
    if sentence and approved:
        return "You confirmed this computer. Finish the setup and the node starts by itself."
    return sentence


def _linking(link: LinkView) -> str | None:
    return {
        "unlinked": (
            "This computer isn't linked to your account yet, so nothing is sent. Open "
            '"Link this computer" and get a code.'
        ),
        "starting": "Asking the server for a code. This takes a moment.",
        "waiting": (
            "Waiting for you to confirm the code on the website. Open "
            '"Link this computer" to see the code and where to enter it.'
        ),
        "approved": (
            "You confirmed this computer, and the node is being set up on the server. This "
            "takes a moment."
        ),
    }.get(link.state)


def _running(state: NodeState, *, located: bool) -> str | None:
    """A linked computer. A paused node has nothing to say, placed or not."""
    sentence = {
        NodeState.AWAITING_CONFIG: (
            "This computer is linked and is sending its settings to the server. This is "
            "normal for a few seconds after a start."
        ),
        NodeState.STARTING: (
            "Waiting for the radar's first data, which is normal just after a start. If it "
            "lasts, check that the radio is plugged in and restart the RETINA Node app."
        ),
        NodeState.NO_DETECTIONS: (
            "The radar has stopped producing data, so there is nothing to send. Check that "
            "the radio is still plugged in and restart the RETINA Node app."
        ),
    }.get(state)
    if sentence or state is NodeState.PAUSED or located:
        return sentence
    return (
        "This node has no receiver or transmitter position, so it sends data but nothing "
        "can be placed on the map. Choose a tower on the Configuration page."
    )
