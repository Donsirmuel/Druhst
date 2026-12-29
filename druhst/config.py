from __future__ import annotations

import json
import os
from dataclasses import dataclass, field
from pathlib import Path
from typing import Dict, FrozenSet

from dotenv import load_dotenv


def _parse_admin_ids(raw: str) -> FrozenSet[int]:
    ids = set()
    for part in raw.split(","):
        item = part.strip()
        if item:
            ids.add(int(item))
    return frozenset(ids)


def _parse_tokens(raw: str) -> Dict[str, str]:
    raw = raw.strip()
    if not raw:
        return {}
    data = json.loads(raw)
    if not isinstance(data, dict):
        raise ValueError("TOKEN_ADDRESSES_JSON must be a JSON object mapping symbol -> address")
    return {str(k).upper(): str(v) for k, v in data.items()}


@dataclass(frozen=True)
class Settings:
    telegram_bot_token: str
    admin_user_ids: FrozenSet[int]
    bsc_rpc_url: str
    bsc_chain_id: int
    central_wallet_private_key: str
    master_encryption_key: str
    token_addresses: Dict[str, str] = field(default_factory=dict)
    default_vanity_prefix: str = "d7"
    default_vanity_suffix: str = "57"
    default_wallet_ttl_days: float = 3.0
    expiry_check_interval_seconds: int = 60
    credit_check_interval_seconds: int = 20
    database_path: Path = Path("data/druhst.db")

    @classmethod
    def from_env(cls, env_path: str | Path | None = None) -> "Settings":
        load_dotenv(dotenv_path=env_path)
        return cls(
            telegram_bot_token=os.getenv("TELEGRAM_BOT_TOKEN", "").strip(),
            admin_user_ids=_parse_admin_ids(os.getenv("ADMIN_USER_IDS", "")),
            bsc_rpc_url=os.getenv(
                "BSC_RPC_URL", "https://data-seed-prebsc-1-s1.bnbchain.org:8545"
            ).strip(),
            bsc_chain_id=int(os.getenv("BSC_CHAIN_ID", "97")),
            central_wallet_private_key=os.getenv("CENTRAL_WALLET_PRIVATE_KEY", "").strip(),
            master_encryption_key=os.getenv("MASTER_ENCRYPTION_KEY", "").strip(),
            token_addresses=_parse_tokens(os.getenv("TOKEN_ADDRESSES_JSON", "")),
            default_vanity_prefix=os.getenv("DEFAULT_VANITY_PREFIX", "d7").strip().lower(),
            default_vanity_suffix=os.getenv("DEFAULT_VANITY_SUFFIX", "57").strip().lower(),
            default_wallet_ttl_days=float(os.getenv("DEFAULT_WALLET_TTL_DAYS", "3")),
            expiry_check_interval_seconds=int(os.getenv("EXPIRY_CHECK_INTERVAL_SECONDS", "60")),
            credit_check_interval_seconds=int(os.getenv("CREDIT_CHECK_INTERVAL_SECONDS", "20")),
            database_path=Path(os.getenv("DATABASE_PATH", "data/druhst.db")),
        )

    def validate_for_bot(self) -> None:
        if not self.telegram_bot_token:
            raise ValueError("TELEGRAM_BOT_TOKEN is required in .env.")
        if not self.admin_user_ids:
            raise ValueError("ADMIN_USER_IDS must contain at least one numeric Telegram user ID.")
        if not self.central_wallet_private_key:
            raise ValueError("CENTRAL_WALLET_PRIVATE_KEY is required in .env.")
        if not self.master_encryption_key:
            raise ValueError(
                "MASTER_ENCRYPTION_KEY is required in .env to encrypt vanity wallet keys at rest."
            )
        if not self.bsc_rpc_url:
            raise ValueError("BSC_RPC_URL is required in .env.")
