"""Node identity — read from disk, never derived.

``/data/mender/node_id`` is written by owl-os's Mender identity script on first
boot and returned unconditionally thereafter. If it is absent, the node has
either not enrolled with Mender or has fallen back to a ``mac=`` identity. Both
are hard local errors: a node that invents its own identity causes far more
trouble than one that will not start, because a MAC-derived value changes with
a network hardware swap and presents to the server as an entirely new node.

Two landmines this module exists to avoid:

* ``retina-gui``'s ``get_node_id()`` returns the string ``'Unknown'`` when the
  file is missing. It is display-only there. Do not import or imitate it.
* ``retina-node/config/default.yml`` carries ``network.node_id: "ret000000000"``
  — a static placeholder, identical on every node, and twelve characters, so it
  fails the spec's pattern. Nothing here reads node config.

So this module raises rather than returning anything. What to *do* about that
is the lifecycle's decision, not collection's.
"""

from __future__ import annotations

import re
from collections.abc import Callable
from pathlib import Path

from cryptography.exceptions import UnsupportedAlgorithm
from cryptography.hazmat.primitives import hashes
from cryptography.hazmat.primitives.asymmetric import ec, ed25519, padding, rsa
from cryptography.hazmat.primitives.serialization import load_pem_private_key

DEFAULT_NODE_ID_PATH = Path("/data/mender/node_id")
DEFAULT_DEVICE_TYPE_PATH = Path("/data/mender/device_type")
DEFAULT_DEVICE_KEY_PATH = Path("/data/mender/mender-agent.pem")

#: Several times the largest key we can use: an RSA-4096 PEM is about 3 KB.
MAX_DEVICE_KEY_BYTES = 16 * 1024

#: ``ret`` plus eight lowercase hex characters, per the ingest spec's ``NodeId``.
NODE_ID_PATTERN = re.compile(r"^ret[0-9a-f]{8}$")


class IdentityUnavailable(Exception):
    """The node has no usable identity. Never resolved by substituting one."""


class DeviceKeyUnavailable(Exception):
    """The node has no key it can sign with. Names the file, never quotes it."""


def read_node_id(path: Path | str = DEFAULT_NODE_ID_PATH) -> str:
    """Read and validate the node's identity.

    Returns:
        The ``ret……`` identifier, exactly as stored.

    Raises:
        IdentityUnavailable: if the file is missing, unreadable, empty, or does
            not match the spec's pattern. There is no fallback and no default.
    """
    path = Path(path)

    try:
        raw = path.read_text(encoding="utf-8")
    except FileNotFoundError as exc:
        raise IdentityUnavailable(
            f"{path} does not exist — the node has not enrolled with Mender"
        ) from exc
    except OSError as exc:
        raise IdentityUnavailable(f"{path} could not be read: {exc}") from exc

    node_id = raw.strip()
    if not node_id:
        raise IdentityUnavailable(f"{path} is empty")

    if not NODE_ID_PATTERN.match(node_id):
        raise IdentityUnavailable(
            f"{path} contains {node_id!r}, which is not a valid node_id "
            f"(expected {NODE_ID_PATTERN.pattern})"
        )

    return node_id


def read_board_model(path: Path | str = DEFAULT_DEVICE_TYPE_PATH) -> str | None:
    """Read the Mender device type, e.g. ``pi5-v3-arm64``.

    This is the fleet's own vocabulary: Mender targets artifacts by device type,
    so the string determines which software the board is allowed to receive.
    That makes it more useful diagnostically than ``/proc/device-tree/model``
    ("Raspberry Pi 5 Model B Rev 1.1"), which carries a board revision that
    means nothing to us and is not stable in a way anyone would query on.

    The file is ``key=value``, unlike ``node_id`` next to it, which is bare.

    **Deliberately does not raise, where** :func:`read_node_id` **does.**
    ``board_model`` is node-reported and diagnostic only, so losing it must
    never stop a node registering; an identity we cannot trust must. Do not
    "fix" the inconsistency — the two fields have different consequences.

    Returns:
        The device type, or ``None`` if it cannot be read.
    """
    path = Path(path)

    try:
        raw = path.read_text(encoding="utf-8")
    except OSError:
        return None

    value = raw.strip()
    prefix = "device_type="
    if value.startswith(prefix):
        value = value[len(prefix) :].strip()

    return value or None


def read_device_key(path: Path | str = DEFAULT_DEVICE_KEY_PATH) -> Callable[[bytes], bytes]:
    """Read the node's device key, as a function that signs bytes with it.

    A function rather than the key, so that nothing else holds the key or needs
    to know its type: Ed25519, ECDSA P-256, or RSA of 2048 to 4096 bits.

    Raises:
        DeviceKeyUnavailable: if the file is missing, unreadable or too large,
            or is not an unencrypted PEM private key of one of those types.
    """
    path = Path(path)

    try:
        with path.open("rb") as file:
            pem = file.read(MAX_DEVICE_KEY_BYTES + 1)
    except FileNotFoundError as exc:
        raise DeviceKeyUnavailable(f"{path} does not exist") from exc
    except OSError as exc:
        raise DeviceKeyUnavailable(f"{path} could not be read: {exc.strerror}") from exc
    if len(pem) > MAX_DEVICE_KEY_BYTES:
        raise DeviceKeyUnavailable(f"{path} is too large")

    # Our own words and `from None`, because the library's text could quote the file.
    try:
        key = load_pem_private_key(pem, password=None)
    except TypeError:  # it wants a password
        raise DeviceKeyUnavailable(f"{path} holds an unsupported key: encrypted") from None
    except UnsupportedAlgorithm:
        raise DeviceKeyUnavailable(f"{path} holds an unsupported key: unknown type") from None
    except Exception:  # noqa: BLE001 - ValueError as documented, and nothing may escape
        raise DeviceKeyUnavailable(f"{path} is not a private key in PEM") from None

    if isinstance(key, ed25519.Ed25519PrivateKey):
        return key.sign
    if isinstance(key, ec.EllipticCurvePrivateKey):
        if isinstance(key.curve, ec.SECP256R1):
            return lambda data: key.sign(data, ec.ECDSA(hashes.SHA256()))
        kind = f"EC on {key.curve.name}"
    elif isinstance(key, rsa.RSAPrivateKey):
        if 2048 <= key.key_size <= 4096:
            return lambda data: key.sign(data, padding.PKCS1v15(), hashes.SHA256())
        kind = f"RSA of {key.key_size} bits"
    else:
        kind = type(key).__name__.removesuffix("PrivateKey")
    raise DeviceKeyUnavailable(f"{path} holds an unsupported key: {kind}")
