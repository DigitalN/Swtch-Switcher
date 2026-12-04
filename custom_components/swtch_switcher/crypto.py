"""Request-body encryption for the charger's local API. No Home Assistant imports.

Every POST body the charger accepts is encrypted the way its web UI does it
(docs/protocol.md, "Body encryption"):

- the JSON body is AES-256-CBC encrypted (PKCS#7) under a random 32-byte body
  key, with the web UI's fixed 16-byte IV;
- the body key is wrapped with AES-256-GCM under SHA-256 of an X25519 shared
  secret between a fresh ephemeral key and the charger's Ed25519 public key
  converted to X25519;
- the result is sent as {"k": base64(ephemeral || nonce || wrapped), "d": base64(ciphertext)}.
"""

from __future__ import annotations

import base64
import binascii
import hashlib
import json
import os
import struct
from functools import lru_cache
from typing import Any

from cryptography.hazmat.primitives import padding
from cryptography.hazmat.primitives.asymmetric.x25519 import X25519PrivateKey, X25519PublicKey
from cryptography.hazmat.primitives.ciphers import Cipher, algorithms, modes
from cryptography.hazmat.primitives.ciphers.aead import AESGCM

_SSH_KEY_TYPE = b"ssh-ed25519"
_P = 2**255 - 19  # the field prime of Curve25519 / Ed25519


def ed25519_key_from_ssh_blob(blob: str) -> bytes:
    """Return the 32-byte Ed25519 public key inside a base64 OpenSSH ssh-ed25519 blob.

    Raises ValueError if the blob is not valid base64 or not an ssh-ed25519 key.
    """
    try:
        wire = base64.b64decode(blob, validate=True)
    except (binascii.Error, ValueError) as err:
        raise ValueError("public key is not valid base64") from err
    fields: list[bytes] = []
    offset = 0
    while offset < len(wire):
        if offset + 4 > len(wire):
            raise ValueError("public key blob is truncated")
        (length,) = struct.unpack_from(">I", wire, offset)
        offset += 4
        if offset + length > len(wire):
            raise ValueError("public key blob is truncated")
        fields.append(wire[offset : offset + length])
        offset += length
    if len(fields) != 2 or fields[0] != _SSH_KEY_TYPE or len(fields[1]) != 32:
        raise ValueError("public key is not an ssh-ed25519 key")
    return fields[1]


def ed25519_public_to_x25519(ed_public: bytes) -> bytes:
    """Map a 32-byte Ed25519 public key to its X25519 (Montgomery u) form.

    The standard birational map u = (1 + y) / (1 - y) mod p, where y is the
    little-endian key with its top (sign of x) bit cleared.
    """
    if len(ed_public) != 32:
        raise ValueError("Ed25519 public key must be 32 bytes")
    y = int.from_bytes(ed_public, "little") & ((1 << 255) - 1)
    if y >= _P or y == 1:
        raise ValueError("not a valid Ed25519 public key")
    u = (1 + y) * pow(1 - y, -1, _P) % _P
    return u.to_bytes(32, "little")


@lru_cache(maxsize=8)
def _charger_x25519_key(public_key_blob: str) -> X25519PublicKey:
    raw = ed25519_public_to_x25519(ed25519_key_from_ssh_blob(public_key_blob))
    return X25519PublicKey.from_public_bytes(raw)


def encrypt_body(payload: Any, public_key_blob: str, iv: bytes) -> dict[str, str]:
    """Encrypt a JSON-serialisable request body for the charger.

    public_key_blob: the web UI's base64 ssh-ed25519 key. iv: exactly 16 bytes.
    Raises ValueError for a bad key or IV.
    """
    if len(iv) != 16:
        raise ValueError("the AES IV must be exactly 16 bytes")
    charger_key = _charger_x25519_key(public_key_blob)

    plaintext = json.dumps(payload, separators=(",", ":"), ensure_ascii=False).encode()
    body_key = os.urandom(32)
    padder = padding.PKCS7(128).padder()
    padded = padder.update(plaintext) + padder.finalize()
    encryptor = Cipher(algorithms.AES(body_key), modes.CBC(iv)).encryptor()
    d_bytes = encryptor.update(padded) + encryptor.finalize()

    ephemeral = X25519PrivateKey.generate()
    wrap_key = hashlib.sha256(ephemeral.exchange(charger_key)).digest()
    nonce = os.urandom(12)
    wrapped = AESGCM(wrap_key).encrypt(nonce, body_key, None)

    k_bytes = ephemeral.public_key().public_bytes_raw() + nonce + wrapped
    return {
        "k": base64.b64encode(k_bytes).decode("ascii"),
        "d": base64.b64encode(d_bytes).decode("ascii"),
    }
