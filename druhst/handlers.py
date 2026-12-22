from __future__ import annotations

import asyncio
import html
import logging
import time
from typing import Optional

from eth_account import Account
from telegram import Update
from telegram.constants import ParseMode
from telegram.ext import CommandHandler, ContextTypes
from web3 import Web3

from druhst.config import Settings
from druhst.crypto_store import (
    SecretCipher,
    combine_secret_2of2,
    normalize_private_key,
    split_secret_2of2,
)
from druhst.db import DruhstDatabase, VanityWalletRecord
from druhst.vanity import (
    estimate_expected_attempts,
    generate_vanity_wallet,
    normalize_hex_pattern,
)
from druhst.web3_service import (
    DruhstWeb3Service,
    explorer_base_url,
    format_units,
    parse_amount_to_units,
)

logger = logging.getLogger(__name__)

ANTI_POISON_WARNING = (
    "⚠️ <b>Verify the FULL address!</b> Prefix &amp; suffix patterns are for Druhst "
    "branding only—attackers can imitate short starting/ending characters (address "
    "poisoning). Always compare every character against BscScan before sending funds."
)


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


def _ctx(context: ContextTypes.DEFAULT_TYPE) -> DruhstContext:
    return context.application.bot_data["ctx"]


def _is_admin(update: Update, app_ctx: DruhstContext) -> bool:
    user = update.effective_user
    return bool(user and user.id in app_ctx.settings.admin_user_ids)


async def _require_admin(
    update: Update, app_ctx: DruhstContext, private_only: bool = False
) -> bool:
    msg = update.effective_message
    if not _is_admin(update, app_ctx):
        if msg:
            await msg.reply_text(
                "Unauthorized. Druhst admin commands are restricted.\n"
                "Tip: Anyone can verify a Druhst escrow wallet address with /verify <0x_address>."
            )
        return False
    if private_only and update.effective_chat and update.effective_chat.type != "private":
        if msg:
            try:
                await msg.delete()
            except Exception:
                pass
            await update.effective_chat.send_message(
                "For security, that command is only allowed in a private DM with DruhstBot."
            )
        return False
    return True


def _esc(val: object) -> str:
    return html.escape(str(val))


def _tx_link(chain_id: int, tx_hash: str) -> str:
    return f"{explorer_base_url(chain_id)}/tx/{tx_hash}"


def _addr_link(chain_id: int, address: str) -> str:
    return f"{explorer_base_url(chain_id)}/address/{address}"


def _format_expiry(expires_at: Optional[int]) -> str:
    if expires_at is None:
        return "No expiry"
    stamp = time.strftime("%Y-%m-%d %H:%M UTC", time.gmtime(expires_at))
    remaining = expires_at - int(time.time())
    if remaining <= 0:
        return f"{stamp} (EXPIRED)"
    hours = remaining / 3600
    if hours >= 48:
        return f"{stamp} ({hours / 24:.1f}d left)"
    return f"{stamp} ({hours:.1f}h left)"


def _format_snapshot_lines(snap: dict) -> list[str]:
    lines = [f"• BNB: <code>{_esc(snap['bnb_human'])}</code>"]
    for sym, info in snap["tokens"].items():
        if "error" in info:
            lines.append(f"• {_esc(sym)}: <i>unavailable</i>")
        else:
            lines.append(f"• {_esc(sym)}: <code>{_esc(info['balance_human'])}</code>")
    return lines


def _is_expired(record: VanityWalletRecord) -> bool:
    return bool(record.expires_at is not None and int(time.time()) >= record.expires_at)


