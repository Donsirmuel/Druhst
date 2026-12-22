from __future__ import annotations

import pytest
from eth_account import Account

from druhst.vanity import (
    estimate_expected_attempts,
    generate_vanity_wallet,
    normalize_hex_pattern,
)


def test_normalize_hex_pattern() -> None:
    assert normalize_hex_pattern("0xD7") == "d7"
    assert normalize_hex_pattern("  57 ") == "57"
    assert normalize_hex_pattern("") == ""
    with pytest.raises(ValueError, match="hexadecimal"):
        normalize_hex_pattern("dr")


def test_estimate_expected_attempts() -> None:
    assert estimate_expected_attempts("", "") == 1
    assert estimate_expected_attempts("d7", "57") == 65_536


def test_generate_vanity_wallet_single_worker() -> None:
    res = generate_vanity_wallet(prefix="d7", suffix="5", workers=1)
    lower = res.address.lower().removeprefix("0x")
    assert lower.startswith("d7")
    assert lower.endswith("5")
    assert Account.from_key(res.private_key_hex).address == res.address


def test_generate_vanity_wallet_multi_worker() -> None:
    res = generate_vanity_wallet(prefix="ab", suffix="c", workers=2)
    lower = res.address.lower().removeprefix("0x")
    assert lower.startswith("ab")
    assert lower.endswith("c")
    assert Account.from_key(res.private_key_hex).address == res.address


def test_generate_vanity_wallet_cap() -> None:
    with pytest.raises(ValueError, match="safety cap"):
        generate_vanity_wallet(prefix="dead", suffix="beef")
