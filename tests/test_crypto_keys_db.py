from __future__ import annotations

import time
from pathlib import Path

import pytest
from eth_account import Account

from druhst.crypto_store import (
    DEFAULT_DERIVATION_PATH,
    KeyEncryptionError,
    SecretCipher,
    generate_mnemonic_wallet,
    normalize_mnemonic,
    normalize_private_key,
    parse_key_or_mnemonic,
    wallet_from_mnemonic,
    wallet_from_private_key,
)
from druhst.db import DruhstDatabase
from druhst.web3_service import format_units, parse_amount_to_units


def test_cipher_roundtrip() -> None:
    cipher = SecretCipher(SecretCipher.generate_key())
    pk = "0x" + "34" * 32
    enc = cipher.encrypt(pk)
    assert enc != pk
    assert cipher.decrypt(enc) == pk

    other = SecretCipher(SecretCipher.generate_key())
    with pytest.raises(KeyEncryptionError):
        other.decrypt(enc)


def test_bip39_mnemonic_and_hex_key_helpers() -> None:
    # Generate 12-word and 24-word BIP-39 mnemonic wallets
    w12 = generate_mnemonic_wallet(num_words=12)
    assert w12.key_type == "mnemonic"
    assert w12.mnemonic is not None and len(w12.mnemonic.split()) == 12
    assert w12.derivation_path == DEFAULT_DERIVATION_PATH
    assert Account.from_key(w12.private_key_hex).address == w12.address

    # Re-derive from mnemonic with messy casing/spacing
    messy = "  " + w12.mnemonic.upper().replace(" ", "   ") + "  "
    recovered = wallet_from_mnemonic(messy)
    assert recovered.address == w12.address
    assert recovered.private_key_hex == w12.private_key_hex

    # Parse detects both mnemonic phrases and single hex private keys
    parsed_mn = parse_key_or_mnemonic(w12.mnemonic)
    assert parsed_mn.key_type == "mnemonic" and parsed_mn.address == w12.address

    parsed_hex = parse_key_or_mnemonic(w12.private_key_hex)
    assert parsed_hex.key_type == "hex" and parsed_hex.address == w12.address

    # 24-word mnemonic works
    w24 = generate_mnemonic_wallet(num_words=24)
    assert w24.mnemonic is not None and len(w24.mnemonic.split()) == 24
    assert wallet_from_private_key(w24.private_key_hex).address == w24.address

    # Invalid inputs raise ValueError
    with pytest.raises(ValueError, match="12, 15, 18, 21, or 24"):
        normalize_mnemonic("one two three")
    with pytest.raises(ValueError, match="Invalid BIP-39"):
        wallet_from_mnemonic("abandon " * 11 + "zzzz")
    with pytest.raises(ValueError, match="64 hex"):
        normalize_private_key("0x1234")


def test_amount_parsing() -> None:
    assert parse_amount_to_units("0.25", 18) == 250_000_000_000_000_000
    assert format_units(250_000_000_000_000_000, 18) == "0.25"
    assert parse_amount_to_units("100.5", 6) == 100_500_000
    assert format_units(100_500_000, 6) == "100.5"
    with pytest.raises(ValueError):
        parse_amount_to_units("0", 18)


@pytest.mark.asyncio
async def test_database_and_expiry_lifecycle(tmp_path: Path) -> None:
    db = DruhstDatabase(tmp_path / "druhst.db")
    await db.initialize()

    cipher = SecretCipher(SecretCipher.generate_key())
    mn_wallet = generate_mnemonic_wallet(num_words=12)
    enc_pk = cipher.encrypt(mn_wallet.private_key_hex)
    enc_mn = cipher.encrypt(mn_wallet.mnemonic or "")
    now = int(time.time())

    w = await db.create_wallet(
        label="deal_001",
        address=mn_wallet.address,
        encrypted_private_key=enc_pk,
        encrypted_mnemonic=enc_mn,
        key_type="mnemonic",
        prefix="",
        suffix="",
        expires_at=now - 10,  # already past expiry for test
        auto_sweep_on_expiry=False,
        created_by=99,
    )
    fetched = await db.get_wallet("DEAL_001")
    assert fetched is not None and fetched.id == w.id
    assert fetched.key_type == "mnemonic"
    assert cipher.decrypt(fetched.encrypted_mnemonic or "") == mn_wallet.mnemonic
    assert (await db.get_wallet(mn_wallet.address)).id == w.id

    expired = await db.get_newly_expired_wallets(now_ts=now)
    assert len(expired) == 1 and expired[0].id == w.id

    # Extending TTL reactivates wallet
    await db.update_wallet_ttl(w.id, now + 86_400)
    assert await db.get_newly_expired_wallets(now_ts=now) == []

    # Record transaction
    tx_id = await db.record_transaction(
        wallet_id=w.id,
        kind="fund_bnb",
        token_symbol="BNB",
        token_address=None,
        amount_wei=10**16,
        amount_human="0.01",
        from_address="0x1111111111111111111111111111111111111111",
        to_address=mn_wallet.address,
        tx_hash="0x" + "bb" * 32,
        status="confirmed",
        created_by=99,
    )
    assert tx_id == 1
    txs = await db.list_transactions(wallet_id=w.id)
    assert len(txs) == 1 and txs[0].amount_human == "0.01"