async def cmd_start(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    app_ctx = _ctx(context)
    if not _is_admin(update, app_ctx):
        await update.effective_message.reply_text(
            "<b>Welcome to Druhst (DruhstBot)</b>\n"
            "Verify a Druhst BSC escrow vanity wallet address and inspect its live on-chain balance:\n"
            "<code>/verify &lt;0x_address&gt;</code>\n\n"
            f"{ANTI_POISON_WARNING}",
            parse_mode=ParseMode.HTML,
        )
        return

    prefix, suffix = await app_ctx.get_vanity_defaults()
    text = (
        "<b>Druhst (DruhstBot) — Admin Console</b>\n"
        "BSC vanity escrow wallets backed by your Central BSC Wallet (<code>.env</code>).\n\n"
        f"• Chain ID: <code>{app_ctx.settings.bsc_chain_id}</code>\n"
        f"• Central Wallet: <code>{_esc(app_ctx.central_address)}</code>\n"
        f"• Default branding: prefix=<code>{_esc(prefix or '-')}</code> "
        f"suffix=<code>{_esc(suffix or '-')}</code>\n"
        f"• Default TTL: <code>{app_ctx.settings.default_wallet_ttl_days}</code> days\n\n"
        "<b>Status &amp; Branding</b>\n"
        "/status — BSC RPC &amp; Central Wallet balances\n"
        "/set_vanity &lt;prefix|-&gt; &lt;suffix|-&gt; — Set default hex branding\n\n"
        "<b>Vanity Escrow Wallets</b>\n"
        "/create_wallet &lt;label&gt; [prefix|-] [suffix|-] [ttl_days|-] [dest|-] [auto_sweep:yes|no]\n"
        "/wallets — List vanity wallets &amp; expiry status\n"
        "/wallet &lt;label_or_id_or_addr&gt; — Details &amp; live balances\n"
        "/verify &lt;label_or_id_or_addr&gt; — Shareable 2-party verification card\n"
        "/extend_ttl &lt;label_or_id&gt; &lt;extra_days&gt; — Extend holding window\n"
        "/export_shares &lt;label_or_id&gt; — Generate 2-of-2 split key shares (DM only)\n"
        "/check_shares &lt;share1&gt; &lt;share2&gt; — Verify 2-of-2 shares (DM only)\n\n"
        "<b>Fund, Send &amp; Close</b>\n"
        "/fund_bnb &lt;label_or_id&gt; &lt;amount_bnb&gt; — Central → vanity wallet\n"
        "/fund_token &lt;label_or_id&gt; &lt;symbol_or_addr&gt; &lt;amount&gt; — Central → vanity wallet\n"
        "/send_bnb &lt;label_or_id&gt; &lt;dest&gt; &lt;amount|all&gt; [force] — Vanity → dest\n"
        "/send_token &lt;label_or_id&gt; &lt;symbol_or_addr&gt; &lt;dest&gt; &lt;amount|all&gt; [force]\n"
        "/sweep &lt;label_or_id&gt; — Sweep tokens &amp; BNB back to Central Wallet &amp; close\n"
        "/history [limit] — Recent ledger transactions\n\n"
        f"{ANTI_POISON_WARNING}"
    )
    await update.effective_message.reply_text(text, parse_mode=ParseMode.HTML)


async def cmd_status(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    app_ctx = _ctx(context)
    if not await _require_admin(update, app_ctx):
        return
    msg = update.effective_message
    prefix, suffix = await app_ctx.get_vanity_defaults()
    wallets = await app_ctx.db.list_wallets(limit=500)
    active_cnt = sum(1 for w in wallets if w.status == "active")
    expired_cnt = sum(1 for w in wallets if w.status == "expired")

    lines = ["<b>Druhst System Status</b>"]
    try:
        info = await asyncio.to_thread(app_ctx.w3.get_chain_info)
        lines.append(
            f"• BSC RPC: Connected (chainId <code>{info['chain_id']}</code>, "
            f"block <code>{info['block_number']}</code>, gas <code>{info['gas_price_gwei']}</code> gwei)"
        )
    except Exception as exc:
        lines.append(f"• BSC RPC: <b>Error</b> — {_esc(exc)}")

    lines.append(
        f"• Central Wallet: <a href=\"{_addr_link(app_ctx.settings.bsc_chain_id, app_ctx.central_address)}\">"
        f"<code>{_esc(app_ctx.central_address)}</code></a>"
    )
    try:
        snap = await asyncio.to_thread(app_ctx.w3.get_wallet_snapshot, app_ctx.central_address)
        lines.extend("  " + ln for ln in _format_snapshot_lines(snap))
    except Exception as exc:
        lines.append(f"  - Balance error: {_esc(exc)}")

    lines.append(
        f"• Branding defaults: prefix=<code>{_esc(prefix or '-')}</code> "
        f"suffix=<code>{_esc(suffix or '-')}</code>"
    )
    lines.append(
        f"• Wallets: <code>{len(wallets)}</code> total "
        f"(<code>{active_cnt}</code> active, <code>{expired_cnt}</code> expired)"
    )
    await msg.reply_text("\n".join(lines), parse_mode=ParseMode.HTML, disable_web_page_preview=True)


async def cmd_set_vanity(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    app_ctx = _ctx(context)
    if not await _require_admin(update, app_ctx):
        return
    msg = update.effective_message
    if len(context.args) != 2:
        await msg.reply_text(
            "Usage: /set_vanity <prefix|-> <suffix|->\n"
            "Use hex characters (0-9, a-f) only. Example: /set_vanity d7 57"
        )
        return

    raw_prefix = "" if context.args[0] == "-" else context.args[0]
    raw_suffix = "" if context.args[1] == "-" else context.args[1]
    try:
        prefix = normalize_hex_pattern(raw_prefix, "prefix")
        suffix = normalize_hex_pattern(raw_suffix, "suffix")
        if len(prefix) + len(suffix) > 6:
            raise ValueError("Keep combined prefix + suffix <= 6 hex chars (recommended <= 4-5).")
    except ValueError as exc:
        await msg.reply_text(str(exc))
        return

    await app_ctx.db.set_kv("vanity_prefix", prefix)
    await app_ctx.db.set_kv("vanity_suffix", suffix)
    await app_ctx.db.log_audit(
        update.effective_user.id, "set_vanity", f"prefix={prefix} suffix={suffix}"
    )
    est = estimate_expected_attempts(prefix, suffix)
    await msg.reply_text(
        f"Updated Druhst default vanity branding:\n"
        f"• Prefix: <code>{_esc(prefix or '-')}</code>\n"
        f"• Suffix: <code>{_esc(suffix or '-')}</code>\n"
        f"• Avg attempts: <code>{est:,}</code>\n\n"
        f"{ANTI_POISON_WARNING}",
        parse_mode=ParseMode.HTML,
    )


async def cmd_create_wallet(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    app_ctx = _ctx(context)
    if not await _require_admin(update, app_ctx):
        return
    msg = update.effective_message
    if not context.args:
        await msg.reply_text(
            "Usage: /create_wallet <label> [prefix|-] [suffix|-] [ttl_days|-] [destination|-] [auto_sweep:yes|no]\n"
            "Example: /create_wallet deal_104\n"
            "Example: /create_wallet deal_105 d7 57 3 0xSeller... yes"
        )
        return

    label = context.args[0].strip()
    if await app_ctx.db.get_wallet(label):
        await msg.reply_text(f"A wallet named '{label}' already exists.")
        return

    def_prefix, def_suffix = await app_ctx.get_vanity_defaults()
    raw_prefix = def_prefix if len(context.args) < 2 or context.args[1] == "-" else context.args[1]
    raw_suffix = def_suffix if len(context.args) < 3 or context.args[2] == "-" else context.args[2]

    ttl_days = app_ctx.settings.default_wallet_ttl_days
    if len(context.args) >= 4 and context.args[3] != "-":
        try:
            ttl_days = float(context.args[3])
            if ttl_days <= 0:
                raise ValueError
        except ValueError:
            await msg.reply_text("ttl_days must be a positive number (e.g. 2, 3, or 0.5).")
            return

    default_dest: Optional[str] = None
    if len(context.args) >= 5 and context.args[4] != "-":
        if not Web3.is_address(context.args[4]):
            await msg.reply_text("Invalid destination address.")
            return
        default_dest = Web3.to_checksum_address(context.args[4])

    auto_sweep = False
    if len(context.args) >= 6:
        flag = context.args[5].strip().lower()
        if flag in ("yes", "true", "1", "on"):
            auto_sweep = True
        elif flag in ("no", "false", "0", "off"):
            auto_sweep = False
        else:
            await msg.reply_text("auto_sweep must be yes or no.")
            return

    try:
        prefix = normalize_hex_pattern(raw_prefix, "prefix")
        suffix = normalize_hex_pattern(raw_suffix, "suffix")
        est = estimate_expected_attempts(prefix, suffix)
    except ValueError as exc:
        await msg.reply_text(str(exc))
        return

    status_msg = await msg.reply_text(
        f"Mining Druhst vanity wallet '{label}' "
        f"(prefix={prefix or '-'}, suffix={suffix or '-'}, avg {est:,} keys)..."
    )

    try:
        mined = await asyncio.to_thread(
            generate_vanity_wallet,
            prefix,
            suffix,
            None,
            2 if est >= 50_000 else 1,
        )
        encrypted_pk = app_ctx.cipher.encrypt(mined.private_key_hex)
        expires_at = int(time.time() + ttl_days * 86_400)
        rec = await app_ctx.db.create_wallet(
            label=label,
            address=mined.address,
            encrypted_private_key=encrypted_pk,
            prefix=mined.prefix,
            suffix=mined.suffix,
            expires_at=expires_at,
            auto_sweep_on_expiry=auto_sweep,
            default_destination=default_dest,
            created_by=update.effective_user.id,
        )
        await app_ctx.db.log_audit(
            update.effective_user.id, "create_wallet", f"id={rec.id} label={rec.label} addr={rec.address}"
        )
        await status_msg.edit_text(
            f"<b>Druhst Vanity Wallet Created</b> (#{rec.id})\n"
            f"• Label: <code>{_esc(rec.label)}</code>\n"
            f"• Full Address:\n<code>{_esc(rec.address)}</code>\n"
            f"• Explorer: <a href=\"{_addr_link(app_ctx.settings.bsc_chain_id, rec.address)}\">View on BscScan</a>\n"
            f"• Branding: prefix=<code>{_esc(rec.prefix or '-')}</code> "
            f"suffix=<code>{_esc(rec.suffix or '-')}</code>\n"
            f"• Active until: <code>{_esc(_format_expiry(rec.expires_at))}</code>\n"
            f"• Auto-sweep on expiry: <code>{'yes' if rec.auto_sweep_on_expiry else 'no (notify only)'}</code>\n"
            f"• Key storage: Encrypted at rest (EOA)\n"
            f"• Mined in <code>{mined.attempts:,}</code> attempts ({mined.elapsed_seconds:.2f}s)\n\n"
            f"{ANTI_POISON_WARNING}",
            parse_mode=ParseMode.HTML,
            disable_web_page_preview=True,
        )
    except Exception as exc:
        await status_msg.edit_text(f"Failed to create vanity wallet: {exc}")


async def cmd_wallets(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    app_ctx = _ctx(context)
    if not await _require_admin(update, app_ctx):
        return
    wallets = await app_ctx.db.list_wallets(limit=25)
    if not wallets:
        await update.effective_message.reply_text("No vanity wallets yet. Use /create_wallet.")
        return
    lines = ["<b>Druhst Vanity Wallets (latest 25)</b>"]
    for w in wallets:
        pat = f"{w.prefix or '-'}...{w.suffix or '-'}"
        lines.append(
            f"• <b>#{w.id} {_esc(w.label)}</b> [{_esc(w.status)}] ({_esc(pat)})\n"
            f"  <code>{_esc(w.address)}</code>\n"
            f"  {_esc(_format_expiry(w.expires_at))}"
        )
    await update.effective_message.reply_text("\n".join(lines), parse_mode=ParseMode.HTML)


async def cmd_wallet(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    app_ctx = _ctx(context)
    if not await _require_admin(update, app_ctx):
        return
    msg = update.effective_message
    if not context.args:
        await msg.reply_text("Usage: /wallet <label_or_id_or_address>")
        return
    rec = await app_ctx.db.get_wallet(context.args[0])
    if not rec:
        await msg.reply_text("Vanity wallet not found.")
        return

    lines = [
        f"<b>Druhst Wallet #{rec.id}: {_esc(rec.label)}</b>",
        f"• Full Address:\n<code>{_esc(rec.address)}</code>",
        f"• Explorer: <a href=\"{_addr_link(app_ctx.settings.bsc_chain_id, rec.address)}\">View on BscScan</a>",
        f"• Branding: prefix=<code>{_esc(rec.prefix or '-')}</code> "
        f"suffix=<code>{_esc(rec.suffix or '-')}</code>",
        f"• Status: <code>{_esc(rec.status)}</code>",
        f"• Active until: <code>{_esc(_format_expiry(rec.expires_at))}</code>",
        f"• Auto-sweep on expiry: <code>{'yes' if rec.auto_sweep_on_expiry else 'no'}</code>",
        f"• Default dest: <code>{_esc(rec.default_destination or 'Central wallet')}</code>",
    ]
    try:
        snap = await asyncio.to_thread(app_ctx.w3.get_wallet_snapshot, rec.address)
        lines.append("<b>Live Balances</b>")
        lines.extend(_format_snapshot_lines(snap))
    except Exception as exc:
        lines.append(f"• Live balance error: {_esc(exc)}")
    lines.append("")
    lines.append(ANTI_POISON_WARNING)
    await msg.reply_text("\n".join(lines), parse_mode=ParseMode.HTML, disable_web_page_preview=True)


async def cmd_verify(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    """
    Public-safe transparency verification card for both escrow parties.
    Non-admins may only query by full 0x address (preventing wallet enumeration).
    """
    app_ctx = _ctx(context)
    msg = update.effective_message
    if not context.args:
        await msg.reply_text("Usage: /verify <0x_address>")
        return

    ident = context.args[0].strip()
    is_admin = _is_admin(update, app_ctx)
    if not is_admin and not Web3.is_address(ident):
        await msg.reply_text("Please supply a full 0x BSC address to verify.")
        return

    rec = await app_ctx.db.get_wallet(ident)
    if not rec:
        await msg.reply_text(
            "<b>NOT FOUND IN DRUHST REGISTRY</b>\n"
            "This address was not issued by this DruhstBot instance. "
            "Do NOT send funds assuming it is a Druhst escrow wallet.\n\n"
            f"{ANTI_POISON_WARNING}",
            parse_mode=ParseMode.HTML,
        )
        return

    lines = [
        "<b>✅ Verified Druhst Escrow Wallet</b>",
        f"• Full Address:\n<code>{_esc(rec.address)}</code>",
        f"• BscScan: <a href=\"{_addr_link(app_ctx.settings.bsc_chain_id, rec.address)}\">Inspect on-chain</a>",
        f"• Branding: prefix=<code>{_esc(rec.prefix or '-')}</code> "
        f"suffix=<code>{_esc(rec.suffix or '-')}</code>",
        f"• Status: <code>{_esc(rec.status)}</code>",
        f"• Holding window: <code>{_esc(_format_expiry(rec.expires_at))}</code>",
    ]
    try:
        snap = await asyncio.to_thread(app_ctx.w3.get_wallet_snapshot, rec.address)
        lines.append("<b>On-Chain Balances (Live)</b>")
        lines.extend(_format_snapshot_lines(snap))
    except Exception as exc:
        lines.append(f"• Live balance unavailable: {_esc(exc)}")
    lines.append("")
    lines.append(ANTI_POISON_WARNING)
    await msg.reply_text("\n".join(lines), parse_mode=ParseMode.HTML, disable_web_page_preview=True)


async def cmd_extend_ttl(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    app_ctx = _ctx(context)
    if not await _require_admin(update, app_ctx):
        return
    msg = update.effective_message
    if len(context.args) != 2:
        await msg.reply_text("Usage: /extend_ttl <label_or_id> <extra_days>")
        return
    rec = await app_ctx.db.get_wallet(context.args[0])
    if not rec:
        await msg.reply_text("Vanity wallet not found.")
        return
    try:
        extra_days = float(context.args[1])
        if extra_days <= 0:
            raise ValueError
    except ValueError:
        await msg.reply_text("extra_days must be a positive number.")
        return

    base = max(int(time.time()), rec.expires_at or int(time.time()))
    new_exp = int(base + extra_days * 86_400)
    await app_ctx.db.update_wallet_ttl(rec.id, new_exp)
    await app_ctx.db.log_audit(
        update.effective_user.id, "extend_ttl", f"wallet={rec.label} extra_days={extra_days}"
    )
    await msg.reply_text(
        f"Extended <code>{_esc(rec.label)}</code>.\nNew expiry: <code>{_esc(_format_expiry(new_exp))}</code>",
        parse_mode=ParseMode.HTML,
    )


async def cmd_export_shares(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    """Splits a vanity wallet's private key into two 2-of-2 escrow shares (admin DM only)."""
    app_ctx = _ctx(context)
    if not await _require_admin(update, app_ctx, private_only=True):
        return
    msg = update.effective_message
    if not context.args:
        await msg.reply_text("Usage: /export_shares <label_or_id>")
        return
    rec = await app_ctx.db.get_wallet(context.args[0])
    if not rec:
        await msg.reply_text("Vanity wallet not found.")
        return

    try:
        priv_key = app_ctx.decrypt_wallet_key(rec)
        share_1, share_2 = split_secret_2of2(priv_key)
    except Exception as exc:
        await msg.reply_text(f"Failed to generate shares: {exc}")
        return

    await app_ctx.db.log_audit(
        update.effective_user.id, "export_shares", f"wallet={rec.label} addr={rec.address}"
    )
    await msg.reply_text(
        f"<b>2-of-2 Key Shares for {_esc(rec.label)}</b>\n"
        f"Address: <code>{_esc(rec.address)}</code>\n\n"
        f"<b>Share 1 (Party A):</b>\n<code>{_esc(share_1)}</code>\n\n"
        f"<b>Share 2 (Party B):</b>\n<code>{_esc(share_2)}</code>\n\n"
        "<i>• Neither share alone reveals the private key.\n"
        "• Combining BOTH shares reconstructs the full EOA private key.\n"
        "• To simply verify balances transparently, prefer sharing <code>/verify "
        f"{_esc(rec.address)}</code> and the BscScan link instead of key material.\n"
        "• Note: Because DruhstBot also retains the encrypted key for automation, "
        "true trustless 2-party custody requires a smart-contract multisig (e.g. Safe).</i>",
        parse_mode=ParseMode.HTML,
    )


async def cmd_check_shares(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    """Verifies two 2-of-2 shares reconstruct a valid wallet address without echoing the private key."""
    app_ctx = _ctx(context)
    if not await _require_admin(update, app_ctx, private_only=True):
        return
    msg = update.effective_message
    try:
        await msg.delete()
    except Exception:
        pass
    if len(context.args) != 2:
        await update.effective_chat.send_message(
            "Usage: /check_shares <druhst1_share> <druhst2_share>"
        )
        return
    try:
        priv = combine_secret_2of2(context.args[0], context.args[1])
        addr = Account.from_key(priv).address
        rec = await app_ctx.db.get_wallet(addr)
        status_note = f"Matched Druhst wallet: #{rec.id} ({rec.label})" if rec else "Valid key, not in DB."
        await update.effective_chat.send_message(
            f"<b>Shares Verified ✅</b>\n"
            f"Recovered address: <code>{_esc(addr)}</code>\n"
            f"{_esc(status_note)}\n"
            f"<i>Your message was deleted and the raw private key was not echoed back.</i>",
            parse_mode=ParseMode.HTML,
        )
    except Exception as exc:
        await update.effective_chat.send_message(f"Share verification failed: {exc}")


async def cmd_fund_bnb(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    app_ctx = _ctx(context)
    if not await _require_admin(update, app_ctx):
        return
    msg = update.effective_message
    if len(context.args) != 2:
        await msg.reply_text("Usage: /fund_bnb <label_or_id> <amount_bnb>")
        return
    rec = await app_ctx.db.get_wallet(context.args[0])
    if not rec:
        await msg.reply_text("Vanity wallet not found.")
        return
    try:
        amount_wei = parse_amount_to_units(context.args[1], 18)
    except ValueError as exc:
        await msg.reply_text(str(exc))
        return

    status_msg = await msg.reply_text(
        f"Funding {context.args[1]} BNB from Central Wallet → {rec.label} ({rec.address})..."
    )
    try:
        res = await asyncio.to_thread(
            app_ctx.w3.send_bnb, app_ctx.central_private_key, rec.address, amount_wei, False
        )
        human = format_units(res.amount_wei, 18)
        await app_ctx.db.record_transaction(
            wallet_id=rec.id,
            kind="fund_bnb",
            token_symbol="BNB",
            token_address=None,
            amount_wei=res.amount_wei,
            amount_human=human,
            from_address=app_ctx.central_address,
            to_address=rec.address,
            tx_hash=res.tx_hash,
            status="confirmed" if res.status == 1 else "failed",
            created_by=update.effective_user.id,
        )
        await status_msg.edit_text(
            f"<b>Funded Vanity Wallet</b>\n"
            f"• Amount: <code>{_esc(human)} BNB</code>\n"
            f"• To: <code>{_esc(rec.address)}</code> ({_esc(rec.label)})\n"
            f"• Tx: <a href=\"{_tx_link(app_ctx.settings.bsc_chain_id, res.tx_hash)}\">"
            f"{_esc(res.tx_hash[:18])}...</a>",
            parse_mode=ParseMode.HTML,
            disable_web_page_preview=True,
        )
    except Exception as exc:
        await status_msg.edit_text(f"Fund BNB failed: {exc}")


async def cmd_fund_token(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    app_ctx = _ctx(context)
    if not await _require_admin(update, app_ctx):
        return
    msg = update.effective_message
    if len(context.args) != 3:
        await msg.reply_text("Usage: /fund_token <label_or_id> <symbol_or_addr> <amount>")
        return
    rec = await app_ctx.db.get_wallet(context.args[0])
    if not rec:
        await msg.reply_text("Vanity wallet not found.")
        return
    try:
        sym, token_addr, decimals = await asyncio.to_thread(app_ctx.w3.resolve_token, context.args[1])
        amount_wei = parse_amount_to_units(context.args[2], decimals)
    except Exception as exc:
        await msg.reply_text(str(exc))
        return

    status_msg = await msg.reply_text(
        f"Funding {context.args[2]} {sym} from Central Wallet → {rec.label} ({rec.address})..."
    )
    try:
        res = await asyncio.to_thread(
            app_ctx.w3.send_token,
            app_ctx.central_private_key,
            token_addr,
            rec.address,
            amount_wei,
            False,
        )
        human = format_units(res.amount_wei, decimals)
        await app_ctx.db.record_transaction(
            wallet_id=rec.id,
            kind="fund_token",
            token_symbol=sym,
            token_address=token_addr,
            amount_wei=res.amount_wei,
            amount_human=human,
            from_address=app_ctx.central_address,
            to_address=rec.address,
            tx_hash=res.tx_hash,
            status="confirmed" if res.status == 1 else "failed",
            created_by=update.effective_user.id,
        )
        await status_msg.edit_text(
            f"<b>Funded Vanity Wallet ({_esc(sym)})</b>\n"
            f"• Amount: <code>{_esc(human)} {_esc(sym)}</code>\n"
            f"• To: <code>{_esc(rec.address)}</code> ({_esc(rec.label)})\n"
            f"• Tx: <a href=\"{_tx_link(app_ctx.settings.bsc_chain_id, res.tx_hash)}\">"
            f"{_esc(res.tx_hash[:18])}...</a>\n\n"
            "<i>Tip: Remember to fund a small amount of BNB for gas if this wallet will send tokens out.</i>",
            parse_mode=ParseMode.HTML,
            disable_web_page_preview=True,
        )
    except Exception as exc:
        await status_msg.edit_text(f"Fund token failed: {exc}")


async def cmd_send_bnb(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    app_ctx = _ctx(context)
    if not await _require_admin(update, app_ctx):
        return
    msg = update.effective_message
    if len(context.args) < 3:
        await msg.reply_text("Usage: /send_bnb <label_or_id> <destination> <amount_bnb|all> [force]")
        return
    rec = await app_ctx.db.get_wallet(context.args[0])
    if not rec:
        await msg.reply_text("Vanity wallet not found.")
        return
    if not Web3.is_address(context.args[1]):
        await msg.reply_text("Invalid destination address.")
        return
    dest = Web3.to_checksum_address(context.args[1])
    force = len(context.args) >= 4 and context.args[3].lower() == "force"
    if _is_expired(rec) and not force and dest.lower() != app_ctx.central_address.lower():
        await msg.reply_text(
            f"Wallet '{rec.label}' has EXPIRED. Use /sweep {rec.label} to return funds to Central Wallet, "
            f"/extend_ttl to reopen, or append 'force' to override."
        )
        return

    raw_amt = context.args[2].strip().lower()
    send_all = raw_amt == "all"
    amount_wei: Optional[int] = None
    if not send_all:
        try:
            amount_wei = parse_amount_to_units(raw_amt, 18)
        except ValueError as exc:
            await msg.reply_text(str(exc))
            return

    status_msg = await msg.reply_text(
        f"Sending {'ALL' if send_all else raw_amt} BNB from {rec.label} → {dest}..."
    )
    try:
        priv = app_ctx.decrypt_wallet_key(rec)
        res = await asyncio.to_thread(app_ctx.w3.send_bnb, priv, dest, amount_wei, send_all)
        human = format_units(res.amount_wei, 18)
        await app_ctx.db.record_transaction(
            wallet_id=rec.id,
            kind="send_bnb",
            token_symbol="BNB",
            token_address=None,
            amount_wei=res.amount_wei,
            amount_human=human,
            from_address=rec.address,
            to_address=dest,
            tx_hash=res.tx_hash,
            status="confirmed" if res.status == 1 else "failed",
            created_by=update.effective_user.id,
        )
        await status_msg.edit_text(
            f"<b>BNB Sent from Vanity Wallet</b>\n"
            f"• Amount: <code>{_esc(human)} BNB</code>\n"
            f"• From: <code>{_esc(rec.address)}</code> ({_esc(rec.label)})\n"
            f"• To: <code>{_esc(dest)}</code>\n"
            f"• Tx: <a href=\"{_tx_link(app_ctx.settings.bsc_chain_id, res.tx_hash)}\">"
            f"{_esc(res.tx_hash[:18])}...</a>",
            parse_mode=ParseMode.HTML,
            disable_web_page_preview=True,
        )
    except Exception as exc:
        await status_msg.edit_text(f"Send BNB failed: {exc}")


async def cmd_send_token(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    app_ctx = _ctx(context)
    if not await _require_admin(update, app_ctx):
        return
    msg = update.effective_message
    if len(context.args) < 4:
        await msg.reply_text(
            "Usage: /send_token <label_or_id> <symbol_or_addr> <destination> <amount|all> [force]"
        )
        return
    rec = await app_ctx.db.get_wallet(context.args[0])
    if not rec:
        await msg.reply_text("Vanity wallet not found.")
        return
    if not Web3.is_address(context.args[2]):
        await msg.reply_text("Invalid destination address.")
        return
    dest = Web3.to_checksum_address(context.args[2])
    force = len(context.args) >= 5 and context.args[4].lower() == "force"
    if _is_expired(rec) and not force and dest.lower() != app_ctx.central_address.lower():
        await msg.reply_text(
            f"Wallet '{rec.label}' has EXPIRED. Use /sweep {rec.label} to return funds to Central Wallet, "
            f"/extend_ttl to reopen, or append 'force' to override."
        )
        return

    try:
        sym, token_addr, decimals = await asyncio.to_thread(app_ctx.w3.resolve_token, context.args[1])
        raw_amt = context.args[3].strip().lower()
        send_all = raw_amt == "all"
        amount_wei = None if send_all else parse_amount_to_units(raw_amt, decimals)
    except Exception as exc:
        await msg.reply_text(str(exc))
        return

    status_msg = await msg.reply_text(
        f"Sending {'ALL' if send_all else raw_amt} {sym} from {rec.label} → {dest}..."
    )
    try:
        priv = app_ctx.decrypt_wallet_key(rec)
        res = await asyncio.to_thread(
            app_ctx.w3.send_token, priv, token_addr, dest, amount_wei, send_all
        )
        human = format_units(res.amount_wei, decimals)
        await app_ctx.db.record_transaction(
            wallet_id=rec.id,
            kind="send_token",
            token_symbol=sym,
            token_address=token_addr,
            amount_wei=res.amount_wei,
            amount_human=human,
            from_address=rec.address,
            to_address=dest,
            tx_hash=res.tx_hash,
            status="confirmed" if res.status == 1 else "failed",
            created_by=update.effective_user.id,
        )
        await status_msg.edit_text(
            f"<b>{_esc(sym)} Sent from Vanity Wallet</b>\n"
            f"• Amount: <code>{_esc(human)} {_esc(sym)}</code>\n"
            f"• From: <code>{_esc(rec.address)}</code> ({_esc(rec.label)})\n"
            f"• To: <code>{_esc(dest)}</code>\n"
            f"• Tx: <a href=\"{_tx_link(app_ctx.settings.bsc_chain_id, res.tx_hash)}\">"
            f"{_esc(res.tx_hash[:18])}...</a>",
            parse_mode=ParseMode.HTML,
            disable_web_page_preview=True,
        )
    except Exception as exc:
        await status_msg.edit_text(f"Send token failed: {exc}")


async def sweep_wallet_to_destination(
    app_ctx: DruhstContext,
    wallet_id: int,
    destination: Optional[str] = None,
    created_by: Optional[int] = None,
    close_wallet: bool = True,
) -> list[str]:
    """Sweeps all configured BEP-20 tokens first (using BNB gas), then sweeps remaining BNB."""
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
            summaries.append(f"Swept {human} {resolved_sym} → {target} (tx {res.tx_hash})")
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
            summaries.append(f"Swept {human} BNB → {target} (tx {res.tx_hash})")
    except Exception as exc:
        logger.warning("Could not sweep remaining BNB from %s: %s", rec.address, exc)
        summaries.append(f"BNB sweep skipped: {exc}")

    if close_wallet and not any(s.startswith("Failed sweeping") for s in summaries):
        await app_ctx.db.update_wallet_status(rec.id, "closed")
    return summaries


async def cmd_sweep(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    app_ctx = _ctx(context)
    if not await _require_admin(update, app_ctx):
        return
    msg = update.effective_message
    if not context.args:
        await msg.reply_text("Usage: /sweep <label_or_id>")
        return
    rec = await app_ctx.db.get_wallet(context.args[0])
    if not rec:
        await msg.reply_text("Vanity wallet not found.")
        return

    status_msg = await msg.reply_text(f"Sweeping {rec.label} ({rec.address})...")
    try:
        summaries = await sweep_wallet_to_destination(
            app_ctx, rec.id, created_by=update.effective_user.id, close_wallet=True
        )
        if not summaries:
            await status_msg.edit_text(f"Wallet {rec.label} has no BNB or configured token balances.")
        else:
            await status_msg.edit_text(f"Sweep complete for {rec.label}:\n• " + "\n• ".join(summaries))
    except Exception as exc:
        await status_msg.edit_text(f"Sweep failed: {exc}")


async def cmd_history(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    app_ctx = _ctx(context)
    if not await _require_admin(update, app_ctx):
        return
    limit = 10
    if context.args and context.args[0].isdigit():
        limit = min(50, max(1, int(context.args[0])))
    txs = await app_ctx.db.list_transactions(limit=limit)
    if not txs:
        await update.effective_message.reply_text("No transactions recorded yet.")
        return
    lines = [f"<b>Recent Druhst Transactions ({len(txs)})</b>"]
    for t in txs:
        lines.append(
            f"• <b>{t.kind}</b> {t.amount_human} {_esc(t.token_symbol)} [{_esc(t.status)}]\n"
            f"  <code>{_esc(t.from_address[:8])}…{_esc(t.from_address[-4:])}</code> → "
            f"<code>{_esc(t.to_address[:8])}…{_esc(t.to_address[-4:])}</code> | "
            f"<a href=\"{_tx_link(app_ctx.settings.bsc_chain_id, t.tx_hash)}\">tx</a>"
        )
    await update.effective_message.reply_text(
        "\n".join(lines), parse_mode=ParseMode.HTML, disable_web_page_preview=True
    )


def register_handlers(application) -> None:
    application.add_handler(CommandHandler(["start", "help"], cmd_start))
    application.add_handler(CommandHandler("status", cmd_status))
    application.add_handler(CommandHandler("set_vanity", cmd_set_vanity))
    application.add_handler(CommandHandler("create_wallet", cmd_create_wallet))
    application.add_handler(CommandHandler("wallets", cmd_wallets))
    application.add_handler(CommandHandler("wallet", cmd_wallet))
    application.add_handler(CommandHandler("verify", cmd_verify))
    application.add_handler(CommandHandler("extend_ttl", cmd_extend_ttl))
    application.add_handler(CommandHandler("export_shares", cmd_export_shares))
    application.add_handler(CommandHandler("check_shares", cmd_check_shares))
    application.add_handler(CommandHandler("fund_bnb", cmd_fund_bnb))
    application.add_handler(CommandHandler("fund_token", cmd_fund_token))
    application.add_handler(CommandHandler("send_bnb", cmd_send_bnb))
    application.add_handler(CommandHandler("send_token", cmd_send_token))
    application.add_handler(CommandHandler("sweep", cmd_sweep))
    application.add_handler(CommandHandler("history", cmd_history))
