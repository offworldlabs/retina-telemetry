import pytest
from cryptography.hazmat.primitives.asymmetric import ec, ed448, ed25519, rsa
from cryptography.hazmat.primitives.serialization import (
    BestAvailableEncryption,
    Encoding,
    NoEncryption,
    PrivateFormat,
)

from retina_telemetry.collect.identity import (
    DeviceKeyUnavailable,
    IdentityUnavailable,
    read_board_model,
    read_device_key,
    read_node_id,
)


def write(tmp_path, contents):
    path = tmp_path / "node_id"
    path.write_text(contents, encoding="utf-8")
    return path


def test_reads_a_valid_node_id(tmp_path):
    assert read_node_id(write(tmp_path, "ret1a2b3c4d")) == "ret1a2b3c4d"


def test_trailing_newline_is_stripped(tmp_path):
    """The identity script echoes the value, so a trailing newline is normal."""
    assert read_node_id(write(tmp_path, "ret1a2b3c4d\n")) == "ret1a2b3c4d"


def test_missing_file_raises(tmp_path):
    with pytest.raises(IdentityUnavailable, match="does not exist"):
        read_node_id(tmp_path / "absent")


def test_empty_file_raises(tmp_path):
    with pytest.raises(IdentityUnavailable, match="is empty"):
        read_node_id(write(tmp_path, "\n"))


def test_directory_instead_of_file_raises(tmp_path):
    with pytest.raises(IdentityUnavailable):
        read_node_id(tmp_path)


@pytest.mark.parametrize(
    ("contents", "why"),
    [
        ("Unknown", "retina-gui's get_node_id() returns this string on failure"),
        ("ret000000000", "the placeholder in retina-node/config/default.yml"),
        ("ret1A2B3C4D", "uppercase hex does not match the spec pattern"),
        ("ret1a2b3c", "too short"),
        ("ret1a2b3c4d5", "too long"),
        ("mac=b8:27:eb:00:11:22", "the identity script's non-Pi fallback"),
        ("ret1a2b3c4z", "z is not hex"),
        ("RET1a2b3c4d", "prefix must be lowercase"),
    ],
)
def test_invalid_identities_raise(tmp_path, contents, why):
    """A node that invents its own identity causes more trouble than one that
    will not start, so every one of these is a hard error rather than a
    fallback."""
    with pytest.raises(IdentityUnavailable):
        read_node_id(write(tmp_path, contents))


def write_device_type(tmp_path, contents):
    path = tmp_path / "device_type"
    path.write_text(contents, encoding="utf-8")
    return path


def test_board_model_strips_the_key_prefix(tmp_path):
    """Unlike node_id next to it, this file is key=value."""
    path = write_device_type(tmp_path, "device_type=pi5-v3-arm64\n")

    assert read_board_model(path) == "pi5-v3-arm64"


def test_board_model_accepts_a_bare_value(tmp_path):
    assert read_board_model(write_device_type(tmp_path, "pi5-v3-arm64")) == "pi5-v3-arm64"


def test_board_model_missing_file_is_none_not_an_error(tmp_path):
    """Diagnostic only, so losing it must never stop a node registering — the
    opposite of read_node_id, deliberately."""
    assert read_board_model(tmp_path / "absent") is None


def test_board_model_empty_file_is_none(tmp_path):
    assert read_board_model(write_device_type(tmp_path, "device_type=\n")) is None


def test_board_model_unreadable_path_is_none(tmp_path):
    assert read_board_model(tmp_path) is None


def test_never_returns_a_default(tmp_path):
    """The whole point of this module: there is no code path that produces a
    value the file did not contain."""
    for contents in ["", "Unknown", "ret000000000", "garbage"]:
        try:
            result = read_node_id(write(tmp_path, contents))
        except IdentityUnavailable:
            continue
        assert result == contents.strip(), "a value appeared that was not in the file"


def pem(key, encryption=NoEncryption()):
    return key.private_bytes(Encoding.PEM, PrivateFormat.PKCS8, encryption)


def test_an_unusable_device_key_raises_and_is_never_quoted(tmp_path):
    """The message reaches errors[] and so the server: it names the file and
    the problem, and repeats nothing from inside."""
    path = tmp_path / "mender-agent.pem"
    for contents, problem in (
        (None, "does not exist"),
        (
            b"-----BEGIN PRIVATE KEY-----\nZ2FyYmFnZQ==\n-----END PRIVATE KEY-----",
            "not a private key",
        ),
        (b"x" * 20_000, "too large"),
        (pem(ed25519.Ed25519PrivateKey.generate(), BestAvailableEncryption(b"pw")), "encrypted"),
        (pem(ec.generate_private_key(ec.SECP384R1())), "EC on secp384r1"),
        (pem(rsa.generate_private_key(65537, 1024)), "RSA of 1024 bits"),
        (pem(ed448.Ed448PrivateKey.generate()), "Ed448"),
    ):
        if contents is not None:
            path.write_bytes(contents)
        with pytest.raises(DeviceKeyUnavailable) as raised:
            read_device_key(path)

        message = str(raised.value)
        assert message.startswith(str(path)) and problem in message
        assert not any(line in message for line in (contents or b"").decode().splitlines())
