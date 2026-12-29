"""The two bodies a desktop sends to become a node.

``POST /nodes/link`` asks for a code, ``POST /nodes/link/register`` turns an
approved one into a node.
"""

from __future__ import annotations

from typing import Any

from pydantic import ConfigDict

from retina_telemetry.collect.consent import LICENCE, PUBLICATION, Consent
from retina_telemetry.collect.node_config import NodeConfigRaw
from retina_telemetry.wire.config import build_node_config
from retina_telemetry.wire.models import (
    AcceptanceRecord,
    LinkAgreements,
    LinkRegisterRequest,
    LinkStartRequest,
    PublicationChoice,
)
from retina_telemetry.wire.registration import IncompletePayload
from retina_telemetry.wire.serialise import to_wire


class _LinkRegisterRequest(LinkRegisterRequest):
    # A validation error quotes its input, and this one holds the device code.
    model_config = ConfigDict(hide_input_in_errors=True)


def build_link_start(
    *, machine_id: str, device_type: str, app_version: str | None
) -> dict[str, Any]:
    """The request for a code.

    | Wire field | Source |
    |---|---|
    | ``machine_id`` | ``collect.desktop.Computer.machine_id`` |
    | ``device_type`` | ``Computer.device_type`` |
    | ``app_version`` | ``Computer.app_version``; omitted when unknown |

    Raises:
        ValueError: if a value is not one the server accepts.
    """
    return to_wire(
        LinkStartRequest(machine_id=machine_id, device_type=device_type, app_version=app_version)
    )


def build_linked_registration(
    *,
    device_code: str,
    machine_id: str,
    device_type: str,
    consent: Consent,
    config: NodeConfigRaw,
) -> dict[str, Any]:
    """The registration of a computer whose code was approved.

    | Wire field | Source |
    |---|---|
    | ``device_code`` | caller (``comms/link.py``, server-issued) |
    | ``machine_id`` | ``collect.desktop.Computer.machine_id`` |
    | ``board_model`` | ``Computer.device_type`` |
    | ``agreements.licence`` | ``Consent.licence`` |
    | ``agreements.publication`` | ``Consent.publication`` |
    | ``config`` | ``build_node_config``, the same object a Pi registers with |

    Raises:
        IncompletePayload: if the owner has not accepted one of the two texts.
        ValueError: if the configuration is outside the contract's bounds.
    """
    licence, publication = consent.licence, consent.publication
    if licence is None or publication is None:
        # Named one by one: `Consent.missing` also counts a record that no
        # desktop owner is ever asked for.
        missing = [
            name
            for name, record in ((LICENCE, licence), (PUBLICATION, publication))
            if record is None
        ]
        raise IncompletePayload(f"missing consent records: {', '.join(missing)}")

    return to_wire(
        _LinkRegisterRequest(
            device_code=device_code,
            machine_id=machine_id,
            board_model=device_type,
            agreements=LinkAgreements(
                licence=AcceptanceRecord(version=licence.version, accepted_at=licence.accepted_at),
                publication=PublicationChoice(
                    version=publication.version,
                    accepted_at=publication.accepted_at,
                    choice=publication.choice,
                ),
            ),
            config=build_node_config(config),
        )
    )
