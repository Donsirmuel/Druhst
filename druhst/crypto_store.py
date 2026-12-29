from __future__ import annotations

from dataclasses import dataclass

from cryptography.fernet import Fernet, InvalidToken
from eth_account import Account

# Enable eth-account's standard BIP-39 HD wallet helpers (m/44'/60'/0'/0/0).
Account.enable_unaudited_hdwallet_features()

DEFAULT_DERIVATION_PATH = "m/44'/60'/0'/0/0"


class KeyEncryptionError(RuntimeError):
    """Raised when encrypting, decrypting, or validating sensitive wallet keys fails."""


@dataclass(frozen=True)
class StandardWalletMaterial:
    address: str
    private_key_hex: str
    key_type: str  # "mnemonic" | "hex"
    mnemonic: str | None = None
    derivation_path: str | None = None


class SecretCipher:
    """Encrypts and decrypts wallet private keys and BIP-39 mnemonics at rest using Fernet."""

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
                "Failed to decrypt stored wallet secret. Check MASTER_ENCRYPTION_KEY matches."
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


def normalize_mnemonic(raw_mnemonic: str) -> str:
    """Collapses whitespace and lowercases a BIP-39 mnemonic phrase."""
    words = raw_mnemonic.strip().lower().split()
    if len(words) not in (12, 15, 18, 21, 24):
        raise ValueError("BIP-39 mnemonic must contain 12, 15, 18, 21, or 24 words.")
    return " ".join(words)


def generate_mnemonic_wallet(
    num_words: int = 12,
    account_path: str = DEFAULT_DERIVATION_PATH,
) -> StandardWalletMaterial:
    """Generates a standard BIP-39 mnemonic wallet and its derived hex private key."""
    if num_words not in (12, 15, 18, 21, 24):
        raise ValueError("num_words must be 12, 15, 18, 21, or 24.")
    account, mnemonic = Account.create_with_mnemonic(
        num_words=num_words,
        account_path=account_path,
    )
    priv_hex = normalize_private_key(account.key.hex())
    return StandardWalletMaterial(
        address=account.address,
        private_key_hex=priv_hex,
        key_type="mnemonic",
        mnemonic=mnemonic,
        derivation_path=account_path,
    )


def wallet_from_mnemonic(
    raw_mnemonic: str,
    account_path: str = DEFAULT_DERIVATION_PATH,
) -> StandardWalletMaterial:
    """Derives an EVM/BSC wallet from an existing BIP-39 mnemonic phrase."""
    mnemonic = normalize_mnemonic(raw_mnemonic)
    try:
        account = Account.from_mnemonic(mnemonic, account_path=account_path)
    except Exception as exc:
        raise ValueError(f"Invalid BIP-39 mnemonic phrase: {exc}") from exc
    priv_hex = normalize_private_key(account.key.hex())
    return StandardWalletMaterial(
        address=account.address,
        private_key_hex=priv_hex,
        key_type="mnemonic",
        mnemonic=mnemonic,
        derivation_path=account_path,
    )


def wallet_from_private_key(raw_key: str) -> StandardWalletMaterial:
    """Validates a single hexadecimal private key and returns its BSC address."""
    priv_hex = normalize_private_key(raw_key)
    account = Account.from_key(priv_hex)
    return StandardWalletMaterial(
        address=account.address,
        private_key_hex=priv_hex,
        key_type="hex",
    )


def parse_key_or_mnemonic(
    raw_input: str,
    account_path: str = DEFAULT_DERIVATION_PATH,
) -> StandardWalletMaterial:
    """Accepts either a BIP-39 mnemonic phrase or a single hexadecimal private key."""
    cleaned = raw_input.strip()
    if not cleaned:
        raise ValueError("Provide a BIP-39 mnemonic phrase or a 64-character hex private key.")
    if " " in cleaned:
        return wallet_from_mnemonic(cleaned, account_path=account_path)
    return wallet_from_private_key(cleaned)
