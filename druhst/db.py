from __future__ import annotations

import time
from dataclasses import dataclass
from pathlib import Path
from typing import Any, List, Optional

import aiosqlite


@dataclass(frozen=True)
class VanityWalletRecord:
    id: int
    label: str
    address: str
    encrypted_private_key: str
    prefix: str
    suffix: str
    status: str  # active | expired | closed
    expires_at: Optional[int]
    auto_sweep_on_expiry: bool
    default_destination: Optional[str]
    party_a_label: Optional[str]
    party_b_label: Optional[str]
    expiry_notified: bool
    created_by: Optional[int]
    created_at: int
    encrypted_mnemonic: Optional[str] = None
    key_type: str = "hex"  # hex | mnemonic


@dataclass(frozen=True)
class TxLedgerRecord:
    id: int
    wallet_id: int
    kind: str  # fund_bnb | fund_token | send_bnb | send_token | sweep_bnb | sweep_token
    token_symbol: str
    token_address: Optional[str]
    amount_wei: str
    amount_human: str
    from_address: str
    to_address: str
    tx_hash: str
    status: str
    created_by: Optional[int]
    created_at: int


class DruhstDatabase:
    def __init__(self, db_path: Path) -> None:
        self.db_path = Path(db_path)

    async def initialize(self) -> None:
        self.db_path.parent.mkdir(parents=True, exist_ok=True)
        async with aiosqlite.connect(self.db_path) as db:
            await db.executescript(
                """
                PRAGMA journal_mode=WAL;
                PRAGMA foreign_keys=ON;

                CREATE TABLE IF NOT EXISTS settings_kv (
                    key TEXT PRIMARY KEY,
                    value TEXT NOT NULL,
                    updated_at INTEGER NOT NULL
                );

                CREATE TABLE IF NOT EXISTS vanity_wallets (
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    label TEXT NOT NULL UNIQUE,
                    address TEXT NOT NULL UNIQUE,
                    encrypted_private_key TEXT NOT NULL,
                    encrypted_mnemonic TEXT,
                    key_type TEXT NOT NULL DEFAULT 'hex',
                    prefix TEXT NOT NULL DEFAULT '',
                    suffix TEXT NOT NULL DEFAULT '',
                    status TEXT NOT NULL DEFAULT 'active',
                    expires_at INTEGER,
                    auto_sweep_on_expiry INTEGER NOT NULL DEFAULT 0,
                    default_destination TEXT,
                    party_a_label TEXT,
                    party_b_label TEXT,
                    expiry_notified INTEGER NOT NULL DEFAULT 0,
                    created_by INTEGER,
                    created_at INTEGER NOT NULL
                );

                CREATE TABLE IF NOT EXISTS transactions (
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    wallet_id INTEGER NOT NULL,
                    kind TEXT NOT NULL,
                    token_symbol TEXT NOT NULL,
                    token_address TEXT,
                    amount_wei TEXT NOT NULL,
                    amount_human TEXT NOT NULL,
                    from_address TEXT NOT NULL,
                    to_address TEXT NOT NULL,
                    tx_hash TEXT NOT NULL,
                    status TEXT NOT NULL,
                    created_by INTEGER,
                    created_at INTEGER NOT NULL,
                    FOREIGN KEY (wallet_id) REFERENCES vanity_wallets(id)
                );

                CREATE TABLE IF NOT EXISTS audit_logs (
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    admin_id INTEGER,
                    action TEXT NOT NULL,
                    detail TEXT NOT NULL,
                    created_at INTEGER NOT NULL
                );

                CREATE TABLE IF NOT EXISTS wallet_balances (
                    wallet_id INTEGER NOT NULL,
                    asset_key TEXT NOT NULL,
                    balance_wei TEXT NOT NULL,
                    updated_at INTEGER NOT NULL,
                    PRIMARY KEY (wallet_id, asset_key),
                    FOREIGN KEY (wallet_id) REFERENCES vanity_wallets(id)
                );
                """
            )
            # Safe idempotent migration for existing databases
            cur = await db.execute("PRAGMA table_info(vanity_wallets)")
            cols = {row[1] for row in await cur.fetchall()}
            if "encrypted_mnemonic" not in cols:
                await db.execute("ALTER TABLE vanity_wallets ADD COLUMN encrypted_mnemonic TEXT")
            if "key_type" not in cols:
                await db.execute(
                    "ALTER TABLE vanity_wallets ADD COLUMN key_type TEXT NOT NULL DEFAULT 'hex'"
                )
            await db.commit()

    async def set_kv(self, key: str, value: str) -> None:
        now = int(time.time())
        async with aiosqlite.connect(self.db_path) as db:
            await db.execute(
                """
                INSERT INTO settings_kv(key, value, updated_at)
                VALUES (?, ?, ?)
                ON CONFLICT(key) DO UPDATE SET value=excluded.value, updated_at=excluded.updated_at
                """,
                (key, value, now),
            )
            await db.commit()

    async def get_kv(self, key: str) -> Optional[str]:
        async with aiosqlite.connect(self.db_path) as db:
            cur = await db.execute("SELECT value FROM settings_kv WHERE key = ?", (key,))
            row = await cur.fetchone()
            return str(row[0]) if row else None

    def _row_to_wallet(self, row: aiosqlite.Row) -> VanityWalletRecord:
        keys = set(row.keys())
        return VanityWalletRecord(
            id=int(row["id"]),
            label=str(row["label"]),
            address=str(row["address"]),
            encrypted_private_key=str(row["encrypted_private_key"]),
            encrypted_mnemonic=row["encrypted_mnemonic"] if "encrypted_mnemonic" in keys else None,
            key_type=str(row["key_type"]) if "key_type" in keys and row["key_type"] else "hex",
            prefix=str(row["prefix"]),
            suffix=str(row["suffix"]),
            status=str(row["status"]),
            expires_at=int(row["expires_at"]) if row["expires_at"] is not None else None,
            auto_sweep_on_expiry=bool(row["auto_sweep_on_expiry"]),
            default_destination=row["default_destination"],
            party_a_label=row["party_a_label"],
            party_b_label=row["party_b_label"],
            expiry_notified=bool(row["expiry_notified"]),
            created_by=int(row["created_by"]) if row["created_by"] is not None else None,
            created_at=int(row["created_at"]),
        )

    async def create_wallet(
        self,
        *,
        label: str,
        address: str,
        encrypted_private_key: str,
        encrypted_mnemonic: Optional[str] = None,
        key_type: str = "hex",
        prefix: str,
        suffix: str,
        expires_at: Optional[int],
        auto_sweep_on_expiry: bool = False,
        default_destination: Optional[str] = None,
        party_a_label: Optional[str] = None,
        party_b_label: Optional[str] = None,
        created_by: Optional[int] = None,
    ) -> VanityWalletRecord:
        now = int(time.time())
        async with aiosqlite.connect(self.db_path) as db:
            cur = await db.execute(
                """
                INSERT INTO vanity_wallets (
                    label, address, encrypted_private_key, encrypted_mnemonic, key_type,
                    prefix, suffix, status, expires_at, auto_sweep_on_expiry,
                    default_destination, party_a_label, party_b_label, created_by, created_at
                )
                VALUES (?, ?, ?, ?, ?, ?, ?, 'active', ?, ?, ?, ?, ?, ?, ?)
                """,
                (
                    label.strip(),
                    address,
                    encrypted_private_key,
                    encrypted_mnemonic,
                    key_type,
                    prefix,
                    suffix,
                    expires_at,
                    1 if auto_sweep_on_expiry else 0,
                    default_destination,
                    party_a_label,
                    party_b_label,
                    created_by,
                    now,
                ),
            )
            await db.commit()
            wallet_id = int(cur.lastrowid)
        rec = await self.get_wallet_by_id(wallet_id)
        assert rec is not None
        return rec

    async def get_wallet_by_id(self, wallet_id: int) -> Optional[VanityWalletRecord]:
        async with aiosqlite.connect(self.db_path) as db:
            db.row_factory = aiosqlite.Row
            cur = await db.execute("SELECT * FROM vanity_wallets WHERE id = ?", (wallet_id,))
            row = await cur.fetchone()
            return self._row_to_wallet(row) if row else None

    async def get_wallet(self, identifier: str) -> Optional[VanityWalletRecord]:
        ident = identifier.strip()
        async with aiosqlite.connect(self.db_path) as db:
            db.row_factory = aiosqlite.Row
            if ident.startswith("0x") and len(ident) == 42:
                cur = await db.execute(
                    "SELECT * FROM vanity_wallets WHERE lower(address) = lower(?)", (ident,)
                )
            elif ident.isdigit():
                cur = await db.execute("SELECT * FROM vanity_wallets WHERE id = ?", (int(ident),))
            else:
                cur = await db.execute(
                    "SELECT * FROM vanity_wallets WHERE lower(label) = lower(?)", (ident,)
                )
            row = await cur.fetchone()
            return self._row_to_wallet(row) if row else None

    async def list_wallets(
        self, status: Optional[str] = None, limit: int = 50
    ) -> List[VanityWalletRecord]:
        params: List[Any] = []
        where = ""
        if status:
            where = "WHERE status = ?"
            params.append(status)
        params.append(limit)
        async with aiosqlite.connect(self.db_path) as db:
            db.row_factory = aiosqlite.Row
            cur = await db.execute(
                f"SELECT * FROM vanity_wallets {where} ORDER BY id DESC LIMIT ?", params
            )
            rows = await cur.fetchall()
            return [self._row_to_wallet(r) for r in rows]

    async def get_newly_expired_wallets(self, now_ts: Optional[int] = None) -> List[VanityWalletRecord]:
        now = now_ts if now_ts is not None else int(time.time())
        async with aiosqlite.connect(self.db_path) as db:
            db.row_factory = aiosqlite.Row
            cur = await db.execute(
                """
                SELECT * FROM vanity_wallets
                WHERE status = 'active' AND expires_at IS NOT NULL AND expires_at <= ?
                ORDER BY expires_at ASC
                """,
                (now,),
            )
            rows = await cur.fetchall()
            return [self._row_to_wallet(r) for r in rows]

    async def update_wallet_status(
        self, wallet_id: int, status: str, expiry_notified: Optional[bool] = None
    ) -> None:
        async with aiosqlite.connect(self.db_path) as db:
            if expiry_notified is not None:
                await db.execute(
                    "UPDATE vanity_wallets SET status = ?, expiry_notified = ? WHERE id = ?",
                    (status, 1 if expiry_notified else 0, wallet_id),
                )
            else:
                await db.execute(
                    "UPDATE vanity_wallets SET status = ? WHERE id = ?",
                    (status, wallet_id),
                )
            await db.commit()

    async def update_wallet_ttl(self, wallet_id: int, expires_at: int) -> None:
        async with aiosqlite.connect(self.db_path) as db:
            await db.execute(
                "UPDATE vanity_wallets SET expires_at = ?, status = 'active', expiry_notified = 0 WHERE id = ?",
                (expires_at, wallet_id),
            )
            await db.commit()

    async def record_transaction(
        self,
        *,
        wallet_id: int,
        kind: str,
        token_symbol: str,
        token_address: Optional[str],
        amount_wei: int,
        amount_human: str,
        from_address: str,
        to_address: str,
        tx_hash: str,
        status: str,
        created_by: Optional[int] = None,
    ) -> int:
        now = int(time.time())
        async with aiosqlite.connect(self.db_path) as db:
            cur = await db.execute(
                """
                INSERT INTO transactions (
                    wallet_id, kind, token_symbol, token_address,
                    amount_wei, amount_human, from_address, to_address,
                    tx_hash, status, created_by, created_at
                )
                VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                """,
                (
                    wallet_id,
                    kind,
                    token_symbol.upper(),
                    token_address,
                    str(amount_wei),
                    amount_human,
                    from_address,
                    to_address,
                    tx_hash,
                    status,
                    created_by,
                    now,
                ),
            )
            await db.commit()
            return int(cur.lastrowid)

    async def list_transactions(
        self, wallet_id: Optional[int] = None, limit: int = 20
    ) -> List[TxLedgerRecord]:
        params: List[Any] = []
        where = ""
        if wallet_id is not None:
            where = "WHERE wallet_id = ?"
            params.append(wallet_id)
        params.append(limit)
        async with aiosqlite.connect(self.db_path) as db:
            db.row_factory = aiosqlite.Row
            cur = await db.execute(
                f"SELECT * FROM transactions {where} ORDER BY id DESC LIMIT ?", params
            )
            rows = await cur.fetchall()
            return [
                TxLedgerRecord(
                    id=int(r["id"]),
                    wallet_id=int(r["wallet_id"]),
                    kind=str(r["kind"]),
                    token_symbol=str(r["token_symbol"]),
                    token_address=r["token_address"],
                    amount_wei=str(r["amount_wei"]),
                    amount_human=str(r["amount_human"]),
                    from_address=str(r["from_address"]),
                    to_address=str(r["to_address"]),
                    tx_hash=str(r["tx_hash"]),
                    status=str(r["status"]),
                    created_by=int(r["created_by"]) if r["created_by"] is not None else None,
                    created_at=int(r["created_at"]),
                )
                for r in rows
            ]

    async def get_monitored_wallets(self, limit: int = 200) -> List[VanityWalletRecord]:
        """Returns active and expired (non-closed) wallets to monitor for incoming credits."""
        async with aiosqlite.connect(self.db_path) as db:
            db.row_factory = aiosqlite.Row
            cur = await db.execute(
                """
                SELECT * FROM vanity_wallets
                WHERE status IN ('active', 'expired')
                ORDER BY id DESC LIMIT ?
                """,
                (limit,),
            )
            rows = await cur.fetchall()
            return [self._row_to_wallet(r) for r in rows]

    async def get_known_balance(self, wallet_id: int, asset_key: str) -> Optional[int]:
        async with aiosqlite.connect(self.db_path) as db:
            cur = await db.execute(
                "SELECT balance_wei FROM wallet_balances WHERE wallet_id = ? AND asset_key = ?",
                (wallet_id, asset_key),
            )
            row = await cur.fetchone()
            return int(row[0]) if row else None

    async def set_known_balance(self, wallet_id: int, asset_key: str, balance_wei: int) -> None:
        now = int(time.time())
        async with aiosqlite.connect(self.db_path) as db:
            await db.execute(
                """
                INSERT INTO wallet_balances(wallet_id, asset_key, balance_wei, updated_at)
                VALUES (?, ?, ?, ?)
                ON CONFLICT(wallet_id, asset_key) DO UPDATE SET
                    balance_wei=excluded.balance_wei,
                    updated_at=excluded.updated_at
                """,
                (wallet_id, asset_key, str(balance_wei), now),
            )
            await db.commit()

    async def log_audit(self, admin_id: Optional[int], action: str, detail: str) -> None:
        now = int(time.time())
        async with aiosqlite.connect(self.db_path) as db:
            await db.execute(
                "INSERT INTO audit_logs(admin_id, action, detail, created_at) VALUES (?, ?, ?, ?)",
                (admin_id, action, detail, now),
            )
            await db.commit()
