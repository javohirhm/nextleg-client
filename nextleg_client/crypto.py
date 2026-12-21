"""Team-key encryption. Everything Next Leg stores is the output of encrypt(); the server never sees the key.

Key:         "nlk1_" + base64url(32 random bytes), shared by the team out of band (invite link fragment).
Fingerprint: sha256("nextleg-key-v1:" + key), stored on the server so clients can check they hold the right key.
Ciphertext:  "e1." + base64url(12-byte nonce) + "." + base64url(AES-256-GCM ciphertext and tag),
             with "nextleg:v1:<workspace id>:<purpose>" as associated data.
The browser does the same with WebCrypto (nextleg/static/crypto.js); tests check the two agree.
"""

import base64
import hashlib
import os

from cryptography.exceptions import InvalidTag
from cryptography.hazmat.primitives.ciphers.aead import AESGCM

KEY_PREFIX = "nlk1_"
CT_PREFIX = "e1."
# "share" is a handoff sent by link, under that link's own key; "share-key" is that key kept under the team key.
# "live" is a live session's events and details; "live-input" is what a teammate sends one.
PURPOSES = ("handoff", "reply", "chat", "share", "share-key", "live", "live-input")


class BadKey(ValueError):
    pass


def b64e(raw: bytes) -> str:
    return base64.urlsafe_b64encode(raw).rstrip(b"=").decode()


def b64d(text: str) -> bytes:
    return base64.urlsafe_b64decode(text + "=" * (-len(text) % 4))


def new_key() -> str:
    return KEY_PREFIX + b64e(os.urandom(32))


def parse_key(text: str) -> bytes:
    text = (text or "").strip()
    if not text.startswith(KEY_PREFIX):
        raise BadKey("A Next Leg team key starts with nlk1_.")
    try:
        raw = b64d(text[len(KEY_PREFIX):])
    except ValueError:
        raw = b""
    if len(raw) != 32:
        raise BadKey("That team key is damaged: copy it again.")
    return raw


def fingerprint(key: bytes) -> str:
    return hashlib.sha256(b"nextleg-key-v1:" + key).hexdigest()


def _aad(workspace_id: int, purpose: str) -> bytes:
    assert purpose in PURPOSES
    return f"nextleg:v1:{workspace_id}:{purpose}".encode()


def encrypt(key: bytes, workspace_id: int, purpose: str, text: str) -> str:
    nonce = os.urandom(12)
    ct = AESGCM(key).encrypt(nonce, text.encode(), _aad(workspace_id, purpose))
    return f"{CT_PREFIX}{b64e(nonce)}.{b64e(ct)}"


def decrypt(key: bytes, workspace_id: int, purpose: str, token: str) -> str:
    """Raises ValueError if the token is malformed, or was made with another key, workspace or purpose."""
    parts = token.split(".")
    if len(parts) != 3 or parts[0] + "." != CT_PREFIX:
        raise ValueError("not a Next Leg ciphertext")
    try:
        return AESGCM(key).decrypt(b64d(parts[1]), b64d(parts[2]), _aad(workspace_id, purpose)).decode()
    except InvalidTag:
        raise ValueError("can't decrypt: wrong team key, or the data was changed") from None
