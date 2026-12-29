from __future__ import annotations

import asyncio
import logging
import secrets
import time
from typing import Any, Optional

from eth_account import Account
from telegram import BotCommand, InlineKeyboardButton, InlineKeyboardMarkup, Update
from telegram.constants import ParseMode
from telegram.error import BadRequest
from telegram.ext import CallbackQueryHandler, CommandHandler, ContextTypes, MessageHandler, filters
from web3 import Web3

from druhst.config import Settings
from druhst.crypto_store import (
    DEFAULT_DERIVATION_PATH,
    SecretCipher,
    generate_mnemonic_wallet,
    normalize_private_key,
    parse_key_or_mnemonic,
)
from druhst.db import DruhstDatabase, VanityWalletRecord
from druhst.ui import (
    ANTI_POISON_WARNING,
    DIVIDER,
    addr_link,
    admin_home_card,
    admin_home_kb,
    asset_picker_kb,
    branding_kb,
    cancel_kb,
    esc,
    format_expiry,
    format_snapshot_lines,
    history_card,
    history_kb,
    network_badge,
    public_home_card,
    public_home_kb,
    public_info_card,
    settings_kb,
    short_addr,
    status_emoji,
    tx_link,
    verify_card,
    verify_kb,
    wallet_detail_card,
    wallet_detail_kb,
    wallet_list_kb,
    wallet_more_kb,
)
from druhst.vanity import (
    estimate_expected_attempts,
    generate_vanity_wallet,
    normalize_hex_pattern,
)
from druhst.web3_service import (
    DruhstWeb3Service,
    format_units,
    parse_amount_to_units,
)

logger = logging.getLogger(__name__)

BOT_COMMANDS = [
    BotCommand("start", "🛡️ Open Druhst menu"),
    BotCommand("wallets", "👛 View your wallets"),
    BotCommand("create_wallet", "✨ Create a new wallet"),
    BotCommand("verify", "🔍 Verify an address"),
    BotCommand("status", "📊 Network & balance"),
    BotCommand("help", "ℹ️ Quick help"),
]


class DruhstContext:
    """Shared runtime state for DruhstBot handlers."""

    def __init__(
        self,
        settings: Settings,
        db: DruhstDatabase,
        web3_service: DruhstWeb3Service,
        cipher: SecretCipher,
    ) -> None:
        self.settings = settings
        self.db = db
        self.w3 = web3_service
        self.cipher = cipher
        self.central_private_key = normalize_private_key(settings.central_wallet_private_key)
        self.central_address = Account.from_key(self.central_private_key).address

    async def get_vanity_defaults(self) -> tuple[str, str]:
        prefix = await self.db.get_kv("vanity_prefix")
        suffix = await self.db.get_kv("vanity_suffix")
        return (
            prefix if prefix is not None else self.settings.default_vanity_prefix,
            suffix if suffix is not None else self.settings.default_vanity_suffix,
        )

    def decrypt_wallet_key(self, record: VanityWalletRecord) -> str:
        return self.cipher.decrypt(record.encrypted_private_key)

    def decrypt_wallet_mnemonic(self, record: VanityWalletRecord) -> Optional[str]:
        if not record.encrypted_mnemonic:
            return None
        return self.cipher.decrypt(record.encrypted_mnemonic)


def _ctx(context: ContextTypes.DEFAULT_TYPE) -> DruhstContext:
    return context.application.bot_data["ctx"]


def _is_admin(update: Update, app_ctx: DruhstContext) -> bool:
    user = update.effective_user
    return bool(user and user.id in app_ctx.settings.admin_user_ids)


def _is_expired(record: VanityWalletRecord) -> bool:
    return bool(record.expires_at is not None and int(time.time()) >= record.expires_at)


async def _safe_edit(
    target_msg,
    text: str,
    reply_markup: Optional[InlineKeyboardMarkup] = None,
) -> None:
    try:
        await target_msg.edit_text(
            text,
            parse_mode=ParseMode.HTML,
            reply_markup=reply_markup,
            disable_web_page_preview=True,
        )
    except BadRequest as exc:
        if "message is not modified" not in str(exc).lower():
            raise


async def _edit_flow_or_reply(
    update: Update,
    context: ContextTypes.DEFAULT_TYPE,
    text: str,
    reply_markup: Optional[InlineKeyboardMarkup] = None,
) -> Any:
    """Edits the active wizard prompt message if tracked; otherwise sends a fresh message."""
    flow = context.user_data.get("flow") or {}
    chat_id = flow.get("chat_id")
    message_id = flow.get("message_id")
    if chat_id and message_id:
        try:
            await context.bot.edit_message_text(
                chat_id=chat_id,
                message_id=message_id,
                text=text,
                parse_mode=ParseMode.HTML,
                reply_markup=reply_markup,
                disable_web_page_preview=True,
            )
            return None
        except BadRequest as exc:
            if "message is not modified" in str(exc).lower():
                return None
    sent = await update.effective_message.reply_text(
        text,
        parse_mode=ParseMode.HTML,
        reply_markup=reply_markup,
        disable_web_page_preview=True,
    )
    return sent


def _set_flow(context: ContextTypes.DEFAULT_TYPE, msg, data: dict[str, Any]) -> None:
    flow = dict(data)
    if msg is not None:
        flow["chat_id"] = msg.chat_id
        flow["message_id"] = msg.message_id
    context.user_data["flow"] = flow


def _clear_flow(context: ContextTypes.DEFAULT_TYPE) -> None:
    context.user_data.pop("flow", None)


async def _delete_user_msg_silently(update: Update) -> None:
    if update.effective_chat and update.effective_chat.type == "private" and update.effective_message:
        try:
            await update.effective_message.delete()
        except Exception:
            pass


async def _require_admin(
    update: Update, app_ctx: DruhstContext, private_only: bool = False
) -> bool:
    msg = update.effective_message
    if not _is_admin(update, app_ctx):
        if msg:
            await msg.reply_text(
                "🔒 Admin access required.\n"
                "Anyone can verify a Druhst escrow wallet with /verify or the button below.",
                reply_markup=public_home_kb(),
            )
        return False
    if private_only and update.effective_chat and update.effective_chat.type != "private":
        if msg:
            try:
                await msg.delete()
            except Exception:
                pass
            await update.effective_chat.send_message(
                "🛡️ For security, that action is only allowed in a private DM with DruhstBot."
            )
        return False
    return True


async def _render_home(app_ctx: DruhstContext, is_admin: bool) -> tuple[str, InlineKeyboardMarkup]:
    if not is_admin:
        return public_home_card(app_ctx.settings.bsc_chain_id), public_home_kb()

    prefix, suffix = await app_ctx.get_vanity_defaults()
    wallets = await app_ctx.db.list_wallets(limit=500)
    active_cnt = sum(1 for w in wallets if w.status == "active")
    expired_cnt = sum(1 for w in wallets if w.status == "expired")
    closed_cnt = sum(1 for w in wallets if w.status == "closed")
    central_bnb: Optional[str] = None
    try:
        wei = await asyncio.to_thread(app_ctx.w3.get_bnb_balance_wei, app_ctx.central_address)
        central_bnb = format_units(wei, 18, max_places=6)
    except Exception:
        pass

    text = admin_home_card(
        chain_id=app_ctx.settings.bsc_chain_id,
        central_address=app_ctx.central_address,
        central_bnb=central_bnb,
        prefix=prefix,
        suffix=suffix,
        active_cnt=active_cnt,
        expired_cnt=expired_cnt,
        closed_cnt=closed_cnt,
    )
    return text, admin_home_kb()


async def _render_status(app_ctx: DruhstContext) -> tuple[str, InlineKeyboardMarkup]:
    prefix, suffix = await app_ctx.get_vanity_defaults()
    wallets = await app_ctx.db.list_wallets(limit=500)
    active_cnt = sum(1 for w in wallets if w.status == "active")
    expired_cnt = sum(1 for w in wallets if w.status == "expired")
    closed_cnt = sum(1 for w in wallets if w.status == "closed")

    lines = ["📊 <b>Druhst System Status</b>", DIVIDER]
    try:
        info = await asyncio.to_thread(app_ctx.w3.get_chain_info)
        lines.append(
            f"🌐 {network_badge(info['chain_id'])}\n"
            f"▫️ Block: <code>{info['block_number']}</code> · Gas: <code>{info['gas_price_gwei']}</code> gwei"
        )
    except Exception as exc:
        lines.append(f"🌐 <b>BSC RPC Error:</b> <i>{esc(exc)}</i>")

    lines.append("")
    lines.append(
        f"🏦 <b>Central Wallet:</b> <a href=\"{addr_link(app_ctx.settings.bsc_chain_id, app_ctx.central_address)}\">"
        f"<code>{esc(short_addr(app_ctx.central_address))}</code></a>"
    )
    try:
        snap = await asyncio.to_thread(app_ctx.w3.get_wallet_snapshot, app_ctx.central_address)
        lines.extend(format_snapshot_lines(snap))
    except Exception as exc:
        lines.append(f"▫️ <i>Balance error: {esc(exc)}</i>")

    lines.extend(
        [
            "",
            f"🎨 <b>Branding:</b> <code>0x{esc(prefix or '*')}…{esc(suffix or '*')}</code>",
            f"👛 <b>Wallets:</b> 🟢 {active_cnt}  ⏰ {expired_cnt}  🔒 {closed_cnt}",
            f"⏱ <b>Default TTL:</b> {app_ctx.settings.default_wallet_ttl_days} days",
        ]
    )
    kb = InlineKeyboardMarkup(
        [
            [
                InlineKeyboardButton("🔄 Refresh", callback_data="nav:status"),
                InlineKeyboardButton("🎨 Branding", callback_data="brand:menu"),
            ],
            [InlineKeyboardButton("🏠 Home", callback_data="nav:home")],
        ]
    )
    return "\n".join(lines), kb


async def _render_wallet_detail(
    app_ctx: DruhstContext, record: VanityWalletRecord
) -> tuple[str, InlineKeyboardMarkup]:
    snap = None
    err = None
    try:
        snap = await asyncio.to_thread(app_ctx.w3.get_wallet_snapshot, record.address)
    except Exception as exc:
        err = f"Live balance error: {exc}"
    return (
        wallet_detail_card(record, app_ctx.settings.bsc_chain_id, snap=snap, error_note=err),
        wallet_detail_kb(record, app_ctx.settings.bsc_chain_id),
    )


async def _render_verify_result(
    app_ctx: DruhstContext, record: VanityWalletRecord, is_admin: bool
) -> tuple[str, InlineKeyboardMarkup]:
    snap = None
    err = None
    try:
        snap = await asyncio.to_thread(app_ctx.w3.get_wallet_snapshot, record.address)
    except Exception as exc:
        err = f"Live balance unavailable: {exc}"
    return (
        verify_card(record, app_ctx.settings.bsc_chain_id, snap=snap, error_note=err),
        verify_kb(record, app_ctx.settings.bsc_chain_id, is_admin),
    )


async def _render_branding_menu(app_ctx: DruhstContext) -> tuple[str, InlineKeyboardMarkup]:
    prefix, suffix = await app_ctx.get_vanity_defaults()
    est = estimate_expected_attempts(prefix, suffix)
    text = (
        "🎨 <b>Druhst Vanity Branding</b>\n"
        f"{DIVIDER}\n"
        f"• Current pattern: <code>0x{esc(prefix or '*')}…{esc(suffix or '*')}</code>\n"
        f"• Expected avg keys: <code>{est:,}</code>\n\n"
        "<i>BSC addresses only use hex characters (0–9, a–f). "
        "Keep prefix + suffix ≤ 5 chars for fast creation.</i>\n\n"
        f"{ANTI_POISON_WARNING}"
    )
    return text, branding_kb(prefix, suffix)


