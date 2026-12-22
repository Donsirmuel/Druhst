from __future__ import annotations

import time
from pathlib import Path

import pytest
from eth_account import Account

from druhst.crypto_store import (
    KeyEncryptionError,
    SecretCipher,
    combine_secret_2of2,
    normalize_private_key,
    split_secret_2of2,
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


def test_2of2_split_and_combine() -> None:
    acct_a = Account.create()
    pk_a = "0x" + acct_a.key.hex().removeprefix("0x")
    s1, s2 = split_secret_2of2(pk_a)
    assert s1.startswith("druhst1:")
    assert s2.startswith("druhst2:")
    assert combine_secret_2of2(s1, s2) == normalize_private_key(pk_a)
    # Order-independent
    assert combine_secret_2of2(s2, s1) == normalize_private_key(pk_a)

    # Duplicate label rejected
    with pytest.raises(ValueError, match="one druhst1"):
        combine_secret_2of2(s1, s1)

    # Mismatched shares rejected
    acct_b = Account.create()
    _, b2 = split_secret_2of2("0x" + acct_b.key.hex().removeprefix("0x"))
    with pytest.raises(ValueError, match="tags do not match"):
        combine_secret_2of2(s1, b2)

    # Corrupted share rejected
    prefix, tag, data = s2.split(":")
    flipped = hex(int(data[:2], 16) ^ 0xFF)[2:].zfill(2) + data[2:]
    with pytest.raises(ValueError, match="integrity"):
        combine_secret_2of2(s1, f"{prefix}:{tag}:{flipped}")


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
    acct = Account.create()
    enc = cipher.encrypt("0x" + acct.key.hex().removeprefix("0x"))
    now = int(time.time())

    w = await db.create_wallet(
        label="deal_001",
        address=acct.address,
        encrypted_private_key=enc,
        prefix="d7",
        suffix="57",
        expires_at=now - 10,  # already past expiry for test
        auto_sweep_on_expiry=False,
        created_by=99,
    )
    assert (await db.get_wallet("DEAL_001")).id == w.id
    assert (await db.get_wallet(acct.address)).id == w.id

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
        to_address=acct.address,
        tx_hash="0x" + "bb" * 32,
        status="confirmed",
        created_by=99,
    )
    assert tx_id == 1
    txs = await db.list_transactions(wallet_id=w.id)
    assert len(txs) == 1 and txs[0].amount_human == "0.01"
