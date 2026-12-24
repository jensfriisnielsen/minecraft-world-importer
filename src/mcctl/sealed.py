"""Passphrase-sealed push token, shipped inside the package.

The envelope is JSON:

  {"format": "mcctl-sealed/1",
   "kdf": {"name": "scrypt", "n": ..., "r": ..., "p": ...},
   "salt": b64, "token_id": "...",       <- header, authenticated as GCM AAD
   "nonce": b64, "ciphertext": b64}      <- AES-256-GCM of the token JSON

The sealed file ships with every copy of mcctl, so anyone can try passphrases
offline: scrypt makes each guess expensive, a long passphrase does the rest.
"""

from __future__ import annotations

import base64
import hashlib
import json
import os
from importlib import resources
from typing import Any

FORMAT = "mcctl-sealed/1"
PACKAGED = "data/push-token.enc"

SCRYPT_N = 2**17
SCRYPT_R = 8
SCRYPT_P = 1
MAX_N = 2**20  # refuse envelopes that would eat gigabytes of memory
MIN_PASSPHRASE = 20


class SealError(Exception):
    """The token cannot be sealed or unsealed; the message is shown."""


def _b64(data: bytes) -> str:
    return base64.b64encode(data).decode()


def _unb64(text: Any, what: str) -> bytes:
    try:
        return base64.b64decode(text, validate=True)
    except (TypeError, ValueError) as exc:
        raise SealError(f"sealed token: bad {what}") from exc


def _aad(header: dict[str, Any]) -> bytes:
    return json.dumps(header, sort_keys=True, separators=(",", ":")).encode()


def _key(passphrase: str, salt: bytes, n: int, r: int, p: int) -> bytes:
    return hashlib.scrypt(
        passphrase.encode(), salt=salt, n=n, r=r, p=p, maxmem=256 * r * n + (1 << 20), dklen=32
    )


def seal(token: dict[str, Any], passphrase: str, *, n: int | None = None) -> bytes:
    from cryptography.hazmat.primitives.ciphers.aead import AESGCM

    if len(passphrase) < MIN_PASSPHRASE:
        raise SealError(f"use a passphrase of at least {MIN_PASSPHRASE} characters (several random words)")
    n = n or SCRYPT_N
    salt, nonce = os.urandom(16), os.urandom(12)
    header = {
        "format": FORMAT,
        "kdf": {"name": "scrypt", "n": n, "r": SCRYPT_R, "p": SCRYPT_P},
        "salt": _b64(salt),
        "token_id": str(token.get("token_id", "")),
    }
    key = _key(passphrase, salt, n, SCRYPT_R, SCRYPT_P)
    plaintext = json.dumps(token, sort_keys=True).encode()
    ciphertext = AESGCM(key).encrypt(nonce, plaintext, _aad(header))
    envelope = {**header, "nonce": _b64(nonce), "ciphertext": _b64(ciphertext)}
    return (json.dumps(envelope, indent=2, sort_keys=True) + "\n").encode()


def header(blob: bytes) -> dict[str, Any]:
    """The unencrypted header (format, kdf, salt, token_id), checked."""
    try:
        env = json.loads(blob)
    except (UnicodeDecodeError, json.JSONDecodeError) as exc:
        raise SealError("sealed token is not JSON") from exc
    if not isinstance(env, dict) or env.get("format") != FORMAT:
        raise SealError(f"not a {FORMAT} file")
    kdf = env.get("kdf")
    if not isinstance(kdf, dict) or kdf.get("name") != "scrypt":
        raise SealError("sealed token: unsupported kdf")
    for k in ("n", "r", "p"):
        if not isinstance(kdf.get(k), int) or kdf[k] < 1:
            raise SealError(f"sealed token: bad kdf parameter {k}")
    if kdf["n"] > MAX_N or kdf["r"] > 32 or kdf["p"] > 16:
        raise SealError("sealed token: kdf parameters out of range")
    return {k: env.get(k) for k in ("format", "kdf", "salt", "token_id")}


def unseal(blob: bytes, passphrase: str) -> dict[str, Any]:
    from cryptography.exceptions import InvalidTag
    from cryptography.hazmat.primitives.ciphers.aead import AESGCM

    head = header(blob)
    env = json.loads(blob)
    salt = _unb64(head["salt"], "salt")
    nonce = _unb64(env.get("nonce"), "nonce")
    ciphertext = _unb64(env.get("ciphertext"), "ciphertext")
    kdf = head["kdf"]
    key = _key(passphrase, salt, kdf["n"], kdf["r"], kdf["p"])
    try:
        plaintext = AESGCM(key).decrypt(nonce, ciphertext, _aad(head))
    except (InvalidTag, ValueError) as exc:
        raise SealError("wrong passphrase (or the sealed token is damaged)") from exc
    token = json.loads(plaintext)
    if not isinstance(token, dict):
        raise SealError("sealed token does not hold a JSON object")
    return token


def packaged() -> bytes | None:
    """The sealed token shipped with this mcctl, if any."""
    try:
        return resources.files("mcctl").joinpath(PACKAGED).read_bytes()
    except (FileNotFoundError, NotADirectoryError):
        return None


def packaged_token_id() -> str | None:
    blob = packaged()
    if blob is None:
        return None
    try:
        return header(blob).get("token_id") or None
    except SealError:
        return None