async def _execute_create_wallet(
    app_ctx: DruhstContext,
    *,
    label: str,
    prefix: str,
    suffix: str,
    ttl_days: float,
    auto_sweep: bool,
    default_dest: Optional[str],
    admin_id: Optional[int],
    status_msg,
    key_mode: str = "hex",
    mnemonic_words: int = 12,
) -> None:
    if key_mode == "mnemonic":
        await _safe_edit(
            status_msg,
            "📝 <b>Generating BIP-39 Mnemonic Wallet…</b>\n"
            f"{DIVIDER}\n"
            f"• Label: <code>{esc(label)}</code>\n"
            f"• Seed Length: <code>{mnemonic_words} words</code>",
        )
    else:
        est = estimate_expected_attempts(prefix, suffix)
        await _safe_edit(
            status_msg,
            "⛏️ <b>Mining Druhst Vanity Wallet…</b>\n"
            f"{DIVIDER}\n"
            f"• Label: <code>{esc(label)}</code>\n"
            f"• Branding: <code>0x{esc(prefix or '*')}…{esc(suffix or '*')}</code>\n"
            f"• Expected avg: <code>{est:,}</code> keys",
        )
    try:
        encrypted_mnemonic: Optional[str] = None
        if key_mode == "mnemonic":
            mat = await asyncio.to_thread(generate_mnemonic_wallet, mnemonic_words)
            address = mat.address
            encrypted_pk = app_ctx.cipher.encrypt(mat.private_key_hex)
            encrypted_mnemonic = app_ctx.cipher.encrypt(mat.mnemonic or "")
            saved_prefix = ""
            saved_suffix = ""
            key_badge = f"BIP-39 ({mnemonic_words} words) + Hex Key"
            mined_line = f"🧭 <b>Derivation Path:</b> <code>{esc(DEFAULT_DERIVATION_PATH)}</code>\n"
        else:
            est = estimate_expected_attempts(prefix, suffix)
            mined = await asyncio.to_thread(
                generate_vanity_wallet,
                prefix,
                suffix,
                None,
                2 if est >= 50_000 else 1,
            )
            address = mined.address
            encrypted_pk = app_ctx.cipher.encrypt(mined.private_key_hex)
            saved_prefix = mined.prefix
            saved_suffix = mined.suffix
            key_badge = "Single Hex Private Key"
            mined_line = (
                f"⚡ <b>Mined:</b> <code>{mined.attempts:,}</code> keys in "
                f"<code>{mined.elapsed_seconds:.2f}s</code>\n"
            )

        expires_at = int(time.time() + ttl_days * 86_400)
        rec = await app_ctx.db.create_wallet(
            label=label,
            address=address,
            encrypted_private_key=encrypted_pk,
            encrypted_mnemonic=encrypted_mnemonic,
            key_type=key_mode,
            prefix=saved_prefix,
            suffix=saved_suffix,
            expires_at=expires_at,
            auto_sweep_on_expiry=auto_sweep,
            default_destination=default_dest,
            created_by=admin_id,
        )
        await app_ctx.db.log_audit(
            admin_id,
            "create_wallet",
            f"id={rec.id} label={rec.label} type={key_mode} addr={rec.address}",
        )
        branding_line = (
            f"🎨 <b>Branding:</b> <code>0x{esc(rec.prefix or '*')}…{esc(rec.suffix or '*')}</code>\n"
            if (rec.prefix or rec.suffix)
            else ""
        )
        text = (
            f"✨ <b>Druhst Escrow Wallet Created</b> <i>(#{rec.id})</i>\n"
            f"{DIVIDER}\n"
            f"🏷 <b>Label:</b> <code>{esc(rec.label)}</code>\n"
            f"📍 <b>Full Address:</b>\n<code>{esc(rec.address)}</code>\n"
            f"{branding_line}"
            f"🔑 <b>Key Format:</b> {key_badge}\n"
            f"⏳ <b>Window:</b> {format_expiry(rec.expires_at)}\n"
            f"🔄 <b>Auto-sweep:</b> {'ON' if rec.auto_sweep_on_expiry else 'OFF (notify)'}\n"
            f"🔐 <b>Storage:</b> Encrypted at rest (EOA)\n"
            f"{mined_line}\n"
            f"{ANTI_POISON_WARNING}"
        )
        kb = InlineKeyboardMarkup(
            [
                [InlineKeyboardButton("🔎 Open on BscScan", url=addr_link(app_ctx.settings.bsc_chain_id, rec.address))],
                [
                    InlineKeyboardButton("💸 Fund Wallet", callback_data=f"f:w:{rec.id}"),
                    InlineKeyboardButton("🔍 Verify Card", callback_data=f"ver:w:{rec.id}"),
                ],
                [
                    InlineKeyboardButton("🔑 Export Key", callback_data=f"key:ask:{rec.id}"),
                    InlineKeyboardButton("👛 All Wallets", callback_data="w:list:all:0"),
                ],
                [InlineKeyboardButton("🏠 Home", callback_data="nav:home")],
            ]
        )
        await _safe_edit(status_msg, text, reply_markup=kb)
    except Exception as exc:
        await _safe_edit(
            status_msg,
            f"❌ <b>Failed to create wallet</b>\n{esc(exc)}",
            reply_markup=cancel_kb("nav:home", "🏠 Home"),
        )


async def _execute_fund(
    app_ctx: DruhstContext,
    *,
    wallet: VanityWalletRecord,
    asset: str,
    raw_amount: str,
    admin_id: Optional[int],
    status_msg,
) -> None:
    try:
        if asset.upper() == "BNB":
            amount_wei = parse_amount_to_units(raw_amount, 18)
            await _safe_edit(
                status_msg,
                f"⏳ <b>Funding {esc(raw_amount)} BNB…</b>\n"
                f"🏦 Central → <code>{esc(wallet.label)}</code>",
            )
            res = await asyncio.to_thread(
                app_ctx.w3.send_bnb, app_ctx.central_private_key, wallet.address, amount_wei, False
            )
            human = format_units(res.amount_wei, 18)
            await app_ctx.db.record_transaction(
                wallet_id=wallet.id,
                kind="fund_bnb",
                token_symbol="BNB",
                token_address=None,
                amount_wei=res.amount_wei,
                amount_human=human,
                from_address=app_ctx.central_address,
                to_address=wallet.address,
                tx_hash=res.tx_hash,
                status="confirmed" if res.status == 1 else "failed",
                created_by=admin_id,
            )
            sym = "BNB"
            gas_tip = ""
        else:
            sym, token_addr, decimals = await asyncio.to_thread(app_ctx.w3.resolve_token, asset)
            amount_wei = parse_amount_to_units(raw_amount, decimals)
            await _safe_edit(
                status_msg,
                f"⏳ <b>Funding {esc(raw_amount)} {esc(sym)}…</b>\n"
                f"🏦 Central → <code>{esc(wallet.label)}</code>",
            )
            res = await asyncio.to_thread(
                app_ctx.w3.send_token,
                app_ctx.central_private_key,
                token_addr,
                wallet.address,
                amount_wei,
                False,
            )
            human = format_units(res.amount_wei, decimals)
            await app_ctx.db.record_transaction(
                wallet_id=wallet.id,
                kind="fund_token",
                token_symbol=sym,
                token_address=token_addr,
                amount_wei=res.amount_wei,
                amount_human=human,
                from_address=app_ctx.central_address,
                to_address=wallet.address,
                tx_hash=res.tx_hash,
                status="confirmed" if res.status == 1 else "failed",
                created_by=admin_id,
            )
            gas_tip = "\n\n<i>💡 Tip: Fund a tiny amount of BNB for gas if this wallet will send tokens out.</i>"

        kb = InlineKeyboardMarkup(
            [
                [InlineKeyboardButton("🔎 View Transaction", url=tx_link(app_ctx.settings.bsc_chain_id, res.tx_hash))],
                [
                    InlineKeyboardButton("👛 Open Wallet", callback_data=f"w:view:{wallet.id}"),
                    InlineKeyboardButton("🏠 Home", callback_data="nav:home"),
                ],
            ]
        )
        await _safe_edit(
            status_msg,
            f"✅ <b>Wallet Funded</b>\n{DIVIDER}\n"
            f"💸 <b>Amount:</b> <code>{esc(human)} {esc(sym)}</code>\n"
            f"🏦 <b>From:</b> <code>{esc(short_addr(app_ctx.central_address))}</code>\n"
            f"📍 <b>To:</b> <code>{esc(wallet.address)}</code> ({esc(wallet.label)})"
            f"{gas_tip}",
            reply_markup=kb,
        )
    except Exception as exc:
        await _safe_edit(
            status_msg,
            f"❌ <b>Funding Failed</b>\n{esc(exc)}",
            reply_markup=InlineKeyboardMarkup(
                [
                    [InlineKeyboardButton("◀️ Back to Wallet", callback_data=f"w:view:{wallet.id}")],
                    [InlineKeyboardButton("🏠 Home", callback_data="nav:home")],
                ]
            ),
        )


async def _execute_send(
    app_ctx: DruhstContext,
    *,
    wallet: VanityWalletRecord,
    asset: str,
    dest: str,
    raw_amount: str,
    admin_id: Optional[int],
    status_msg,
) -> None:
    try:
        priv = app_ctx.decrypt_wallet_key(wallet)
        send_all = raw_amount.strip().lower() == "all"
        if asset.upper() == "BNB":
            amount_wei = None if send_all else parse_amount_to_units(raw_amount, 18)
            await _safe_edit(
                status_msg,
                f"⏳ <b>Sending {'ALL' if send_all else esc(raw_amount)} BNB…</b>\n"
                f"<code>{esc(wallet.label)}</code> → <code>{esc(short_addr(dest))}</code>",
            )
            res = await asyncio.to_thread(app_ctx.w3.send_bnb, priv, dest, amount_wei, send_all)
            human = format_units(res.amount_wei, 18)
            sym = "BNB"
            await app_ctx.db.record_transaction(
                wallet_id=wallet.id,
                kind="send_bnb",
                token_symbol="BNB",
                token_address=None,
                amount_wei=res.amount_wei,
                amount_human=human,
                from_address=wallet.address,
                to_address=dest,
                tx_hash=res.tx_hash,
                status="confirmed" if res.status == 1 else "failed",
                created_by=admin_id,
            )
        else:
            sym, token_addr, decimals = await asyncio.to_thread(app_ctx.w3.resolve_token, asset)
            amount_wei = None if send_all else parse_amount_to_units(raw_amount, decimals)
            await _safe_edit(
                status_msg,
                f"⏳ <b>Sending {'ALL' if send_all else esc(raw_amount)} {esc(sym)}…</b>\n"
                f"<code>{esc(wallet.label)}</code> → <code>{esc(short_addr(dest))}</code>",
            )
            res = await asyncio.to_thread(
                app_ctx.w3.send_token, priv, token_addr, dest, amount_wei, send_all
            )
            human = format_units(res.amount_wei, decimals)
            await app_ctx.db.record_transaction(
                wallet_id=wallet.id,
                kind="send_token",
                token_symbol=sym,
                token_address=token_addr,
                amount_wei=res.amount_wei,
                amount_human=human,
                from_address=wallet.address,
                to_address=dest,
                tx_hash=res.tx_hash,
                status="confirmed" if res.status == 1 else "failed",
                created_by=admin_id,
            )

        kb = InlineKeyboardMarkup(
            [
                [InlineKeyboardButton("🔎 View Transaction", url=tx_link(app_ctx.settings.bsc_chain_id, res.tx_hash))],
                [
                    InlineKeyboardButton("👛 Open Wallet", callback_data=f"w:view:{wallet.id}"),
                    InlineKeyboardButton("🏠 Home", callback_data="nav:home"),
                ],
            ]
        )
        await _safe_edit(
            status_msg,
            f"✅ <b>Funds Sent</b>\n{DIVIDER}\n"
            f"📤 <b>Amount:</b> <code>{esc(human)} {esc(sym)}</code>\n"
            f"📍 <b>From:</b> <code>{esc(short_addr(wallet.address))}</code> ({esc(wallet.label)})\n"
            f"🎯 <b>To:</b> <code>{esc(dest)}</code>",
            reply_markup=kb,
        )
    except Exception as exc:
        await _safe_edit(
            status_msg,
            f"❌ <b>Send Failed</b>\n{esc(exc)}",
            reply_markup=InlineKeyboardMarkup(
                [
                    [InlineKeyboardButton("◀️ Back to Wallet", callback_data=f"w:view:{wallet.id}")],
                    [InlineKeyboardButton("🏠 Home", callback_data="nav:home")],
                ]
            ),
        )


