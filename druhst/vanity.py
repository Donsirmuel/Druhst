from __future__ import annotations

import math
import os
import re
import time
from concurrent.futures import ProcessPoolExecutor, as_completed
from dataclasses import dataclass
from typing import Optional

from coincurve import PublicKey
from eth_account import Account
from eth_utils import keccak, to_checksum_address

_HEX_RE = re.compile(r"^[0-9a-fA-F]*$")

# secp256k1 group order
_SECP256K1_N = 0xFFFFFFFFFFFFFFFFFFFFFFFFFFFFFFFEBAAEDCE6AF48A03BBFD25E8CD0364141

# Safety cap for interactive mining in Telegram chat (each extra char is 16x slower).
MAX_INTERACTIVE_HEX_CHARS = 6


@dataclass(frozen=True)
class VanityWalletResult:
    address: str
    private_key_hex: str
    prefix: str
    suffix: str
    attempts: int
    elapsed_seconds: float


def normalize_hex_pattern(pattern: str, field_name: str = "pattern") -> str:
    cleaned = pattern.strip().lower()
    if cleaned.startswith("0x"):
        cleaned = cleaned[2:]
    if not _HEX_RE.match(cleaned):
        raise ValueError(
            f"Invalid {field_name}: '{pattern}'. "
            "BSC addresses only use hexadecimal characters (0-9, a-f)."
        )
    return cleaned


def estimate_expected_attempts(prefix: str, suffix: str) -> int:
    total = len(prefix) + len(suffix)
    return 16**total if total > 0 else 1


def _random_scalar() -> int:
    while True:
        val = int.from_bytes(os.urandom(32), "big")
        if 1 <= val < _SECP256K1_N - 100_000_000:
            return val


def _mine_eoa_chunk(
    prefix: str,
    suffix: str,
    max_attempts: int,
) -> Optional[tuple[bytes, bytes, int]]:
    """
    Fast EOA vanity search using C-backed coincurve (libsecp256k1) point addition:
    starts at a cryptographically random private key k and steps P <- P + G per attempt.
    """
    start_k = _random_scalar()
    k_bytes = start_k.to_bytes(32, "big")
    pub = PublicKey.from_secret(k_bytes)
    gen_point = PublicKey.from_secret((1).to_bytes(32, "big"))

    check_prefix = bool(prefix)
    check_suffix = bool(suffix)

    # First check initial key
    for i in range(max_attempts):
        if i > 0:
            pub = pub.combine([gen_point])
        uncompressed = pub.format(compressed=False)[1:]  # 64 raw bytes (X || Y)
        addr_bytes = keccak(uncompressed)[12:]
        addr_hex = addr_bytes.hex()
        if check_prefix and not addr_hex.startswith(prefix):
            continue
        if check_suffix and not addr_hex.endswith(suffix):
            continue
        found_k = (start_k + i) % _SECP256K1_N
        if found_k == 0:
            continue
        return found_k.to_bytes(32, "big"), addr_bytes, i + 1
    return None


def generate_vanity_wallet(
    prefix: str = "",
    suffix: str = "",
    max_attempts: Optional[int] = None,
    workers: int = 1,
) -> VanityWalletResult:
    """
    Generates a real BSC EOA vanity wallet (address + private key) matching `prefix`
    and `suffix` (hex characters, case-insensitive, without 0x).
    """
    norm_prefix = normalize_hex_pattern(prefix, "prefix")
    norm_suffix = normalize_hex_pattern(suffix, "suffix")
    total_chars = len(norm_prefix) + len(norm_suffix)

    if total_chars > MAX_INTERACTIVE_HEX_CHARS:
        raise ValueError(
            f"Combined prefix + suffix length ({total_chars}) exceeds the interactive safety cap "
            f"({MAX_INTERACTIVE_HEX_CHARS} hex chars). Keep total length <= 5 for fast chat creation."
        )

    expected = estimate_expected_attempts(norm_prefix, norm_suffix)
    if max_attempts is None:
        max_attempts = max(10_000, min(20_000_000, expected * 12))

    start = time.perf_counter()

    if workers <= 1 or max_attempts < 25_000:
        hit = _mine_eoa_chunk(norm_prefix, norm_suffix, max_attempts)
        elapsed = time.perf_counter() - start
        if hit is None:
            raise TimeoutError(
                f"No vanity wallet found for prefix='{norm_prefix}' suffix='{norm_suffix}' "
                f"within {max_attempts:,} attempts ({elapsed:.2f}s)."
            )
        priv_bytes, addr_bytes, attempts = hit
    else:
        per_worker = math.ceil(max_attempts / workers)
        total_attempts = 0
        hit = None
        with ProcessPoolExecutor(max_workers=workers) as pool:
            futures = [pool.submit(_mine_eoa_chunk, norm_prefix, norm_suffix, per_worker) for _ in range(workers)]
            for fut in as_completed(futures):
                result = fut.result()
                if result is not None:
                    priv_bytes, addr_bytes, attempts = result
                    attempts = total_attempts + attempts
                    for other in futures:
                        other.cancel()
                    hit = (priv_bytes, addr_bytes, attempts)
                    break
                total_attempts += per_worker
        elapsed = time.perf_counter() - start
        if hit is None:
            raise TimeoutError(
                f"No vanity wallet found for prefix='{norm_prefix}' suffix='{norm_suffix}' "
                f"within {total_attempts:,} attempts ({elapsed:.2f}s)."
            )
        priv_bytes, addr_bytes, attempts = hit

    priv_hex = "0x" + priv_bytes.hex()
    checksum_addr = to_checksum_address(addr_bytes)

    # Sanity-verify derived key produces the exact same address via eth-account
    derived = Account.from_key(priv_hex).address
    if derived != checksum_addr:
        raise RuntimeError(f"Key/address derivation mismatch: {derived} != {checksum_addr}")

    return VanityWalletResult(
        address=checksum_addr,
        private_key_hex=priv_hex,
        prefix=norm_prefix,
        suffix=norm_suffix,
        attempts=attempts,
        elapsed_seconds=elapsed,
    )
