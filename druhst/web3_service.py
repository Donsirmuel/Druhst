from __future__ import annotations

from dataclasses import dataclass
from decimal import Decimal, InvalidOperation
from typing import Any, Dict, Optional

from eth_account import Account
from eth_utils import to_checksum_address
from web3 import Web3
from web3.middleware import ExtraDataToPOAMiddleware

ERC20_ABI = [
    {
        "constant": True,
        "inputs": [{"name": "account", "type": "address"}],
        "name": "balanceOf",
        "outputs": [{"name": "", "type": "uint256"}],
        "type": "function",
    },
    {
        "constant": True,
        "inputs": [],
        "name": "decimals",
        "outputs": [{"name": "", "type": "uint8"}],
        "type": "function",
    },
    {
        "constant": True,
        "inputs": [],
        "name": "symbol",
        "outputs": [{"name": "", "type": "string"}],
        "type": "function",
    },
    {
        "constant": False,
        "inputs": [
            {"name": "to", "type": "address"},
            {"name": "amount", "type": "uint256"},
        ],
        "name": "transfer",
        "outputs": [{"name": "", "type": "bool"}],
        "type": "function",
    },
]


@dataclass(frozen=True)
class TxResult:
    tx_hash: str
    block_number: int
    status: int
    gas_used: int
    amount_wei: int


def parse_amount_to_units(amount_str: str, decimals: int) -> int:
    try:
        dec = Decimal(amount_str.strip())
    except InvalidOperation as exc:
        raise ValueError(f"Invalid amount '{amount_str}'.") from exc
    if dec <= 0:
        raise ValueError("Amount must be greater than zero.")
    scale = Decimal(10) ** decimals
    scaled = dec * scale
    if scaled != int(scaled):
        raise ValueError(f"Amount '{amount_str}' has more than {decimals} decimal places.")
    return int(scaled)


def format_units(amount_wei: int, decimals: int, max_places: int = 8) -> str:
    value = Decimal(amount_wei) / (Decimal(10) ** decimals)
    quant = f"{value:.{max_places}f}".rstrip("0").rstrip(".")
    return quant or "0"


def explorer_base_url(chain_id: int) -> str:
    if chain_id == 56:
        return "https://bscscan.com"
    if chain_id == 97:
        return "https://testnet.bscscan.com"
    return "https://bscscan.com"