async def sweep_wallet_to_destination(
    app_ctx: DruhstContext,
    wallet_id: int,
    destination: Optional[str] = None,
    created_by: Optional[int] = None,
    close_wallet: bool = True,
) -> list[str]:
    """Sweeps all configured BEP-20 tokens first (while BNB gas is present), then sweeps remaining BNB."""
    rec = await app_ctx.db.get_wallet_by_id(wallet_id)
    if not rec:
        raise ValueError("Vanity wallet not found.")
    target = destination or rec.default_destination or app_ctx.central_address
    priv = app_ctx.decrypt_wallet_key(rec)
    summaries: list[str] = []

    for sym, tok_addr in app_ctx.w3.token_addresses.items():
        try:
            resolved_sym, resolved_addr, decimals = await asyncio.to_thread(
                app_ctx.w3.resolve_token, tok_addr
            )
            bal = await asyncio.to_thread(app_ctx.w3.get_token_balance_wei, resolved_addr, rec.address)
            if bal == 0:
                continue
            res = await asyncio.to_thread(
                app_ctx.w3.send_token, priv, resolved_addr, target, None, True
            )
            human = format_units(res.amount_wei, decimals)
            await app_ctx.db.record_transaction(
                wallet_id=rec.id,
                kind="sweep_token",
                token_symbol=resolved_sym,
                token_address=resolved_addr,
                amount_wei=res.amount_wei,
                amount_human=human,
                from_address=rec.address,
                to_address=target,
                tx_hash=res.tx_hash,
                status="confirmed" if res.status == 1 else "failed",
                created_by=created_by,
            )
            summaries.append(f"Swept {human} {resolved_sym} → {short_addr(target)} (tx {res.tx_hash[:12]}…)")
        except Exception as exc:
            logger.exception("Error sweeping %s from %s: %s", sym, rec.address, exc)
            summaries.append(f"Failed sweeping {sym}: {exc}")

    try:
        bnb_bal = await asyncio.to_thread(app_ctx.w3.get_bnb_balance_wei, rec.address)
        if bnb_bal > 0:
            res = await asyncio.to_thread(app_ctx.w3.send_bnb, priv, target, None, True)
            human = format_units(res.amount_wei, 18)
            await app_ctx.db.record_transaction(
                wallet_id=rec.id,
                kind="sweep_bnb",
                token_symbol="BNB",
                token_address=None,
                amount_wei=res.amount_wei,
                amount_human=human,
                from_address=rec.address,
                to_address=target,
                tx_hash=res.tx_hash,
                status="confirmed" if res.status == 1 else "failed",
                created_by=created_by,
            )
            summaries.append(f"Swept {human} BNB → {short_addr(target)} (tx {res.tx_hash[:12]}…)")
    except Exception as exc:
        logger.warning("Could not sweep remaining BNB from %s: %s", rec.address, exc)
        summaries.append(f"BNB sweep skipped: {exc}")

    if close_wallet and not any(s.startswith("Failed sweeping") for s in summaries):
        await app_ctx.db.update_wallet_status(rec.id, "closed")
    return summaries


# ─────────────────────────────────────────────────────────────────────────────
# Slash Commands (work alongside inline menus)
# ─────────────────────────────────────────────────────────────────────────────


