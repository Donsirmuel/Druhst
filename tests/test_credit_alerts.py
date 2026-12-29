from __future__ import annotations

from pathlib import Path
from types import SimpleNamespace

import pytest
from eth_account import Account

from druhst.crypto_store import SecretCipher
from druhst.db import DruhstDatabase
from druhst.main import check_wallet_for_credits
from druhst.ui import credit_alert_card, credit_alert_kb


class _FakeWeb3:
    def __init__(self) -> None:
        self.token_addresses = {"USDT": "0x2222222222222222222222222222222222222222"}
        self.bnb_wei = 0
        self.tok_wei = 0

    def get_bnb_balance_wei(self, address: str) -> int:
        return self.bnb_wei

    def resolve_token(self, addr: str) -> tuple[str, str, int]:
        return "USDT", addr, 18

    def get_token_balance_wei(self, token_addr: str, address: str) -> int:
        return self.tok_wei


@pytest.mark.asyncio
async def test_credit_detection_and_alert_card(tmp_path: Path) -> None:
    db = DruhstDatabase(tmp_path / "credits.db")
    await db.initialize()
    cipher = SecretCipher(SecretCipher.generate_key())
    acct = Account.create()
    wallet = await db.create_wallet(
        label="alert_deal",
        address=acct.address,
        encrypted_private_key=cipher.encrypt(acct.key.hex()),
        prefix="",
        suffix="",
        expires_at=None,
    )

    fake_w3 = _FakeWeb3()
    app_ctx = SimpleNamespace(db=db, w3=fake_w3)

    # 1. Pre-existing wallet with balance seeds silently (no alert spam on restart)
    fake_w3.bnb_wei = 10**17  # 0.1 BNB
    assert await check_wallet_for_credits(app_ctx, wallet, seed_zero_for_new=False) == []

    # 2. Credit arrives (+0.25 BNB and +50 USDT)
    fake_w3.bnb_wei = 35 * 10**16  # 0.35 BNB
    fake_w3.tok_wei = 50 * 10**18  # 50 USDT
    # Seed USDT baseline first with 0 so next check alerts (like a newly created wallet)
    assert await check_wallet_for_credits(app_ctx, wallet, seed_zero_for_new=True) == [
        ("BNB", "0.25", "0.35"),
        ("USDT", "50", "50"),
    ]

    # 3. Same balances again -> no duplicate alert
    assert await check_wallet_for_credits(app_ctx, wallet, seed_zero_for_new=True) == []

    # 4. Balance drops after send/sweep -> updates silently, then next deposit alerts accurately
    fake_w3.bnb_wei = 5 * 10**16
    assert await check_wallet_for_credits(app_ctx, wallet, seed_zero_for_new=False) == []
    fake_w3.bnb_wei = 15 * 10**16
    assert await check_wallet_for_credits(app_ctx, wallet, seed_zero_for_new=False) == [
        ("BNB", "0.1", "0.15"),
    ]

    # 5. Alert card and keyboard formatting
    card = credit_alert_card(wallet, symbol="BNB", delta_human="0.1", new_balance_human="0.15")
    assert "Wallet Credited!" in card and "+0.1 BNB" in card and "0.15 BNB" in card
    kb = credit_alert_kb(wallet, 97)
    assert len(kb.inline_keyboard) == 2
