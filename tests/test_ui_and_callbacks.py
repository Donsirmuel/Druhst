from __future__ import annotations

import re
import time

from telegram import InlineKeyboardMarkup

from druhst.db import TxLedgerRecord, VanityWalletRecord
from druhst.handlers import BOT_COMMANDS
from druhst.ui import (
    admin_home_card,
    admin_home_kb,
    asset_picker_kb,
    branding_kb,
    history_card,
    history_kb,
    public_home_card,
    public_home_kb,
    public_info_card,
    settings_kb,
    verify_card,
    verify_kb,
    wallet_detail_card,
    wallet_detail_kb,
    wallet_list_kb,
    wallet_more_kb,
)


def _assert_valid_callbacks(markup: InlineKeyboardMarkup) -> None:
    for row in markup.inline_keyboard:
        for btn in row:
            if btn.callback_data is not None:
                assert 1 <= len(btn.callback_data.encode("utf-8")) <= 64, (
                    f"Invalid callback_data length: {btn.callback_data!r}"
                )
            else:
                assert btn.url is not None


def _sample_wallet(idx: int = 1, status: str = "active") -> VanityWalletRecord:
    return VanityWalletRecord(
        id=idx,
        label=f"deal_{idx:03d}",
        address="0xd72dBa1152755cA13a7fB785Bb284b793C18d957",
        encrypted_private_key="enc",
        prefix="d7",
        suffix="57",
        status=status,
        expires_at=int(time.time()) + 86_400 * 3,
        auto_sweep_on_expiry=False,
        default_destination=None,
        party_a_label=None,
        party_b_label=None,
        expiry_notified=False,
        created_by=1,
        created_at=int(time.time()),
    )


def _sample_tx(idx: int = 1) -> TxLedgerRecord:
    return TxLedgerRecord(
        id=idx,
        wallet_id=1,
        kind="fund_bnb",
        token_symbol="BNB",
        token_address=None,
        amount_wei="10000000000000000",
        amount_human="0.01",
        from_address="0x1111111111111111111111111111111111111111",
        to_address="0xd72dBa1152755cA13a7fB785Bb284b793C18d957",
        tx_hash="0x" + "aa" * 32,
        status="confirmed",
        created_by=1,
        created_at=int(time.time()) - 120,
    )


def test_all_keyboards_have_valid_callback_data() -> None:
    wallets = [_sample_wallet(i) for i in range(1, 15)]
    w = wallets[0]

    _assert_valid_callbacks(public_home_kb())
    _assert_valid_callbacks(admin_home_kb())
    _assert_valid_callbacks(settings_kb())
    _assert_valid_callbacks(wallet_detail_kb(w, 97))
    _assert_valid_callbacks(wallet_more_kb(w))
    assert len(admin_home_kb().inline_keyboard) == 2  # ultra-clean 4-button home grid
    _assert_valid_callbacks(verify_kb(w, 97, is_admin=True))
    _assert_valid_callbacks(verify_kb(w, 97, is_admin=False))
    _assert_valid_callbacks(asset_picker_kb(w.id, ["USDT", "USDC"], "f:a", f"w:view:{w.id}"))
    _assert_valid_callbacks(asset_picker_kb(w.id, ["USDT", "USDC"], "s:a", f"w:view:{w.id}"))
    _assert_valid_callbacks(branding_kb("d7", "57"))
    _assert_valid_callbacks(history_kb(20, 1))

    for mode in ("view", "fund", "send", "sweep"):
        kb = wallet_list_kb(wallets, "all", page=1, mode=mode)
        _assert_valid_callbacks(kb)


def test_cards_include_anti_poison_warning_and_content() -> None:
    w = _sample_wallet(1)
    snap = {
        "bnb_human": "0.25",
        "tokens": {"USDT": {"balance_human": "150"}},
    }
    for card in (
        public_home_card(97),
        public_info_card(),
        wallet_detail_card(w, 97, snap=snap),
        verify_card(w, 97, snap=snap),
    ):
        assert "address poisoning" in card.lower()

    home = admin_home_card(
        chain_id=97,
        central_address="0x1111111111111111111111111111111111111111",
        central_bnb="1.5",
        prefix="d7",
        suffix="57",
        active_cnt=3,
        expired_cnt=1,
        closed_cnt=2,
    )
    assert "Druhst" in home and "1.5 BNB" in home and "0x1111…1111" in home

    hist = history_card([_sample_tx(i) for i in range(1, 9)], 97, page=0)
    assert "Page 1/2" in hist and "FUND BNB" in hist


def test_bot_commands_valid_for_telegram() -> None:
    pat = re.compile(r"^[a-z0-9_]{1,32}$")
    for cmd in BOT_COMMANDS:
        assert pat.match(cmd.command), f"Invalid command name: {cmd.command}"
        assert 3 <= len(cmd.description) <= 256