async def cmd_start(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    app_ctx = _ctx(context)
    _clear_flow(context)
    text, kb = await _render_home(app_ctx, _is_admin(update, app_ctx))
    await update.effective_message.reply_text(
        text, parse_mode=ParseMode.HTML, reply_markup=kb, disable_web_page_preview=True
    )


async def cmd_status(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    app_ctx = _ctx(context)
    if not await _require_admin(update, app_ctx):
        return
    text, kb = await _render_status(app_ctx)
    await update.effective_message.reply_text(
        text, parse_mode=ParseMode.HTML, reply_markup=kb, disable_web_page_preview=True
    )


async def cmd_set_vanity(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    app_ctx = _ctx(context)
    if not await _require_admin(update, app_ctx):
        return
    if len(context.args) != 2:
        text, kb = await _render_branding_menu(app_ctx)
        await update.effective_message.reply_text(
            "Tip: Use the buttons below or pass <code>/set_vanity &lt;prefix|-&gt; &lt;suffix|-&gt;</code>\n\n"
            + text,
            parse_mode=ParseMode.HTML,
            reply_markup=kb,
        )
        return
    raw_p = "" if context.args[0] == "-" else context.args[0]
    raw_s = "" if context.args[1] == "-" else context.args[1]
    try:
        prefix = normalize_hex_pattern(raw_p, "prefix")
        suffix = normalize_hex_pattern(raw_s, "suffix")
        if len(prefix) + len(suffix) > 6:
            raise ValueError("Keep combined prefix + suffix <= 6 hex chars.")
    except ValueError as exc:
        await update.effective_message.reply_text(f"❌ {exc}")
        return

    await app_ctx.db.set_kv("vanity_prefix", prefix)
    await app_ctx.db.set_kv("vanity_suffix", suffix)
    await app_ctx.db.log_audit(update.effective_user.id, "set_vanity", f"prefix={prefix} suffix={suffix}")
    text, kb = await _render_branding_menu(app_ctx)
    await update.effective_message.reply_text(
        "✅ <b>Branding updated!</b>\n\n" + text, parse_mode=ParseMode.HTML, reply_markup=kb
    )


async def cmd_create_wallet(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    app_ctx = _ctx(context)
    if not await _require_admin(update, app_ctx):
        return
    if not context.args:
        msg = await update.effective_message.reply_text(
            "✨ <b>Create Druhst Vanity Wallet</b>\n"
            f"{DIVIDER}\n"
            "Enter a short label for this escrow wallet (e.g. <code>deal_104</code>):",
            parse_mode=ParseMode.HTML,
            reply_markup=cancel_kb(),
        )
        _set_flow(context, msg, {"step": "c_label"})
        return

    label = context.args[0].strip()
    if await app_ctx.db.get_wallet(label):
        await update.effective_message.reply_text(f"❌ A wallet named '{label}' already exists.")
        return

    def_p, def_s = await app_ctx.get_vanity_defaults()
    raw_p = def_p if len(context.args) < 2 or context.args[1] == "-" else context.args[1]
    raw_s = def_s if len(context.args) < 3 or context.args[2] == "-" else context.args[2]

    ttl_days = app_ctx.settings.default_wallet_ttl_days
    if len(context.args) >= 4 and context.args[3] != "-":
        try:
            ttl_days = float(context.args[3])
            if ttl_days <= 0:
                raise ValueError
        except ValueError:
            await update.effective_message.reply_text("❌ ttl_days must be a positive number.")
            return

    default_dest: Optional[str] = None
    if len(context.args) >= 5 and context.args[4] != "-":
        if not Web3.is_address(context.args[4]):
            await update.effective_message.reply_text("❌ Invalid destination address.")
            return
        default_dest = Web3.to_checksum_address(context.args[4])

    auto_sweep = False
    if len(context.args) >= 6:
        auto_sweep = context.args[5].strip().lower() in ("yes", "true", "1", "on")

    try:
        prefix = normalize_hex_pattern(raw_p, "prefix")
        suffix = normalize_hex_pattern(raw_s, "suffix")
    except ValueError as exc:
        await update.effective_message.reply_text(f"❌ {exc}")
        return

    status_msg = await update.effective_message.reply_text("⛏️ Starting vanity miner…")
    await _execute_create_wallet(
        app_ctx,
        label=label,
        prefix=prefix,
        suffix=suffix,
        ttl_days=ttl_days,
        auto_sweep=auto_sweep,
        default_dest=default_dest,
        admin_id=update.effective_user.id,
        status_msg=status_msg,
    )


async def cmd_wallets(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    app_ctx = _ctx(context)
    if not await _require_admin(update, app_ctx):
        return
    wallets = await app_ctx.db.list_wallets(limit=100)
    await update.effective_message.reply_text(
        f"👛 <b>Druhst Vanity Wallets</b>  <i>({len(wallets)} total)</i>\n"
        f"{DIVIDER}\nSelect a wallet to inspect or manage:",
        parse_mode=ParseMode.HTML,
        reply_markup=wallet_list_kb(wallets, "all", 0, mode="view"),
    )


async def cmd_wallet(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    app_ctx = _ctx(context)
    if not await _require_admin(update, app_ctx):
        return
    if not context.args:
        await cmd_wallets(update, context)
        return
    rec = await app_ctx.db.get_wallet(context.args[0])
    if not rec:
        await update.effective_message.reply_text("❌ Vanity wallet not found.")
        return
    text, kb = await _render_wallet_detail(app_ctx, rec)
    await update.effective_message.reply_text(
        text, parse_mode=ParseMode.HTML, reply_markup=kb, disable_web_page_preview=True
    )


async def cmd_verify(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    app_ctx = _ctx(context)
    is_admin = _is_admin(update, app_ctx)
    if not context.args:
        msg = await update.effective_message.reply_text(
            "🔍 <b>Verify Druhst Escrow Wallet</b>\n"
            f"{DIVIDER}\nSend the full BSC <code>0x…</code> address to verify:",
            parse_mode=ParseMode.HTML,
            reply_markup=cancel_kb(),
        )
        _set_flow(context, msg, {"step": "ver_input"})
        return

    ident = context.args[0].strip()
    if not is_admin and not Web3.is_address(ident):
        await update.effective_message.reply_text("Please supply a full 0x BSC address to verify.")
        return

    rec = await app_ctx.db.get_wallet(ident)
    if not rec:
        await update.effective_message.reply_text(
            "🚫 <b>NOT FOUND IN DRUHST REGISTRY</b>\n"
            f"{DIVIDER}\n"
            "This address was not issued by this DruhstBot instance. "
            "Do <b>NOT</b> send funds assuming it belongs to Druhst.\n\n"
            f"{ANTI_POISON_WARNING}",
            parse_mode=ParseMode.HTML,
            reply_markup=public_home_kb() if not is_admin else admin_home_kb(),
        )
        return

    text, kb = await _render_verify_result(app_ctx, rec, is_admin)
    await update.effective_message.reply_text(
        text, parse_mode=ParseMode.HTML, reply_markup=kb, disable_web_page_preview=True
    )


async def cmd_extend_ttl(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    app_ctx = _ctx(context)
    if not await _require_admin(update, app_ctx):
        return
    if len(context.args) != 2:
        await update.effective_message.reply_text("Usage: /extend_ttl <label_or_id> <extra_days>")
        return
    rec = await app_ctx.db.get_wallet(context.args[0])
    if not rec:
        await update.effective_message.reply_text("❌ Vanity wallet not found.")
        return
    try:
        extra_days = float(context.args[1])
        if extra_days <= 0:
            raise ValueError
    except ValueError:
        await update.effective_message.reply_text("❌ extra_days must be positive.")
        return
    base = max(int(time.time()), rec.expires_at or int(time.time()))
    new_exp = int(base + extra_days * 86_400)
    await app_ctx.db.update_wallet_ttl(rec.id, new_exp)
    await app_ctx.db.log_audit(update.effective_user.id, "extend_ttl", f"wallet={rec.label} +{extra_days}d")
    updated = await app_ctx.db.get_wallet_by_id(rec.id)
    text, kb = await _render_wallet_detail(app_ctx, updated)
    await update.effective_message.reply_text(
        f"✅ Extended <b>{esc(rec.label)}</b> by {extra_days:g}d.\n\n" + text,
        parse_mode=ParseMode.HTML,
        reply_markup=kb,
        disable_web_page_preview=True,
    )


async def cmd_create_mnemonic(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    app_ctx = _ctx(context)
    if not await _require_admin(update, app_ctx):
        return
    if not context.args:
        await update.effective_message.reply_text(
            "Usage: /create_mnemonic <label> [12|24] [ttl_days]\n"
            "Example: /create_mnemonic deal_seed 12 3"
        )
        return
    label = context.args[0].strip()
    if await app_ctx.db.get_wallet(label):
        await update.effective_message.reply_text(f"❌ A wallet named '{label}' already exists.")
        return

    num_words = 12
    if len(context.args) >= 2:
        try:
            num_words = int(context.args[1])
            if num_words not in (12, 15, 18, 21, 24):
                raise ValueError
        except ValueError:
            await update.effective_message.reply_text("❌ Word count must be 12, 15, 18, 21, or 24.")
            return

    ttl_days = app_ctx.settings.default_wallet_ttl_days
    if len(context.args) >= 3:
        try:
            ttl_days = float(context.args[2])
            if ttl_days <= 0:
                raise ValueError
        except ValueError:
            await update.effective_message.reply_text("❌ ttl_days must be a positive number.")
            return

    status_msg = await update.effective_message.reply_text("📝 Generating BIP-39 wallet…")
    await _execute_create_wallet(
        app_ctx,
        label=label,
        prefix="",
        suffix="",
        ttl_days=ttl_days,
        auto_sweep=False,
        default_dest=None,
        admin_id=update.effective_user.id,
        status_msg=status_msg,
        key_mode="mnemonic",
        mnemonic_words=num_words,
    )


async def cmd_export_key(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    app_ctx = _ctx(context)
    if not await _require_admin(update, app_ctx, private_only=True):
        return
    if not context.args:
        await update.effective_message.reply_text("Usage: /export_key <label_or_id>")
        return
    rec = await app_ctx.db.get_wallet(context.args[0])
    if not rec:
        await update.effective_message.reply_text("❌ Escrow wallet not found.")
        return
    priv_key = app_ctx.decrypt_wallet_key(rec)
    mnemonic = app_ctx.decrypt_wallet_mnemonic(rec)
    await app_ctx.db.log_audit(update.effective_user.id, "export_key", f"wallet={rec.label}")
    mnemonic_section = ""
    if mnemonic:
        mnemonic_section = (
            f"\n\n<b>BIP-39 Mnemonic Phrase ({len(mnemonic.split())} words):</b>\n"
            f"<code>{esc(mnemonic)}</code>\n"
            f"<i>Derivation Path:</i> <code>{esc(DEFAULT_DERIVATION_PATH)}</code>"
        )
    await update.effective_message.reply_text(
        f"🔑 <b>Wallet Key Export · {esc(rec.label)}</b>\n{DIVIDER}\n"
        f"📍 <code>{esc(rec.address)}</code>\n\n"
        f"<b>Hex Private Key:</b>\n<code>{esc(priv_key)}</code>"
        f"{mnemonic_section}\n\n"
        "<i>⚠️ Anyone with this key or seed phrase has full control of the wallet. "
        "Store it securely and delete this message once saved.</i>",
        parse_mode=ParseMode.HTML,
        reply_markup=InlineKeyboardMarkup(
            [[InlineKeyboardButton("🗑 Hide & Delete Message", callback_data="key:del")]]
        ),
    )


async def cmd_verify_key(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    app_ctx = _ctx(context)
    if not await _require_admin(update, app_ctx, private_only=True):
        return
    try:
        await update.effective_message.delete()
    except Exception:
        pass
    if not context.args:
        await update.effective_chat.send_message(
            "Usage: /verify_key <bip39_mnemonic_or_hex_private_key>"
        )
        return
    try:
        mat = parse_key_or_mnemonic(" ".join(context.args))
        rec = await app_ctx.db.get_wallet(mat.address)
        note = f"Matched: #{rec.id} ({rec.label})" if rec else "Valid key/phrase (not in DB)."
        fmt_label = (
            f"BIP-39 Mnemonic ({len(mat.mnemonic.split())} words)"
            if mat.key_type == "mnemonic" and mat.mnemonic
            else "Single Hex Private Key"
        )
        await update.effective_chat.send_message(
            f"✅ <b>Key Verified</b>\n{DIVIDER}\n"
            f"🔑 Format: {esc(fmt_label)}\n"
            f"📍 <code>{esc(mat.address)}</code>\n"
            f"{esc(note)}\n\n"
            "<i>Your message was deleted and no secret key material was echoed.</i>",
            parse_mode=ParseMode.HTML,
        )
    except Exception as exc:
        await update.effective_chat.send_message(f"❌ Key verification failed: {exc}")


async def cmd_fund_bnb(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    app_ctx = _ctx(context)
    if not await _require_admin(update, app_ctx):
        return
    if len(context.args) != 2:
        await update.effective_message.reply_text("Usage: /fund_bnb <label_or_id> <amount_bnb>")
        return
    rec = await app_ctx.db.get_wallet(context.args[0])
    if not rec:
        await update.effective_message.reply_text("❌ Vanity wallet not found.")
        return
    status_msg = await update.effective_message.reply_text("⏳ Preparing transfer…")
    await _execute_fund(
        app_ctx,
        wallet=rec,
        asset="BNB",
        raw_amount=context.args[1],
        admin_id=update.effective_user.id,
        status_msg=status_msg,
    )


async def cmd_fund_token(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    app_ctx = _ctx(context)
    if not await _require_admin(update, app_ctx):
        return
    if len(context.args) != 3:
        await update.effective_message.reply_text("Usage: /fund_token <label_or_id> <symbol_or_addr> <amount>")
        return
    rec = await app_ctx.db.get_wallet(context.args[0])
    if not rec:
        await update.effective_message.reply_text("❌ Vanity wallet not found.")
        return
    status_msg = await update.effective_message.reply_text("⏳ Preparing token transfer…")
    await _execute_fund(
        app_ctx,
        wallet=rec,
        asset=context.args[1],
        raw_amount=context.args[2],
        admin_id=update.effective_user.id,
        status_msg=status_msg,
    )


async def cmd_send_bnb(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    app_ctx = _ctx(context)
    if not await _require_admin(update, app_ctx):
        return
    if len(context.args) < 3:
        await update.effective_message.reply_text("Usage: /send_bnb <label_or_id> <dest> <amount|all> [force]")
        return
    rec = await app_ctx.db.get_wallet(context.args[0])
    if not rec:
        await update.effective_message.reply_text("❌ Vanity wallet not found.")
        return
    if not Web3.is_address(context.args[1]):
        await update.effective_message.reply_text("❌ Invalid destination address.")
        return
    dest = Web3.to_checksum_address(context.args[1])
    force = len(context.args) >= 4 and context.args[3].lower() == "force"
    if _is_expired(rec) and not force and dest.lower() != app_ctx.central_address.lower():
        await update.effective_message.reply_text(
            f"⏰ Wallet '{rec.label}' is EXPIRED. Use /sweep {rec.label}, /extend_ttl, or append 'force'."
        )
        return
    status_msg = await update.effective_message.reply_text("⏳ Preparing send…")
    await _execute_send(
        app_ctx,
        wallet=rec,
        asset="BNB",
        dest=dest,
        raw_amount=context.args[2],
        admin_id=update.effective_user.id,
        status_msg=status_msg,
    )


async def cmd_send_token(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    app_ctx = _ctx(context)
    if not await _require_admin(update, app_ctx):
        return
    if len(context.args) < 4:
        await update.effective_message.reply_text(
            "Usage: /send_token <label_or_id> <symbol_or_addr> <dest> <amount|all> [force]"
        )
        return
    rec = await app_ctx.db.get_wallet(context.args[0])
    if not rec:
        await update.effective_message.reply_text("❌ Vanity wallet not found.")
        return
    if not Web3.is_address(context.args[2]):
        await update.effective_message.reply_text("❌ Invalid destination address.")
        return
    dest = Web3.to_checksum_address(context.args[2])
    force = len(context.args) >= 5 and context.args[4].lower() == "force"
    if _is_expired(rec) and not force and dest.lower() != app_ctx.central_address.lower():
        await update.effective_message.reply_text(
            f"⏰ Wallet '{rec.label}' is EXPIRED. Use /sweep {rec.label}, /extend_ttl, or append 'force'."
        )
        return
    status_msg = await update.effective_message.reply_text("⏳ Preparing token send…")
    await _execute_send(
        app_ctx,
        wallet=rec,
        asset=context.args[1],
        dest=dest,
        raw_amount=context.args[3],
        admin_id=update.effective_user.id,
        status_msg=status_msg,
    )


async def cmd_sweep(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    app_ctx = _ctx(context)
    if not await _require_admin(update, app_ctx):
        return
    if not context.args:
        wallets = await app_ctx.db.list_wallets(limit=100)
        await update.effective_message.reply_text(
            "🧹 <b>Sweep &amp; Close Wallet</b>\nSelect a wallet to return funds to Central Wallet:",
            parse_mode=ParseMode.HTML,
            reply_markup=wallet_list_kb(wallets, "all", 0, mode="sweep"),
        )
        return
    rec = await app_ctx.db.get_wallet(context.args[0])
    if not rec:
        await update.effective_message.reply_text("❌ Vanity wallet not found.")
        return
    status_msg = await update.effective_message.reply_text(f"🧹 Sweeping <b>{esc(rec.label)}</b>…", parse_mode=ParseMode.HTML)
    summaries = await sweep_wallet_to_destination(
        app_ctx, rec.id, created_by=update.effective_user.id, close_wallet=True
    )
    body = "• " + "\n• ".join(esc(s) for s in summaries) if summaries else "<i>No balances found to sweep.</i>"
    await _safe_edit(
        status_msg,
        f"✅ <b>Sweep Complete · {esc(rec.label)}</b>\n{DIVIDER}\n{body}",
        reply_markup=InlineKeyboardMarkup([[InlineKeyboardButton("🏠 Home", callback_data="nav:home")]]),
    )


async def cmd_history(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    app_ctx = _ctx(context)
    if not await _require_admin(update, app_ctx):
        return
    limit = 60
    if context.args and context.args[0].isdigit():
        limit = min(100, max(1, int(context.args[0])))
    txs = await app_ctx.db.list_transactions(limit=limit)
    await update.effective_message.reply_text(
        history_card(txs, app_ctx.settings.bsc_chain_id, 0),
        parse_mode=ParseMode.HTML,
        reply_markup=history_kb(len(txs), 0),
        disable_web_page_preview=True,
    )


# ─────────────────────────────────────────────────────────────────────────────
# Inline Menu Helpers & Callback Router
# ─────────────────────────────────────────────────────────────────────────────


async def _show_create_pattern_step(app_ctx: DruhstContext, msg, label: str) -> None:
    prefix, suffix = await app_ctx.get_vanity_defaults()
    def_pat = f"0x{prefix or '*'}…{suffix or '*'}"
    ttl = f"{app_ctx.settings.default_wallet_ttl_days:g}d"
    kb = InlineKeyboardMarkup(
        [
            [InlineKeyboardButton(f"🚀 Vanity Wallet ({def_pat} · {ttl})", callback_data="c:quick:hex")],
            [InlineKeyboardButton(f"📝 Seed Phrase (12w · {ttl})", callback_data="c:quick:mn12")],
            [
                InlineKeyboardButton("⚙️ Customize", callback_data="c:cust"),
                InlineKeyboardButton("❌ Cancel", callback_data="nav:home"),
            ],
        ]
    )
    await _safe_edit(
        msg,
        f"✨ <b>New Wallet: <code>{esc(label)}</code></b>\n{DIVIDER}\n"
        "Pick a type to create it instantly:",
        reply_markup=kb,
    )


async def _show_create_custom_step(app_ctx: DruhstContext, msg, label: str) -> None:
    prefix, suffix = await app_ctx.get_vanity_defaults()
    def_pat = f"0x{prefix or '*'}…{suffix or '*'}"
    kb = InlineKeyboardMarkup(
        [
            [InlineKeyboardButton(f"🎨 Vanity Default ({def_pat})", callback_data="c:pat:def")],
            [
                InlineKeyboardButton("✏️ Custom Pattern", callback_data="c:pat:cust"),
                InlineKeyboardButton("⚡ Random Hex Key", callback_data="c:pat:rnd"),
            ],
            [
                InlineKeyboardButton("📝 BIP-39 (12w)", callback_data="c:pat:mn12"),
                InlineKeyboardButton("📝 BIP-39 (24w)", callback_data="c:pat:mn24"),
            ],
            [InlineKeyboardButton("◀️ Back", callback_data="c:back")],
        ]
    )
    await _safe_edit(
        msg,
        f"⚙️ <b>Customize: <code>{esc(label)}</code></b>\n{DIVIDER}\n"
        "Choose a key type &amp; pattern:",
        reply_markup=kb,
    )


async def _show_create_ttl_step(msg, flow: dict[str, Any]) -> None:
    if flow.get("key_mode") == "mnemonic":
        mode_line = f"🔑 Format: <b>BIP-39 ({flow.get('mnemonic_words', 12)} words) + Hex Key</b>"
    else:
        pat = f"0x{flow['prefix'] or '*'}…{flow['suffix'] or '*'}"
        mode_line = f"🎨 Branding: <code>{esc(pat)}</code>"
    kb = InlineKeyboardMarkup(
        [
            [
                InlineKeyboardButton("⏱ 1 Day", callback_data="c:ttl:1"),
                InlineKeyboardButton("⏱ 2 Days", callback_data="c:ttl:2"),
            ],
            [
                InlineKeyboardButton("⏱ 3 Days", callback_data="c:ttl:3"),
                InlineKeyboardButton("⏱ 7 Days", callback_data="c:ttl:7"),
            ],
            [InlineKeyboardButton("✏️ Custom Days", callback_data="c:ttl:cust")],
            [InlineKeyboardButton("❌ Cancel", callback_data="nav:home")],
        ]
    )
    await _safe_edit(
        msg,
        f"✨ <b>New Wallet · Step 3/4</b>\n{DIVIDER}\n"
        f"🏷 Label: <code>{esc(flow['label'])}</code>\n"
        f"{mode_line}\n\n"
        "Select how long this escrow wallet stays active:",
        reply_markup=kb,
    )


async def _show_create_confirm_step(msg, flow: dict[str, Any]) -> None:
    is_mn = flow.get("key_mode") == "mnemonic"
    if is_mn:
        mode_line = f"🔑 <b>Format:</b> BIP-39 ({flow.get('mnemonic_words', 12)} words) + Hex Key"
        action_label = "🚀 Create BIP-39 Wallet"
    else:
        pat = f"0x{flow['prefix'] or '*'}…{flow['suffix'] or '*'}"
        est = estimate_expected_attempts(flow["prefix"], flow["suffix"])
        mode_line = f"🎨 <b>Branding:</b> <code>{esc(pat)}</code> (~{est:,} keys avg)"
        action_label = "🚀 Mine & Create Wallet"
    auto_sw = flow.get("auto_sweep", False)
    kb = InlineKeyboardMarkup(
        [
            [
                InlineKeyboardButton(
                    f"{'✅ ' if not auto_sw else ''}🔔 On Expiry: Notify",
                    callback_data="c:sw:0",
                ),
                InlineKeyboardButton(
                    f"{'✅ ' if auto_sw else ''}🧹 On Expiry: Auto-Sweep",
                    callback_data="c:sw:1",
                ),
            ],
            [InlineKeyboardButton(action_label, callback_data="c:go")],
            [InlineKeyboardButton("❌ Cancel", callback_data="nav:home")],
        ]
    )
    await _safe_edit(
        msg,
        f"✨ <b>New Wallet · Step 4/4 (Confirm)</b>\n{DIVIDER}\n"
        f"🏷 <b>Label:</b> <code>{esc(flow['label'])}</code>\n"
        f"{mode_line}\n"
        f"⏳ <b>TTL:</b> <code>{flow['ttl_days']:g}</code> days\n"
        f"🔄 <b>Auto-sweep:</b> {'ON (returns to Central)' if auto_sw else 'OFF (notify only)'}\n\n"
        f"Toggle expiry behavior or tap <b>{esc(action_label)}</b>:",
        reply_markup=kb,
    )


async def _show_fund_amount_step(msg, wallet: VanityWalletRecord, asset: str) -> None:
    if asset.upper() == "BNB":
        kb = InlineKeyboardMarkup(
            [
                [
                    InlineKeyboardButton("0.005 BNB", callback_data="f:amt:0.005"),
                    InlineKeyboardButton("0.01 BNB", callback_data="f:amt:0.01"),
                ],
                [
                    InlineKeyboardButton("0.05 BNB", callback_data="f:amt:0.05"),
                    InlineKeyboardButton("0.1 BNB", callback_data="f:amt:0.1"),
                ],
                [InlineKeyboardButton("✏️ Custom Amount", callback_data="f:amt:cust")],
                [InlineKeyboardButton("◀️ Back", callback_data=f"f:w:{wallet.id}")],
            ]
        )
        prompt = "Pick a quick BNB amount or tap <b>Custom Amount</b>:"
    else:
        kb = cancel_kb(f"f:w:{wallet.id}", "◀️ Back")
        prompt = f"Enter the amount of <b>{esc(asset)}</b> to send:"
    await _safe_edit(
        msg,
        f"💸 <b>Fund {esc(wallet.label)} ({esc(asset)})</b>\n{DIVIDER}\n"
        f"🏦 Central → <code>{esc(short_addr(wallet.address))}</code>\n\n{prompt}",
        reply_markup=kb,
    )


async def _show_fund_confirm(msg, app_ctx: DruhstContext, wallet: VanityWalletRecord, asset: str, raw_amount: str) -> None:
    kb = InlineKeyboardMarkup(
        [
            [InlineKeyboardButton(f"✅ Confirm Fund {raw_amount} {asset}", callback_data="f:go")],
            [InlineKeyboardButton("❌ Cancel", callback_data=f"w:view:{wallet.id}")],
        ]
    )
    await _safe_edit(
        msg,
        f"💸 <b>Confirm Funding</b>\n{DIVIDER}\n"
        f"🏦 <b>From:</b> Central (<code>{esc(short_addr(app_ctx.central_address))}</code>)\n"
        f"📍 <b>To:</b> <code>{esc(wallet.label)}</code> (<code>{esc(short_addr(wallet.address))}</code>)\n"
        f"💰 <b>Amount:</b> <code>{esc(raw_amount)} {esc(asset)}</code>",
        reply_markup=kb,
    )


async def _show_send_amount_step(msg, wallet: VanityWalletRecord, asset: str, dest: str) -> None:
    kb = InlineKeyboardMarkup(
        [
            [InlineKeyboardButton(f"💯 Send ALL {asset}", callback_data="s:amt:all")],
            [InlineKeyboardButton("◀️ Back", callback_data=f"s:w:{wallet.id}")],
        ]
    )
    await _safe_edit(
        msg,
        f"📤 <b>Send {esc(asset)} from {esc(wallet.label)}</b>\n{DIVIDER}\n"
        f"🎯 <b>To:</b> <code>{esc(dest)}</code>\n\n"
        f"Type the amount of <b>{esc(asset)}</b> to send, or tap <b>Send ALL</b>:",
        reply_markup=kb,
    )


async def _show_send_confirm(msg, wallet: VanityWalletRecord, asset: str, dest: str, raw_amount: str, force: bool = False) -> None:
    expired_warn = ""
    if _is_expired(wallet) and not force:
        expired_warn = "\n\n⏰ <i>This wallet is EXPIRED. Tap Force Send only if you intend to override.</i>"
        btn = InlineKeyboardButton("⚠️ Force Send Anyway", callback_data="s:force")
        extra = [InlineKeyboardButton("🧹 Sweep Instead", callback_data=f"sw:ask:{wallet.id}")]
        kb = InlineKeyboardMarkup([[btn], extra, [InlineKeyboardButton("❌ Cancel", callback_data=f"w:view:{wallet.id}")]])
    else:
        kb = InlineKeyboardMarkup(
            [
                [InlineKeyboardButton(f"✅ Confirm Send {raw_amount.upper()} {asset}", callback_data="s:go")],
                [InlineKeyboardButton("❌ Cancel", callback_data=f"w:view:{wallet.id}")],
            ]
        )
    await _safe_edit(
        msg,
        f"📤 <b>Confirm Outgoing Transfer</b>\n{DIVIDER}\n"
        f"📍 <b>From:</b> <code>{esc(wallet.label)}</code> (<code>{esc(short_addr(wallet.address))}</code>)\n"
        f"🎯 <b>To:</b> <code>{esc(dest)}</code>\n"
        f"💰 <b>Amount:</b> <code>{esc(raw_amount.upper())} {esc(asset)}</code>"
        f"{expired_warn}",
        reply_markup=kb,
    )


async def handle_callback(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    query = update.callback_query
    if not query or not query.data:
        return
    data = query.data
    app_ctx = _ctx(context)
    is_admin = _is_admin(update, app_ctx)
    msg = query.message

    if data == "noop":
        await query.answer()
        return

    # Always dismiss Telegram spinner immediately
    await query.answer()

    # Public callbacks (accessible to everyone)
    if data == "pub:info":
        _clear_flow(context)
        await _safe_edit(
            msg,
            public_info_card(),
            reply_markup=InlineKeyboardMarkup(
                [
                    [InlineKeyboardButton("🔍 Verify Escrow Wallet", callback_data="ver:ask")],
                    [InlineKeyboardButton("◀️ Back", callback_data="nav:home")],
                ]
            ),
        )
        return

    if data == "ver:ask":
        _set_flow(context, msg, {"step": "ver_input"})
        prompt = (
            "🔍 <b>Verify Druhst Escrow Wallet</b>\n"
            f"{DIVIDER}\n"
            "Paste the full BSC <code>0x…</code> address"
            + (" (or wallet label)" if is_admin else "")
            + " to verify it on-chain:"
        )
        await _safe_edit(msg, prompt, reply_markup=cancel_kb("nav:home"))
        return

    if data.startswith("ver:w:"):
        wid = int(data.split(":")[2])
        rec = await app_ctx.db.get_wallet_by_id(wid)
        if not rec:
            await _safe_edit(msg, "❌ Wallet not found.", reply_markup=cancel_kb("nav:home", "🏠 Home"))
            return
        text, kb = await _render_verify_result(app_ctx, rec, is_admin)
        await _safe_edit(msg, text, reply_markup=kb)
        return

    if data == "nav:home":
        _clear_flow(context)
        text, kb = await _render_home(app_ctx, is_admin)
        await _safe_edit(msg, text, reply_markup=kb)
        return

    # Everything below is Admin-only
    if not is_admin:
        await _safe_edit(
            msg,
            "🔒 Admin access required.\nUse <b>Verify Escrow Wallet</b> to check any Druhst address.",
            reply_markup=public_home_kb(),
        )
        return

    # Settings submenu
    if data == "nav:settings":
        _clear_flow(context)
        prefix, suffix = await app_ctx.get_vanity_defaults()
        pat = f"0x{prefix or '*'}…{suffix or '*'}"
        await _safe_edit(
            msg,
            f"⚙️ <b>Settings</b>\n{DIVIDER}\n"
            f"🎨 <b>Branding:</b> <code>{esc(pat)}</code>\n"
            f"⏳ <b>Default TTL:</b> <code>{app_ctx.settings.default_wallet_ttl_days:g}</code> days",
            reply_markup=settings_kb(),
        )
        return

    # System status
    if data == "nav:status":
        _clear_flow(context)
        text, kb = await _render_status(app_ctx)
        await _safe_edit(msg, text, reply_markup=kb)
        return

    # Branding menu
    if data == "brand:menu":
        _clear_flow(context)
        text, kb = await _render_branding_menu(app_ctx)
        await _safe_edit(msg, text, reply_markup=kb)
        return

    if data.startswith("brand:set:"):
        _, _, raw_p, raw_s = data.split(":")
        p = "" if raw_p == "-" else raw_p
        s = "" if raw_s == "-" else raw_s
        await app_ctx.db.set_kv("vanity_prefix", p)
        await app_ctx.db.set_kv("vanity_suffix", s)
        await app_ctx.db.log_audit(update.effective_user.id, "set_vanity", f"prefix={p} suffix={s}")
        text, kb = await _render_branding_menu(app_ctx)
        await _safe_edit(msg, "✅ <b>Branding updated!</b>\n\n" + text, reply_markup=kb)
        return

    if data == "brand:custom":
        _set_flow(context, msg, {"step": "brand_custom"})
        await _safe_edit(
            msg,
            "🎨 <b>Custom Vanity Branding</b>\n"
            f"{DIVIDER}\n"
            "Reply with <code>&lt;prefix&gt; &lt;suffix&gt;</code> (hex <code>0-9, a-f</code>, use <code>-</code> for empty).\n"
            "Example: <code>d7 57</code> or <code>dead -</code>",
            reply_markup=cancel_kb("brand:menu", "◀️ Back"),
        )
        return

    # Create wallet (simplified 2-tap flow)
    if data == "c:start":
        _set_flow(context, msg, {"step": "c_label"})
        await _safe_edit(
            msg,
            f"✨ <b>New Wallet</b>\n{DIVIDER}\n"
            "Type a short name (e.g. <code>deal_1</code>) or tap <b>Auto Name</b>:",
            reply_markup=InlineKeyboardMarkup(
                [
                    [InlineKeyboardButton("⚡ Auto Name", callback_data="c:auto")],
                    [InlineKeyboardButton("❌ Cancel", callback_data="nav:home")],
                ]
            ),
        )
        return

    if data == "c:auto":
        label = f"deal_{secrets.token_hex(2)}"
        while await app_ctx.db.get_wallet(label):
            label = f"deal_{secrets.token_hex(2)}"
        flow = {"label": label, "step": "c_pattern"}
        _set_flow(context, msg, flow)
        await _show_create_pattern_step(app_ctx, msg, label)
        return

    if data == "c:back":
        flow = context.user_data.get("flow") or {}
        if "label" not in flow:
            await _safe_edit(msg, "Session expired.", reply_markup=admin_home_kb())
            return
        flow["step"] = "c_pattern"
        _set_flow(context, msg, flow)
        await _show_create_pattern_step(app_ctx, msg, flow["label"])
        return

    if data == "c:cust":
        flow = context.user_data.get("flow") or {}
        if "label" not in flow:
            await _safe_edit(msg, "Session expired.", reply_markup=admin_home_kb())
            return
        _set_flow(context, msg, flow)
        await _show_create_custom_step(app_ctx, msg, flow["label"])
        return

    if data.startswith("c:quick:"):
        flow = context.user_data.get("flow") or {}
        if "label" not in flow:
            await _safe_edit(msg, "Session expired.", reply_markup=admin_home_kb())
            return
        label = flow["label"]
        mode = data.split(":")[2]
        _clear_flow(context)
        if mode == "mn12":
            await _execute_create_wallet(
                app_ctx,
                label=label,
                prefix="",
                suffix="",
                ttl_days=app_ctx.settings.default_wallet_ttl_days,
                auto_sweep=False,
                default_dest=None,
                admin_id=update.effective_user.id,
                status_msg=msg,
                key_mode="mnemonic",
                mnemonic_words=12,
            )
        else:
            p, s = await app_ctx.get_vanity_defaults()
            await _execute_create_wallet(
                app_ctx,
                label=label,
                prefix=p,
                suffix=s,
                ttl_days=app_ctx.settings.default_wallet_ttl_days,
                auto_sweep=False,
                default_dest=None,
                admin_id=update.effective_user.id,
                status_msg=msg,
                key_mode="hex",
            )
        return

    if data.startswith("c:pat:"):
        flow = context.user_data.get("flow") or {}
        if "label" not in flow:
            await _safe_edit(msg, "Session expired. Tap Create Wallet again.", reply_markup=admin_home_kb())
            return
        choice = data.split(":")[2]
        if choice == "def":
            p, s = await app_ctx.get_vanity_defaults()
            flow.update({"prefix": p, "suffix": s, "key_mode": "hex", "step": "c_ttl"})
            _set_flow(context, msg, flow)
            await _show_create_ttl_step(msg, flow)
        elif choice == "rnd":
            flow.update({"prefix": "", "suffix": "", "key_mode": "hex", "step": "c_ttl"})
            _set_flow(context, msg, flow)
            await _show_create_ttl_step(msg, flow)
        elif choice in ("mn12", "mn24"):
            words = 12 if choice == "mn12" else 24
            flow.update(
                {
                    "prefix": "",
                    "suffix": "",
                    "key_mode": "mnemonic",
                    "mnemonic_words": words,
                    "step": "c_ttl",
                }
            )
            _set_flow(context, msg, flow)
            await _show_create_ttl_step(msg, flow)
        elif choice == "cust":
            flow["key_mode"] = "hex"
            flow["step"] = "c_custom_pat"
            _set_flow(context, msg, flow)
            await _safe_edit(
                msg,
                f"🎨 <b>Custom Pattern for {esc(flow['label'])}</b>\n"
                f"{DIVIDER}\n"
                "Reply with <code>&lt;prefix&gt; &lt;suffix&gt;</code> (hex <code>0-9, a-f</code>, use <code>-</code> for empty).\n"
                "Example: <code>d7 57</code> or <code>ab -</code>",
                reply_markup=cancel_kb("nav:home"),
            )
        return

    if data.startswith("c:ttl:"):
        flow = context.user_data.get("flow") or {}
        if "label" not in flow:
            await _safe_edit(msg, "Session expired.", reply_markup=admin_home_kb())
            return
        choice = data.split(":")[2]
        if choice == "cust":
            flow["step"] = "c_custom_ttl"
            _set_flow(context, msg, flow)
            await _safe_edit(
                msg,
                "⏳ <b>Custom Holding Window</b>\n"
                "Reply with number of days (e.g. <code>0.5</code>, <code>4</code>, <code>14</code>):",
                reply_markup=cancel_kb("nav:home"),
            )
        else:
            flow.update({"ttl_days": float(choice), "auto_sweep": False, "step": "c_confirm"})
            _set_flow(context, msg, flow)
            await _show_create_confirm_step(msg, flow)
        return

    if data.startswith("c:sw:"):
        flow = context.user_data.get("flow") or {}
        if "label" not in flow:
            await _safe_edit(msg, "Session expired.", reply_markup=admin_home_kb())
            return
        flow["auto_sweep"] = data.endswith("1")
        _set_flow(context, msg, flow)
        await _show_create_confirm_step(msg, flow)
        return

    if data == "c:go":
        flow = context.user_data.get("flow") or {}
        if "label" not in flow or "ttl_days" not in flow:
            await _safe_edit(msg, "Session expired.", reply_markup=admin_home_kb())
            return
        _clear_flow(context)
        await _execute_create_wallet(
            app_ctx,
            label=flow["label"],
            prefix=flow.get("prefix", ""),
            suffix=flow.get("suffix", ""),
            ttl_days=float(flow["ttl_days"]),
            auto_sweep=bool(flow.get("auto_sweep", False)),
            default_dest=None,
            admin_id=update.effective_user.id,
            status_msg=msg,
            key_mode=str(flow.get("key_mode", "hex")),
            mnemonic_words=int(flow.get("mnemonic_words", 12)),
        )
        return

    # Wallet list & detail
    if data.startswith("w:list:"):
        _clear_flow(context)
        _, _, status_filter, page_s = data.split(":")
        page = int(page_s)
        db_status = None if status_filter == "all" else status_filter
        wallets = await app_ctx.db.list_wallets(status=db_status, limit=100)
        title = {
            "all": "All Wallets",
            "active": "Active Wallets",
            "expired": "Expired Wallets",
            "closed": "Closed Wallets",
        }.get(status_filter, "Wallets")
        await _safe_edit(
            msg,
            f"👛 <b>{title}</b>  <i>({len(wallets)})</i>\n{DIVIDER}\nSelect a wallet to manage:",
            reply_markup=wallet_list_kb(wallets, status_filter, page, mode="view"),
        )
        return

    if data.startswith("w:view:"):
        _clear_flow(context)
        wid = int(data.split(":")[2])
        rec = await app_ctx.db.get_wallet_by_id(wid)
        if not rec:
            await _safe_edit(msg, "❌ Wallet not found.", reply_markup=admin_home_kb())
            return
        text, kb = await _render_wallet_detail(app_ctx, rec)
        await _safe_edit(msg, text, reply_markup=kb)
        return

    if data.startswith("w:more:"):
        wid = int(data.split(":")[2])
        rec = await app_ctx.db.get_wallet_by_id(wid)
        if not rec:
            await _safe_edit(msg, "❌ Wallet not found.", reply_markup=admin_home_kb())
            return
        await _safe_edit(
            msg,
            f"⋯ <b>More Options · {esc(rec.label)}</b>\n{DIVIDER}\n"
            f"📍 <code>{esc(short_addr(rec.address))}</code>\n"
            f"⏳ {format_expiry(rec.expires_at)}",
            reply_markup=wallet_more_kb(rec),
        )
        return

    # Extend TTL
    if data.startswith("ext:menu:"):
        wid = int(data.split(":")[2])
        rec = await app_ctx.db.get_wallet_by_id(wid)
        if not rec:
            await _safe_edit(msg, "❌ Wallet not found.", reply_markup=admin_home_kb())
            return
        kb = InlineKeyboardMarkup(
            [
                [
                    InlineKeyboardButton("+1 Day", callback_data=f"ext:add:{wid}:1"),
                    InlineKeyboardButton("+2 Days", callback_data=f"ext:add:{wid}:2"),
                ],
                [
                    InlineKeyboardButton("+3 Days", callback_data=f"ext:add:{wid}:3"),
                    InlineKeyboardButton("+7 Days", callback_data=f"ext:add:{wid}:7"),
                ],
                [InlineKeyboardButton("◀️ Back", callback_data=f"w:view:{wid}")],
            ]
        )
        await _safe_edit(
            msg,
            f"⏳ <b>Extend TTL · {esc(rec.label)}</b>\n{DIVIDER}\n"
            f"Current: {format_expiry(rec.expires_at)}\n\n"
            "Add more time to the active holding window:",
            reply_markup=kb,
        )
        return

    if data.startswith("ext:add:"):
        _, _, wid_s, days_s = data.split(":")
        wid, extra_days = int(wid_s), float(days_s)
        rec = await app_ctx.db.get_wallet_by_id(wid)
        if not rec:
            await _safe_edit(msg, "❌ Wallet not found.", reply_markup=admin_home_kb())
            return
        base = max(int(time.time()), rec.expires_at or int(time.time()))
        new_exp = int(base + extra_days * 86_400)
        await app_ctx.db.update_wallet_ttl(wid, new_exp)
        await app_ctx.db.log_audit(update.effective_user.id, "extend_ttl", f"wallet={rec.label} +{extra_days}d")
        updated = await app_ctx.db.get_wallet_by_id(wid)
        text, kb = await _render_wallet_detail(app_ctx, updated)
        await _safe_edit(msg, f"✅ <b>Extended by +{extra_days:g}d!</b>\n\n" + text, reply_markup=kb)
        return

    # Export Key / BIP-39 Mnemonic (DM only)
    if data.startswith("key:ask:"):
        wid = int(data.split(":")[2])
        if update.effective_chat and update.effective_chat.type != "private":
            await _safe_edit(
                msg,
                "🛡️ For security, private keys and seed phrases can only be revealed in a <b>private DM</b> with DruhstBot.",
                reply_markup=cancel_kb(f"w:view:{wid}", "◀️ Back"),
            )
            return
        rec = await app_ctx.db.get_wallet_by_id(wid)
        if not rec:
            await _safe_edit(msg, "❌ Wallet not found.", reply_markup=admin_home_kb())
            return
        desc = (
            "• Reveals the <b>hex private key</b> and the <b>BIP-39 mnemonic phrase</b>.\n"
            if rec.key_type == "mnemonic" and rec.encrypted_mnemonic
            else "• Reveals the <b>single hexadecimal private key</b> (importable in MetaMask/Trust Wallet).\n"
        )
        kb = InlineKeyboardMarkup(
            [
                [InlineKeyboardButton("🔓 Reveal Key Material", callback_data=f"key:go:{wid}")],
                [InlineKeyboardButton("◀️ Cancel", callback_data=f"w:view:{wid}")],
            ]
        )
        await _safe_edit(
            msg,
            f"🔑 <b>Export Key · {esc(rec.label)}</b>\n{DIVIDER}\n"
            f"{desc}"
            "• Anyone with this secret has full control of the wallet.\n"
            "• For read-only balance checks, share the <b>Verify Card</b> instead!",
            reply_markup=kb,
        )
        return

    if data.startswith("key:go:"):
        if update.effective_chat and update.effective_chat.type != "private":
            return
        wid = int(data.split(":")[2])
        rec = await app_ctx.db.get_wallet_by_id(wid)
        if not rec:
            await _safe_edit(msg, "❌ Wallet not found.", reply_markup=admin_home_kb())
            return
        priv_key = app_ctx.decrypt_wallet_key(rec)
        mnemonic = app_ctx.decrypt_wallet_mnemonic(rec)
        await app_ctx.db.log_audit(update.effective_user.id, "export_key", f"wallet={rec.label}")
        mnemonic_section = ""
        if mnemonic:
            mnemonic_section = (
                f"\n\n<b>BIP-39 Mnemonic Phrase ({len(mnemonic.split())} words):</b>\n"
                f"<code>{esc(mnemonic)}</code>\n"
                f"<i>Derivation Path:</i> <code>{esc(DEFAULT_DERIVATION_PATH)}</code>"
            )
        await _safe_edit(
            msg,
            f"🔑 <b>Wallet Key Export · {esc(rec.label)}</b>\n{DIVIDER}\n"
            f"📍 <code>{esc(rec.address)}</code>\n\n"
            f"<b>Hex Private Key:</b>\n<code>{esc(priv_key)}</code>"
            f"{mnemonic_section}\n\n"
            "<i>Tap below to remove this sensitive message once saved.</i>",
            reply_markup=InlineKeyboardMarkup(
                [
                    [InlineKeyboardButton("🗑 Hide & Delete Message", callback_data="key:del")],
                    [InlineKeyboardButton("◀️ Back to Wallet", callback_data=f"w:view:{wid}")],
                ]
            ),
        )
        return

    if data == "key:del":
        try:
            await msg.delete()
        except Exception:
            await _safe_edit(msg, "<i>Message cleared.</i>", reply_markup=admin_home_kb())
        return

    # Fund flow
    if data.startswith("f:pick:"):
        _clear_flow(context)
        page = int(data.split(":")[2])
        wallets = await app_ctx.db.list_wallets(limit=100)
        await _safe_edit(
            msg,
            f"💸 <b>Fund Vanity Wallet</b>\n{DIVIDER}\nSelect a wallet to fund from Central Wallet:",
            reply_markup=wallet_list_kb(wallets, "all", page, mode="fund"),
        )
        return

    if data.startswith("f:w:"):
        wid = int(data.split(":")[2])
        rec = await app_ctx.db.get_wallet_by_id(wid)
        if not rec:
            await _safe_edit(msg, "❌ Wallet not found.", reply_markup=admin_home_kb())
            return
        _clear_flow(context)
        await _safe_edit(
            msg,
            f"💸 <b>Fund {esc(rec.label)}</b>\n{DIVIDER}\nChoose the asset to send from Central Wallet:",
            reply_markup=asset_picker_kb(
                wid, list(app_ctx.w3.token_addresses.keys()), "f:a", f"w:view:{wid}"
            ),
        )
        return

    if data.startswith("f:a:"):
        _, _, wid_s, asset = data.split(":")
        wid = int(wid_s)
        rec = await app_ctx.db.get_wallet_by_id(wid)
        if not rec:
            await _safe_edit(msg, "❌ Wallet not found.", reply_markup=admin_home_kb())
            return
        if asset == "_custom":
            _set_flow(context, msg, {"step": "f_custom_token", "wallet_id": wid})
            await _safe_edit(
                msg,
                "🪙 <b>Custom BEP-20 Token</b>\nReply with the BEP-20 contract address (<code>0x…</code>):",
                reply_markup=cancel_kb(f"f:w:{wid}", "◀️ Back"),
            )
            return
        _set_flow(context, msg, {"step": "f_amount", "wallet_id": wid, "asset": asset})
        await _show_fund_amount_step(msg, rec, asset)
        return

    if data.startswith("f:amt:"):
        flow = context.user_data.get("flow") or {}
        if "wallet_id" not in flow or "asset" not in flow:
            await _safe_edit(msg, "Session expired.", reply_markup=admin_home_kb())
            return
        val = data.split(":")[2]
        rec = await app_ctx.db.get_wallet_by_id(int(flow["wallet_id"]))
        if not rec:
            await _safe_edit(msg, "❌ Wallet not found.", reply_markup=admin_home_kb())
            return
        if val == "cust":
            flow["step"] = "f_amount"
            _set_flow(context, msg, flow)
            await _safe_edit(
                msg,
                f"💸 <b>Custom {esc(flow['asset'])} Amount</b>\nReply with the amount to fund:",
                reply_markup=cancel_kb(f"f:w:{rec.id}", "◀️ Back"),
            )
            return
        flow["amount"] = val
        flow["step"] = "f_confirm"
        _set_flow(context, msg, flow)
        await _show_fund_confirm(msg, app_ctx, rec, flow["asset"], val)
        return

    if data == "f:go":
        flow = context.user_data.get("flow") or {}
        if not all(k in flow for k in ("wallet_id", "asset", "amount")):
            await _safe_edit(msg, "Session expired.", reply_markup=admin_home_kb())
            return
        rec = await app_ctx.db.get_wallet_by_id(int(flow["wallet_id"]))
        _clear_flow(context)
        if not rec:
            await _safe_edit(msg, "❌ Wallet not found.", reply_markup=admin_home_kb())
            return
        await _execute_fund(
            app_ctx,
            wallet=rec,
            asset=flow["asset"],
            raw_amount=flow["amount"],
            admin_id=update.effective_user.id,
            status_msg=msg,
        )
        return

    # Send flow
    if data.startswith("s:pick:"):
        _clear_flow(context)
        page = int(data.split(":")[2])
        wallets = await app_ctx.db.list_wallets(limit=100)
        await _safe_edit(
            msg,
            f"📤 <b>Send Funds</b>\n{DIVIDER}\nSelect the vanity wallet to send from:",
            reply_markup=wallet_list_kb(wallets, "all", page, mode="send"),
        )
        return

    if data.startswith("s:w:"):
        wid = int(data.split(":")[2])
        rec = await app_ctx.db.get_wallet_by_id(wid)
        if not rec:
            await _safe_edit(msg, "❌ Wallet not found.", reply_markup=admin_home_kb())
            return
        _clear_flow(context)
        await _safe_edit(
            msg,
            f"📤 <b>Send from {esc(rec.label)}</b>\n{DIVIDER}\nChoose asset to send:",
            reply_markup=asset_picker_kb(
                wid, list(app_ctx.w3.token_addresses.keys()), "s:a", f"w:view:{wid}"
            ),
        )
        return

    if data.startswith("s:a:"):
        _, _, wid_s, asset = data.split(":")
        wid = int(wid_s)
        rec = await app_ctx.db.get_wallet_by_id(wid)
        if not rec:
            await _safe_edit(msg, "❌ Wallet not found.", reply_markup=admin_home_kb())
            return
        if asset == "_custom":
            _set_flow(context, msg, {"step": "s_custom_token", "wallet_id": wid})
            await _safe_edit(
                msg,
                "🪙 <b>Custom BEP-20 Token</b>\nReply with the BEP-20 contract address (<code>0x…</code>):",
                reply_markup=cancel_kb(f"s:w:{wid}", "◀️ Back"),
            )
            return
        _set_flow(context, msg, {"step": "s_dest", "wallet_id": wid, "asset": asset})
        kb = InlineKeyboardMarkup(
            [
                [InlineKeyboardButton("🏦 Central Wallet", callback_data="s:dest:central")],
                [InlineKeyboardButton("◀️ Back", callback_data=f"s:w:{wid}")],
            ]
        )
        await _safe_edit(
            msg,
            f"📤 <b>Send {esc(asset)} from {esc(rec.label)}</b>\n{DIVIDER}\n"
            "Paste the destination BSC address (<code>0x…</code>), or tap <b>Central Wallet</b>:",
            reply_markup=kb,
        )
        return

    if data == "s:dest:central":
        flow = context.user_data.get("flow") or {}
        if "wallet_id" not in flow or "asset" not in flow:
            await _safe_edit(msg, "Session expired.", reply_markup=admin_home_kb())
            return
        rec = await app_ctx.db.get_wallet_by_id(int(flow["wallet_id"]))
        if not rec:
            await _safe_edit(msg, "❌ Wallet not found.", reply_markup=admin_home_kb())
            return
        flow["dest"] = app_ctx.central_address
        flow["step"] = "s_amount"
        _set_flow(context, msg, flow)
        await _show_send_amount_step(msg, rec, flow["asset"], app_ctx.central_address)
        return

    if data == "s:amt:all":
        flow = context.user_data.get("flow") or {}
        if not all(k in flow for k in ("wallet_id", "asset", "dest")):
            await _safe_edit(msg, "Session expired.", reply_markup=admin_home_kb())
            return
        rec = await app_ctx.db.get_wallet_by_id(int(flow["wallet_id"]))
        if not rec:
            await _safe_edit(msg, "❌ Wallet not found.", reply_markup=admin_home_kb())
            return
        flow["amount"] = "all"
        flow["step"] = "s_confirm"
        _set_flow(context, msg, flow)
        await _show_send_confirm(msg, rec, flow["asset"], flow["dest"], "all", force=False)
        return

    if data == "s:force":
        flow = context.user_data.get("flow") or {}
        if not all(k in flow for k in ("wallet_id", "asset", "dest", "amount")):
            await _safe_edit(msg, "Session expired.", reply_markup=admin_home_kb())
            return
        rec = await app_ctx.db.get_wallet_by_id(int(flow["wallet_id"]))
        if not rec:
            await _safe_edit(msg, "❌ Wallet not found.", reply_markup=admin_home_kb())
            return
        await _show_send_confirm(msg, rec, flow["asset"], flow["dest"], flow["amount"], force=True)
        return

    if data == "s:go":
        flow = context.user_data.get("flow") or {}
        if not all(k in flow for k in ("wallet_id", "asset", "dest", "amount")):
            await _safe_edit(msg, "Session expired.", reply_markup=admin_home_kb())
            return
        rec = await app_ctx.db.get_wallet_by_id(int(flow["wallet_id"]))
        _clear_flow(context)
        if not rec:
            await _safe_edit(msg, "❌ Wallet not found.", reply_markup=admin_home_kb())
            return
        await _execute_send(
            app_ctx,
            wallet=rec,
            asset=flow["asset"],
            dest=flow["dest"],
            raw_amount=flow["amount"],
            admin_id=update.effective_user.id,
            status_msg=msg,
        )
        return

    # Sweep flow
    if data.startswith("sw:pick:"):
        _clear_flow(context)
        page = int(data.split(":")[2])
        wallets = await app_ctx.db.list_wallets(limit=100)
        await _safe_edit(
            msg,
            f"🧹 <b>Sweep &amp; Close Wallet</b>\n{DIVIDER}\nSelect a wallet to drain back to Central Wallet:",
            reply_markup=wallet_list_kb(wallets, "all", page, mode="sweep"),
        )
        return

    if data.startswith("sw:ask:"):
        wid = int(data.split(":")[2])
        rec = await app_ctx.db.get_wallet_by_id(wid)
        if not rec:
            await _safe_edit(msg, "❌ Wallet not found.", reply_markup=admin_home_kb())
            return
        target = rec.default_destination or app_ctx.central_address
        kb = InlineKeyboardMarkup(
            [
                [InlineKeyboardButton("✅ Confirm Sweep & Close", callback_data=f"sw:go:{wid}")],
                [InlineKeyboardButton("❌ Cancel", callback_data=f"w:view:{wid}")],
            ]
        )
        await _safe_edit(
            msg,
            f"🧹 <b>Confirm Sweep &amp; Close</b>\n{DIVIDER}\n"
            f"📍 <b>Wallet:</b> {status_emoji(rec.status)} <code>{esc(rec.label)}</code>\n"
            f"🎯 <b>Target:</b> <code>{esc(target)}</code>\n\n"
            "All configured BEP-20 tokens will be swept first, then remaining BNB (minus gas), "
            "and this wallet will be marked <b>CLOSED</b>.",
            reply_markup=kb,
        )
        return

    if data.startswith("sw:go:"):
        wid = int(data.split(":")[2])
        rec = await app_ctx.db.get_wallet_by_id(wid)
        if not rec:
            await _safe_edit(msg, "❌ Wallet not found.", reply_markup=admin_home_kb())
            return
        await _safe_edit(msg, f"🧹 Sweeping <b>{esc(rec.label)}</b>…")
        summaries = await sweep_wallet_to_destination(
            app_ctx, wid, created_by=update.effective_user.id, close_wallet=True
        )
        body = "• " + "\n• ".join(esc(s) for s in summaries) if summaries else "<i>No balances found to sweep.</i>"
        await _safe_edit(
            msg,
            f"✅ <b>Sweep Complete · {esc(rec.label)}</b>\n{DIVIDER}\n{body}",
            reply_markup=InlineKeyboardMarkup(
                [
                    [InlineKeyboardButton("👛 Open Wallet", callback_data=f"w:view:{wid}")],
                    [InlineKeyboardButton("🏠 Home", callback_data="nav:home")],
                ]
            ),
        )
        return

    # History pagination
    if data.startswith("hist:"):
        _clear_flow(context)
        page = int(data.split(":")[1])
        txs = await app_ctx.db.list_transactions(limit=60)
        await _safe_edit(
            msg,
            history_card(txs, app_ctx.settings.bsc_chain_id, page),
            reply_markup=history_kb(len(txs), page),
        )
        return


# ─────────────────────────────────────────────────────────────────────────────
# Guided Text-Input Router for Inline Wizards
# ─────────────────────────────────────────────────────────────────────────────


async def handle_text_input(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    flow = context.user_data.get("flow")
    if not flow or not update.effective_message or not update.effective_message.text:
        return

    app_ctx = _ctx(context)
    is_admin = _is_admin(update, app_ctx)
    step = flow.get("step")
    raw = update.effective_message.text.strip()

    # Keep DM sleek by deleting the user's plain-text wizard input and editing the card in place
    await _delete_user_msg_silently(update)

    # Public verify address input
    if step == "ver_input":
        _clear_flow(context)
        if not is_admin and not Web3.is_address(raw):
            await _edit_flow_or_reply(
                update,
                context,
                "❌ Please send a valid full <code>0x…</code> BSC address.",
                reply_markup=public_home_kb(),
            )
            return
        rec = await app_ctx.db.get_wallet(raw)
        if not rec:
            await _edit_flow_or_reply(
                update,
                context,
                "🚫 <b>NOT FOUND IN DRUHST REGISTRY</b>\n"
                f"{DIVIDER}\n"
                "This address was not issued by this DruhstBot instance.\n\n"
                f"{ANTI_POISON_WARNING}",
                reply_markup=public_home_kb() if not is_admin else admin_home_kb(),
            )
            return
        text, kb = await _render_verify_result(app_ctx, rec, is_admin)
        await _edit_flow_or_reply(update, context, text, reply_markup=kb)
        return

    if not is_admin:
        _clear_flow(context)
        return

    class _MsgProxy:
        def __init__(self, chat_id: int, message_id: int) -> None:
            self.chat_id = chat_id
            self.message_id = message_id

        async def edit_text(self, text: str, **kwargs) -> None:
            await context.bot.edit_message_text(
                chat_id=self.chat_id,
                message_id=self.message_id,
                text=text,
                **kwargs,
            )

    proxy = None
    if flow.get("chat_id") and flow.get("message_id"):
        proxy = _MsgProxy(flow["chat_id"], flow["message_id"])

    # Create wallet steps
    if step == "c_label":
        label = raw.replace(" ", "_")[:40]
        if await app_ctx.db.get_wallet(label):
            await _edit_flow_or_reply(
                update,
                context,
                f"❌ A wallet named <code>{esc(label)}</code> already exists. Enter a different label:",
                reply_markup=cancel_kb("nav:home"),
            )
            return
        flow["label"] = label
        flow["step"] = "c_pattern"
        _set_flow(context, proxy, flow)
        if proxy:
            await _show_create_pattern_step(app_ctx, proxy, label)
        return

    if step == "c_custom_pat":
        parts = raw.split()
        if len(parts) != 2:
            await _edit_flow_or_reply(
                update,
                context,
                "❌ Send two values separated by space: <code>&lt;prefix|-&gt; &lt;suffix|-&gt;</code> (e.g. <code>d7 57</code>):",
                reply_markup=cancel_kb("nav:home"),
            )
            return
        try:
            prefix = normalize_hex_pattern("" if parts[0] == "-" else parts[0], "prefix")
            suffix = normalize_hex_pattern("" if parts[1] == "-" else parts[1], "suffix")
            if len(prefix) + len(suffix) > 6:
                raise ValueError("Keep prefix + suffix <= 6 hex chars.")
        except ValueError as exc:
            await _edit_flow_or_reply(
                update, context, f"❌ {esc(exc)}\nTry again:", reply_markup=cancel_kb("nav:home")
            )
            return
        flow.update({"prefix": prefix, "suffix": suffix, "step": "c_ttl"})
        _set_flow(context, proxy, flow)
        if proxy:
            await _show_create_ttl_step(proxy, flow)
        return

    if step == "c_custom_ttl":
        try:
            days = float(raw)
            if days <= 0:
                raise ValueError
        except ValueError:
            await _edit_flow_or_reply(
                update,
                context,
                "❌ Enter a positive number of days (e.g. <code>2.5</code>):",
                reply_markup=cancel_kb("nav:home"),
            )
            return
        flow.update({"ttl_days": days, "auto_sweep": False, "step": "c_confirm"})
        _set_flow(context, proxy, flow)
        if proxy:
            await _show_create_confirm_step(proxy, flow)
        return

    # Branding custom input
    if step == "brand_custom":
        parts = raw.split()
        if len(parts) != 2:
            await _edit_flow_or_reply(
                update,
                context,
                "❌ Send <code>&lt;prefix|-&gt; &lt;suffix|-&gt;</code> (e.g. <code>d7 57</code>):",
                reply_markup=cancel_kb("brand:menu", "◀️ Back"),
            )
            return
        try:
            prefix = normalize_hex_pattern("" if parts[0] == "-" else parts[0], "prefix")
            suffix = normalize_hex_pattern("" if parts[1] == "-" else parts[1], "suffix")
            if len(prefix) + len(suffix) > 6:
                raise ValueError("Keep prefix + suffix <= 6 hex chars.")
        except ValueError as exc:
            await _edit_flow_or_reply(
                update, context, f"❌ {esc(exc)}\nTry again:", reply_markup=cancel_kb("brand:menu", "◀️ Back")
            )
            return
        await app_ctx.db.set_kv("vanity_prefix", prefix)
        await app_ctx.db.set_kv("vanity_suffix", suffix)
        await app_ctx.db.log_audit(update.effective_user.id, "set_vanity", f"prefix={prefix} suffix={suffix}")
        _clear_flow(context)
        text, kb = await _render_branding_menu(app_ctx)
        await _edit_flow_or_reply(update, context, "✅ <b>Branding updated!</b>\n\n" + text, reply_markup=kb)
        return

    # Fund custom token / amount
    if step == "f_custom_token":
        if not Web3.is_address(raw):
            await _edit_flow_or_reply(
                update,
                context,
                "❌ Invalid BEP-20 contract address. Send a valid <code>0x…</code> address:",
                reply_markup=cancel_kb(f"f:w:{flow['wallet_id']}", "◀️ Back"),
            )
            return
        try:
            sym, tok_addr, _ = await asyncio.to_thread(app_ctx.w3.resolve_token, raw)
        except Exception as exc:
            await _edit_flow_or_reply(
                update,
                context,
                f"❌ Could not read token contract: {esc(exc)}",
                reply_markup=cancel_kb(f"f:w:{flow['wallet_id']}", "◀️ Back"),
            )
            return
        rec = await app_ctx.db.get_wallet_by_id(int(flow["wallet_id"]))
        flow.update({"asset": tok_addr, "asset_display": sym, "step": "f_amount"})
        _set_flow(context, proxy, flow)
        if proxy and rec:
            await _show_fund_amount_step(proxy, rec, sym)
        return

    if step == "f_amount":
        rec = await app_ctx.db.get_wallet_by_id(int(flow["wallet_id"]))
        if not rec:
            _clear_flow(context)
            return
        display_asset = flow.get("asset_display", flow["asset"])
        try:
            if flow["asset"].upper() == "BNB":
                parse_amount_to_units(raw, 18)
            else:
                _, _, dec = await asyncio.to_thread(app_ctx.w3.resolve_token, flow["asset"])
                parse_amount_to_units(raw, dec)
        except Exception as exc:
            await _edit_flow_or_reply(
                update, context, f"❌ {esc(exc)}\nEnter a valid amount:", reply_markup=cancel_kb(f"f:w:{rec.id}", "◀️ Back")
            )
            return
        flow.update({"amount": raw, "step": "f_confirm"})
        _set_flow(context, proxy, flow)
        if proxy:
            await _show_fund_confirm(proxy, app_ctx, rec, display_asset, raw)
        return

    # Send custom token / destination / amount
    if step == "s_custom_token":
        if not Web3.is_address(raw):
            await _edit_flow_or_reply(
                update,
                context,
                "❌ Invalid BEP-20 contract address. Send a valid <code>0x…</code> address:",
                reply_markup=cancel_kb(f"s:w:{flow['wallet_id']}", "◀️ Back"),
            )
            return
        try:
            sym, tok_addr, _ = await asyncio.to_thread(app_ctx.w3.resolve_token, raw)
        except Exception as exc:
            await _edit_flow_or_reply(
                update,
                context,
                f"❌ Could not read token contract: {esc(exc)}",
                reply_markup=cancel_kb(f"s:w:{flow['wallet_id']}", "◀️ Back"),
            )
            return
        rec = await app_ctx.db.get_wallet_by_id(int(flow["wallet_id"]))
        flow.update({"asset": tok_addr, "asset_display": sym, "step": "s_dest"})
        _set_flow(context, proxy, flow)
        if proxy and rec:
            kb = InlineKeyboardMarkup(
                [
                    [InlineKeyboardButton("🏦 Central Wallet", callback_data="s:dest:central")],
                    [InlineKeyboardButton("◀️ Back", callback_data=f"s:w:{rec.id}")],
                ]
            )
            await _safe_edit(
                proxy,
                f"📤 <b>Send {esc(sym)} from {esc(rec.label)}</b>\n{DIVIDER}\n"
                "Paste the destination BSC address (<code>0x…</code>), or tap <b>Central Wallet</b>:",
                reply_markup=kb,
            )
        return

    if step == "s_dest":
        if not Web3.is_address(raw):
            await _edit_flow_or_reply(
                update,
                context,
                "❌ Invalid destination address. Paste a full <code>0x…</code> BSC address:",
                reply_markup=cancel_kb(f"s:w:{flow['wallet_id']}", "◀️ Back"),
            )
            return
        rec = await app_ctx.db.get_wallet_by_id(int(flow["wallet_id"]))
        dest = Web3.to_checksum_address(raw)
        flow.update({"dest": dest, "step": "s_amount"})
        _set_flow(context, proxy, flow)
        if proxy and rec:
            await _show_send_amount_step(proxy, rec, flow.get("asset_display", flow["asset"]), dest)
        return

    if step == "s_amount":
        rec = await app_ctx.db.get_wallet_by_id(int(flow["wallet_id"]))
        if not rec:
            _clear_flow(context)
            return
        display_asset = flow.get("asset_display", flow["asset"])
        if raw.lower() != "all":
            try:
                if flow["asset"].upper() == "BNB":
                    parse_amount_to_units(raw, 18)
                else:
                    _, _, dec = await asyncio.to_thread(app_ctx.w3.resolve_token, flow["asset"])
                    parse_amount_to_units(raw, dec)
            except Exception as exc:
                await _edit_flow_or_reply(
                    update, context, f"❌ {esc(exc)}\nEnter a valid amount or <code>all</code>:", reply_markup=cancel_kb(f"s:w:{rec.id}", "◀️ Back")
                )
                return
        flow.update({"amount": raw.lower(), "step": "s_confirm"})
        _set_flow(context, proxy, flow)
        if proxy:
            await _show_send_confirm(proxy, rec, display_asset, flow["dest"], raw.lower(), force=False)
        return


def register_handlers(application) -> None:
    application.add_handler(CommandHandler(["start", "menu", "help"], cmd_start))
    application.add_handler(CommandHandler("status", cmd_status))
    application.add_handler(CommandHandler("set_vanity", cmd_set_vanity))
    application.add_handler(CommandHandler("create_wallet", cmd_create_wallet))
    application.add_handler(CommandHandler("create_mnemonic", cmd_create_mnemonic))
    application.add_handler(CommandHandler("wallets", cmd_wallets))
    application.add_handler(CommandHandler("wallet", cmd_wallet))
    application.add_handler(CommandHandler("verify", cmd_verify))
    application.add_handler(CommandHandler("extend_ttl", cmd_extend_ttl))
    application.add_handler(CommandHandler("export_key", cmd_export_key))
    application.add_handler(CommandHandler("verify_key", cmd_verify_key))
    application.add_handler(CommandHandler("fund_bnb", cmd_fund_bnb))
    application.add_handler(CommandHandler("fund_token", cmd_fund_token))
    application.add_handler(CommandHandler("send_bnb", cmd_send_bnb))
    application.add_handler(CommandHandler("send_token", cmd_send_token))
    application.add_handler(CommandHandler("sweep", cmd_sweep))
    application.add_handler(CommandHandler("history", cmd_history))
    application.add_handler(CallbackQueryHandler(handle_callback))
    application.add_handler(MessageHandler(filters.TEXT & ~filters.COMMAND, handle_text_input))
