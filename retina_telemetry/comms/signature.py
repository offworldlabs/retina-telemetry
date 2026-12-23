"""The node's signature over its registration, in two request headers.

It covers the body exactly as sent, so it is made from the prepared request.
The key stays with the caller: what arrives here is a function that signs bytes.
"""

from __future__ import annotations

import base64
import hashlib
from collections.abc import Callable
from typing import Any

TIMESTAMP_HEADER = "Retina-Node-Timestamp"
SIGNATURE_HEADER = "Retina-Node-Signature"


def registration_signature(
    node_id: str, sign: Callable[[bytes], bytes], now: Callable[[], float]
) -> Callable[[Any], Any]:
    """What ``requests`` takes as ``auth=``: called with the prepared request,
    once its body is final.

    Args:
        node_id: the one in the body.
        now: the time to sign with, in Unix seconds.
    """

    def add_headers(request: Any) -> Any:
        timestamp = str(int(now()))
        body_hash = hashlib.sha256(request.body).hexdigest()
        text = "\n".join(("retina-node-registration-v1", node_id, timestamp, body_hash))
        signature = base64.b64encode(sign(text.encode("ascii"))).decode("ascii")
        request.headers[TIMESTAMP_HEADER] = timestamp
        request.headers[SIGNATURE_HEADER] = f"v1={signature}"
        return request

    return add_headers
