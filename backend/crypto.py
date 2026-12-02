"""Zero-dependency authenticated encryption for storing email credentials at rest.

Uses PBKDF2-HMAC-SHA256 key derivation + SHA-256 CTR-like keystream + Encrypt-then-MAC
(HMAC-SHA256) with a fresh 16-byte random nonce per ciphertext.
"""
import base64
import hashlib
import hmac
import os
import secrets
from typing import Tuple

from .config import SECRET_KEY_PATH, ensure_directories

PREFIX = "enc:v1:"


def _get_master_secret() -> bytes:
    env_secret = os.environ.get("MAILHUB_SECRET_KEY", "").strip()
    if env_secret:
        return env_secret.encode("utf-8")

    ensure_directories()
    if SECRET_KEY_PATH.exists():
        raw = SECRET_KEY_PATH.read_text(encoding="utf-8").strip()
        if raw:
            return raw.encode("utf-8")

    generated = secrets.token_urlsafe(48)
    SECRET_KEY_PATH.write_text(generated, encoding="utf-8")
    try:
        os.chmod(SECRET_KEY_PATH, 0o600)
    except OSError:
        pass
    return generated.encode("utf-8")


def _derive_keys(master: bytes, salt: bytes) -> Tuple[bytes, bytes]:
    material = hashlib.pbkdf2_hmac("sha256", master, salt, 100_000, dklen=64)
    return material[:32], material[32:]


def _keystream(enc_key: bytes, nonce: bytes, length: int) -> bytes:
    out = bytearray()
    counter = 0
    while len(out) < length:
        block = hashlib.sha256(enc_key + nonce + counter.to_bytes(4, "big")).digest()
        out.extend(block)
        counter += 1
    return bytes(out[:length])


def encrypt_secret(plaintext: str) -> str:
    if not plaintext:
        return ""
    master = _get_master_secret()
    salt = secrets.token_bytes(16)
    nonce = secrets.token_bytes(16)
    enc_key, mac_key = _derive_keys(master, salt)

    data = plaintext.encode("utf-8")
    stream = _keystream(enc_key, nonce, len(data))
    ciphertext = bytes(a ^ b for a, b in zip(data, stream))
    tag = hmac.new(mac_key, salt + nonce + ciphertext, hashlib.sha256).digest()
    payload = base64.urlsafe_b64encode(salt + nonce + tag + ciphertext).decode("ascii")
    return PREFIX + payload


def decrypt_secret(token: str) -> str:
    if not token:
        return ""
    if not token.startswith(PREFIX):
        # Backwards compatibility if a raw string was stored
        return token
    master = _get_master_secret()
    raw = base64.urlsafe_b64decode(token[len(PREFIX):].encode("ascii"))
    if len(raw) < 64:
        raise ValueError("Invalid encrypted credential payload")
    salt = raw[:16]
    nonce = raw[16:32]
    tag = raw[32:64]
    ciphertext = raw[64:]

    enc_key, mac_key = _derive_keys(master, salt)
    expected_tag = hmac.new(mac_key, salt + nonce + ciphertext, hashlib.sha256).digest()
    if not hmac.compare_digest(tag, expected_tag):
        raise ValueError("Credential integrity verification failed (wrong MAILHUB_SECRET_KEY?)")

    stream = _keystream(enc_key, nonce, len(ciphertext))
    plaintext = bytes(a ^ b for a, b in zip(ciphertext, stream))
    return plaintext.decode("utf-8")


def derive_session_signing_key() -> bytes:
    """Derive a dedicated HMAC key for session tokens from the persistent master secret."""
    master = _get_master_secret()
    return hmac.new(master, b"omnimail:session-signing-key:v1", hashlib.sha256).digest()


def hash_password(password: str) -> str:
    salt = secrets.token_hex(16)
    digest = hashlib.pbkdf2_hmac("sha256", password.encode("utf-8"), salt.encode("ascii"), 120_000).hex()
    return f"pbkdf2:sha256:{salt}:{digest}"


def verify_password(password: str, stored_hash: str) -> bool:
    if not stored_hash or not stored_hash.startswith("pbkdf2:sha256:"):
        return False
    parts = stored_hash.split(":")
    if len(parts) != 4:
        return False
    _, _, salt, expected = parts
    actual = hashlib.pbkdf2_hmac("sha256", password.encode("utf-8"), salt.encode("ascii"), 120_000).hex()
    return hmac.compare_digest(actual, expected)
