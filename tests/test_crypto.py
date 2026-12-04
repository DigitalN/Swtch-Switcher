"""Request-body encryption (docs/protocol.md, "Body encryption")."""

from __future__ import annotations

import base64
import hashlib
import json
import struct

import pytest
from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PrivateKey
from cryptography.hazmat.primitives.asymmetric.x25519 import X25519PrivateKey

from custom_components.swtch_switcher import crypto
from tests.fake_charger import ChargerKeys

IV = b"AbCdEfGhIjKlMnOp"


def _ssh_blob(raw_public: bytes) -> str:
    name = b"ssh-ed25519"
    wire = struct.pack(">I", len(name)) + name + struct.pack(">I", len(raw_public)) + raw_public
    return base64.b64encode(wire).decode()


def test_ssh_blob_yields_the_raw_ed25519_key() -> None:
    private = Ed25519PrivateKey.generate()
    raw = private.public_key().public_bytes_raw()
    blob = _ssh_blob(raw)

    assert blob.startswith("AAAAC3NzaC1lZDI1NTE5")
    assert crypto.ed25519_key_from_ssh_blob(blob) == raw


@pytest.mark.parametrize(
    "blob",
    [
        "not base64 at all!",
        base64.b64encode(b"short").decode(),
        # right length, wrong key type
        base64.b64encode(
            struct.pack(">I", 11) + b"ssh-rsa1234" + struct.pack(">I", 32) + bytes(32)
        ).decode(),
    ],
)
def test_bad_ssh_blob_is_a_value_error(blob: str) -> None:
    with pytest.raises(ValueError):
        crypto.ed25519_key_from_ssh_blob(blob)


def test_ed25519_to_x25519_matches_x25519_from_the_same_seed() -> None:
    private = Ed25519PrivateKey.generate()
    seed = private.private_bytes_raw()
    ed_public = private.public_key().public_bytes_raw()

    # The standard derivation: the X25519 scalar is the first half of SHA-512(seed).
    x_private = X25519PrivateKey.from_private_bytes(hashlib.sha512(seed).digest()[:32])
    expected = x_private.public_key().public_bytes_raw()

    assert crypto.ed25519_public_to_x25519(ed_public) == expected


def test_encrypted_body_decrypts_the_way_the_charger_would() -> None:
    keys = ChargerKeys.generate()
    payload = {"username": "admin", "password": "S0me@Pass", "n": [1, 2, 3]}

    envelope = crypto.encrypt_body(payload, keys.public_key_blob, IV)

    assert set(envelope) == {"k", "d"}
    k = base64.b64decode(envelope["k"], validate=True)
    assert len(k) == 32 + 12 + 48
    assert keys.decrypt(envelope, IV) == payload


def test_each_body_uses_fresh_randomness() -> None:
    keys = ChargerKeys.generate()
    first = crypto.encrypt_body({"a": 1}, keys.public_key_blob, IV)
    second = crypto.encrypt_body({"a": 1}, keys.public_key_blob, IV)
    assert first["k"] != second["k"]
    assert first["d"] != second["d"]


def test_body_is_compact_utf8_json_with_pkcs7_padding() -> None:
    keys = ChargerKeys.generate()
    envelope = crypto.encrypt_body({"x": "é"}, keys.public_key_blob, IV)
    plaintext = keys.decrypt_raw(envelope, IV)
    assert plaintext == json.dumps({"x": "é"}, separators=(",", ":"), ensure_ascii=False).encode()


def test_iv_must_be_16_bytes() -> None:
    keys = ChargerKeys.generate()
    with pytest.raises(ValueError):
        crypto.encrypt_body({}, keys.public_key_blob, b"too short")


def test_generated_keys_are_on_the_curve_and_arbitrary_bytes_mostly_not() -> None:
    for _ in range(20):
        raw = Ed25519PrivateKey.generate().public_key().public_bytes_raw()
        assert crypto.is_ed25519_public_key(raw)
    # y = 1 is the identity (x = 0): valid only with the sign bit clear.
    assert crypto.is_ed25519_public_key((1).to_bytes(32, "little"))
    assert not crypto.is_ed25519_public_key((1 | 1 << 255).to_bytes(32, "little"))
    # About half of all y values have no x on the curve.
    rejected = sum(
        not crypto.is_ed25519_public_key(y.to_bytes(32, "little")) for y in range(2, 202)
    )
    assert 50 < rejected < 150


def test_ssh_blob_from_raw_key_round_trips() -> None:
    raw = Ed25519PrivateKey.generate().public_key().public_bytes_raw()
    assert crypto.ed25519_key_from_ssh_blob(crypto.ssh_blob_from_ed25519_key(raw)) == raw