class DruhstWeb3Service:
    """Synchronous Web3 client for BSC Central Wallet & EOA vanity wallets."""

    def __init__(
        self,
        rpc_url: str,
        chain_id: int,
        token_addresses: Optional[Dict[str, str]] = None,
    ) -> None:
        self.rpc_url = rpc_url
        self.chain_id = chain_id
        self.w3 = Web3(Web3.HTTPProvider(rpc_url, request_kwargs={"timeout": 30}))
        self.w3.middleware_onion.inject(ExtraDataToPOAMiddleware, layer=0)
        self.token_addresses = {
            k.upper(): to_checksum_address(v) for k, v in (token_addresses or {}).items()
        }

    def _token_contract(self, token_address: str):
        return self.w3.eth.contract(address=to_checksum_address(token_address), abi=ERC20_ABI)

    def get_chain_info(self) -> Dict[str, Any]:
        return {
            "connected": self.w3.is_connected(),
            "chain_id": self.w3.eth.chain_id,
            "block_number": self.w3.eth.block_number,
            "gas_price_gwei": str(self.w3.from_wei(self.w3.eth.gas_price, "gwei")),
        }

    def resolve_token(self, symbol_or_address: str) -> tuple[str, str, int]:
        raw = symbol_or_address.strip()
        if raw.upper() in self.token_addresses:
            addr = self.token_addresses[raw.upper()]
        elif Web3.is_address(raw):
            addr = to_checksum_address(raw)
        else:
            raise ValueError(
                f"Unknown token '{symbol_or_address}'. Configure in TOKEN_ADDRESSES_JSON "
                "or pass the BEP-20 contract address."
            )
        contract = self._token_contract(addr)
        decimals = int(contract.functions.decimals().call())
        try:
            symbol = str(contract.functions.symbol().call()).upper()
        except Exception:
            symbol = raw.upper()
        return symbol, addr, decimals

    def get_bnb_balance_wei(self, address: str) -> int:
        return int(self.w3.eth.get_balance(to_checksum_address(address)))

    def get_token_balance_wei(self, token_address: str, address: str) -> int:
        return int(
            self._token_contract(token_address).functions.balanceOf(to_checksum_address(address)).call()
        )

    def get_wallet_snapshot(self, address: str) -> Dict[str, Any]:
        checksum = to_checksum_address(address)
        bnb_wei = self.get_bnb_balance_wei(checksum)
        tokens: Dict[str, Dict[str, Any]] = {}
        for sym, tok_addr in self.token_addresses.items():
            try:
                resolved_sym, resolved_addr, decimals = self.resolve_token(tok_addr)
                bal_wei = self.get_token_balance_wei(resolved_addr, checksum)
                tokens[resolved_sym] = {
                    "address": resolved_addr,
                    "decimals": decimals,
                    "balance_wei": bal_wei,
                    "balance_human": format_units(bal_wei, decimals),
                }
            except Exception as exc:
                tokens[sym] = {"address": tok_addr, "error": str(exc)}
        return {
            "address": checksum,
            "bnb_wei": bnb_wei,
            "bnb_human": format_units(bnb_wei, 18),
            "tokens": tokens,
        }

    def send_bnb(
        self,
        from_private_key: str,
        to_address: str,
        amount_wei: Optional[int] = None,
        send_all: bool = False,
    ) -> TxResult:
        sender = Account.from_key(from_private_key)
        dest = to_checksum_address(to_address)
        gas_price = self.w3.eth.gas_price
        balance = self.get_bnb_balance_wei(sender.address)

        # Estimate gas safely (21000 for EOA, higher if destination is a contract)
        if len(self.w3.eth.get_code(dest)) == 0:
            gas_limit = 21_000
        else:
            probe_val = 1 if send_all else (amount_wei or 0)
            gas_limit = int(
                self.w3.eth.estimate_gas({"from": sender.address, "to": dest, "value": probe_val})
                * 1.25
            )
        fee_wei = gas_limit * gas_price

        if send_all:
            if balance <= fee_wei:
                raise ValueError(
                    f"BNB balance ({format_units(balance, 18)}) is not enough to cover gas fee "
                    f"({format_units(fee_wei, 18)} BNB)."
                )
            value = balance - fee_wei
        else:
            if amount_wei is None or amount_wei <= 0:
                raise ValueError("amount_wei must be positive when send_all is False.")
            if balance < amount_wei + fee_wei:
                raise ValueError(
                    f"Insufficient BNB on {sender.address}. Have {format_units(balance, 18)}, "
                    f"need {format_units(amount_wei + fee_wei, 18)} (including gas)."
                )
            value = amount_wei

        tx = {
            "chainId": self.chain_id,
            "nonce": self.w3.eth.get_transaction_count(sender.address, "pending"),
            "to": dest,
            "value": value,
            "gas": gas_limit,
            "gasPrice": gas_price,
        }
        signed = sender.sign_transaction(tx)
        tx_hash_bytes = self.w3.eth.send_raw_transaction(signed.raw_transaction)
        receipt = self.w3.eth.wait_for_transaction_receipt(tx_hash_bytes, timeout=180)
        return TxResult(
            tx_hash="0x" + tx_hash_bytes.hex().removeprefix("0x"),
            block_number=int(receipt["blockNumber"]),
            status=int(receipt["status"]),
            gas_used=int(receipt["gasUsed"]),
            amount_wei=value,
        )

    def send_token(
        self,
        from_private_key: str,
        token_address: str,
        to_address: str,
        amount_wei: Optional[int] = None,
        send_all: bool = False,
    ) -> TxResult:
        sender = Account.from_key(from_private_key)
        tok_addr = to_checksum_address(token_address)
        dest = to_checksum_address(to_address)
        contract = self._token_contract(tok_addr)

        tok_balance = int(contract.functions.balanceOf(sender.address).call())
        if send_all:
            if tok_balance <= 0:
                raise ValueError(f"Zero token balance on {sender.address}.")
            value = tok_balance
        else:
            if amount_wei is None or amount_wei <= 0:
                raise ValueError("amount_wei must be positive when send_all is False.")
            if tok_balance < amount_wei:
                raise ValueError(
                    f"Insufficient token balance on {sender.address} "
                    f"(have {tok_balance} base units, need {amount_wei})."
                )
            value = amount_wei

        gas_price = self.w3.eth.gas_price
        tx = contract.functions.transfer(dest, value).build_transaction(
            {
                "from": sender.address,
                "chainId": self.chain_id,
                "nonce": self.w3.eth.get_transaction_count(sender.address, "pending"),
                "gasPrice": gas_price,
            }
        )
        # Ensure gas is buffered and sender can cover gas in BNB
        estimated = self.w3.eth.estimate_gas(tx)
        tx["gas"] = int(estimated * 1.25)
        fee_wei = tx["gas"] * gas_price
        bnb_balance = self.get_bnb_balance_wei(sender.address)
        if bnb_balance < fee_wei:
            raise ValueError(
                f"Insufficient BNB for gas on {sender.address}. Have {format_units(bnb_balance, 18)} BNB, "
                f"need ~{format_units(fee_wei, 18)} BNB. Fund gas from Central wallet first."
            )

        signed = sender.sign_transaction(tx)
        tx_hash_bytes = self.w3.eth.send_raw_transaction(signed.raw_transaction)
        receipt = self.w3.eth.wait_for_transaction_receipt(tx_hash_bytes, timeout=180)
        return TxResult(
            tx_hash="0x" + tx_hash_bytes.hex().removeprefix("0x"),
            block_number=int(receipt["blockNumber"]),
            status=int(receipt["status"]),
            gas_used=int(receipt["gasUsed"]),
            amount_wei=value,
        )
