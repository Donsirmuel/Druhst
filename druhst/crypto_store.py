from __future__ import annotations

import hashlib
import os

from cryptography.fernet import Fernet, InvalidToken


class KeyEncryptionError(RuntimeError):
    """Raised when encrypting, decrypting, or validating sensitive wallet keys fails."""


class SecretCipher:
    """Encrypts and decrypts vanity wallet private keys at rest using Fernet."""

    def __init__(self, master_key: str) -> None:
        if not master_key or not master_key.strip():
            raise KeyEncryptionError(
                "MASTER_ENCRYPTION_KEY is not set. Generate one with:\n"
                'python3 -c "from cryptography.fernet import Fernet; print(Fernet.generate_key().decode())"'
            )
        try:
            self._fernet = Fernet(master_key.strip().encode("utf-8"))
        except Exception as exc:
            raise KeyEncryptionError(
                "Invalid MASTER_ENCRYPTION_KEY format (must be a valid Fernet key)."
            ) from exc

    @staticmethod
    def generate_key() -> str:
        return Fernet.generate_key().decode("utf-8")

    def encrypt(self, plaintext: str) -> str:
        if not plaintext:
            raise KeyEncryptionError("Cannot encrypt an empty secret.")
        return self._fernet.encrypt(plaintext.encode("utf-8")).decode("utf-8")

    def decrypt(self, ciphertext: str) -> str:
        try:
            return self._fernet.decrypt(ciphertext.encode("utf-8")).decode("utf-8")
        except InvalidToken as exc:
            raise KeyEncryptionError(
                "Failed to decrypt stored vanity key. Check MASTER_ENCRYPTION_KEY matches."
            ) from exc


def normalize_private_key(raw_key: str) -> str:
    """Validates and normalizes a 32-byte hex private key to 0x-prefixed lowercase hex."""
    key = raw_key.strip()
    if key.startswith(("0x", "0X")):
        key = key[2:]
    if len(key) != 64:
        raise ValueError("Private key must be 32 bytes (64 hex characters).")
    try:
        int(key, 16)
    except ValueError as exc:
        raise ValueError("Private key contains non-hex characters.") from exc
    return "0x" + key.lower()


def _share_tag(privkey_bytes: bytes) -> str:
    """Returns a 4-byte SHA-256 tag so mismatched 2-of-2 shares fail cleanly."""
    return hashlib.sha256(b"druhst-2of2:" + privkey_bytes).hexdigest()[:8]


def split_secret_2of2(private_key_hex: str) -> tuple[str, str]:
    """
    Splits a private key into two information-theoretically secure 2-of-2 shares (XOR pad).
    Neither share alone reveals any information about the private key.
    Combining both shares recovers the exact private key.

    Format:
      druhst1:<tag>:<64-hex-bytes>
      druhst2:<tag>:<64-hex-bytes>
    """
    norm = normalize_private_key(private_key_hex)
    secret = bytes.fromhex(norm[2:])
    pad = os.urandom(32)
    other = bytes(a ^ b for a, b in zip(secret, pad))
    tag = _share_tag(secret)
    return f"druhst1:{tag}:{pad.hex()}", f"druhst2:{tag}:{other.hex()}"


def combine_secret_2of2(share_one: str, share_two: str) -> str:
    """Recombines two matching Druhst 2-of-2 shares into a normalized private key."""
    def _parse(raw: str) -> tuple[str, str, bytes]:
        parts = raw.strip().split(":")
        if len(parts) != 3 or parts[0] not in ("druhst1", "druhst2"):
            raise ValueError("Invalid share format. Expected druhst1:<tag>:<hex> or druhst2:<tag>:<hex>.")
        tag = parts[1].lower()
        data = bytes.fromhex(parts[2])
        if len(data) != 32:
            raise ValueError("Share payload must be 32 bytes.")
        return parts[0], tag, data

    label_a, tag_a, data_a = _parse(share_one)
    label_b, tag_b, data_b = _parse(share_two)
    if label_a == label_b:
        raise ValueError("Provide one druhst1 share and one druhst2 share.")
    if tag_a != tag_b:
        raise ValueError("Share tags do not match — these shares belong to different wallets.")

    secret = bytes(a ^ b for a, b in zip(data_a, data_b))
    if _share_tag(secret) != tag_a:
        raise ValueError("Share integrity check failed (corrupted share).")
    return "0x" + secret.hex()
