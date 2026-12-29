from __future__ import annotations

import asyncio
import logging
from typing import Optional

from telegram import InlineKeyboardButton, InlineKeyboardMarkup
from telegram.constants import ParseMode
from telegram.ext import Application

from druhst.config import Settings
from druhst.crypto_store import SecretCipher
from druhst.db import DruhstDatabase, VanityWalletRecord
from druhst.handlers import (
    BOT_COMMANDS,
    DruhstContext,
    register_handlers,
    sweep_wallet_to_destination,
)
from druhst.ui import DIVIDER, credit_alert_card, credit_alert_kb, esc, short_addr
from druhst.web3_service import DruhstWeb3Service, format_units

logging.basicConfig(
    level=logging.INFO,
    format="%(asctime)s [%(levelname)s] %(name)s: %(message)s",
)
logger = logging.getLogger(__name__)


async def check_wallet_for_credits(
    app_ctx: DruhstContext,
    wallet: VanityWalletRecord,
    *,
    seed_zero_for_new: bool = False,
) -> list[tuple[str, str, str]]:
    """
    Compares live on-chain BNB and configured BEP-20 balances against the last
    recorded balance in SQLite. Returns a list of (symbol, delta_human, new_balance_human)
    for every asset whose balance increased.
    """
    credits: list[tuple[str, str, str]] = []

    async def _check_asset(asset_key: str, symbol: str, decimals: int, current_wei: int) -> None:
        prev_wei = await app_ctx.db.get_known_balance(wallet.id, asset_key)
        if prev_wei is None:
            if seed_zero_for_new and current_wei > 0:
                prev_wei = 0
            else:
                await app_ctx.db.set_known_balance(wallet.id, asset_key, current_wei)
                return

        if current_wei > prev_wei:
            delta_wei = current_wei - prev_wei
            await app_ctx.db.set_known_balance(wallet.id, asset_key, current_wei)
            credits.append(
                (
                    symbol,
                    format_units(delta_wei, decimals),
                    format_units(current_wei, decimals),
                )
            )
        elif current_wei < prev_wei:
            await app_ctx.db.set_known_balance(wallet.id, asset_key, current_wei)

    try:
        bnb_wei = await asyncio.to_thread(app_ctx.w3.get_bnb_balance_wei, wallet.address)
        await _check_asset("BNB", "BNB", 18, bnb_wei)
    except Exception as exc:
        logger.warning("Credit check BNB failed for %s: %s", wallet.label, exc)

    for sym, tok_addr in app_ctx.w3.token_addresses.items():
        try:
            resolved_sym, resolved_addr, decimals = await asyncio.to_thread(
                app_ctx.w3.resolve_token, tok_addr
            )
            bal_wei = await asyncio.to_thread(
                app_ctx.w3.get_token_balance_wei, resolved_addr, wallet.address
            )
            await _check_asset(resolved_addr.lower(), resolved_sym, decimals, bal_wei)
        except Exception as exc:
            logger.warning("Credit check %s failed for %s: %s", sym, wallet.label, exc)

    return credits


async def _credit_monitor_loop(application: Application, app_ctx: DruhstContext) -> None:
    interval = app_ctx.settings.credit_check_interval_seconds
    if interval <= 0:
        logger.info("Background credit alert monitor disabled.")
        return

    logger.info("Background credit alert monitor running every %ss.", interval)
    # Track startup timestamp so pre-existing wallets seed silently without false alerts,
    # while newly created wallets immediately alert on their very first deposit.
    import time

    started_at = int(time.time())
    while True:
        await asyncio.sleep(interval)
        try:
            wallets = await app_ctx.db.get_monitored_wallets(limit=200)
            for wallet in wallets:
                is_new = wallet.created_at >= started_at
                events = await check_wallet_for_credits(
                    app_ctx,
                    wallet,
                    seed_zero_for_new=is_new,
                )
                for symbol, delta_human, new_human in events:
                    text = credit_alert_card(
                        wallet,
                        symbol=symbol,
                        delta_human=delta_human,
                        new_balance_human=new_human,
                    )
                    kb = credit_alert_kb(wallet, app_ctx.settings.bsc_chain_id)
                    await app_ctx.db.log_audit(
                        None,
                        "wallet_credited",
                        f"wallet={wallet.label} +{delta_human} {symbol} (bal={new_human})",
                    )
                    logger.info(
                        "Wallet %s credited: +%s %s (balance=%s)",
                        wallet.label,
                        delta_human,
                        symbol,
                        new_human,
                    )
                    for admin_id in app_ctx.settings.admin_user_ids:
                        try:
                            await application.bot.send_message(
                                chat_id=admin_id,
                                text=text,
                                parse_mode=ParseMode.HTML,
                                reply_markup=kb,
                                disable_web_page_preview=True,
                            )
                        except Exception as exc:
                            logger.warning("Could not send credit alert to %s: %s", admin_id, exc)
        except asyncio.CancelledError:
            logger.info("Credit monitor cancelled.")
            raise
        except Exception:
            logger.exception("Unhandled error in credit monitor loop.")


async def _expiry_monitor_loop(application: Application, app_ctx: DruhstContext) -> None:
    interval = app_ctx.settings.expiry_check_interval_seconds
    if interval <= 0:
        logger.info("Background expiry monitor disabled.")
        return

    logger.info("Background expiry monitor running every %ss.", interval)
    while True:
        await asyncio.sleep(interval)
        try:
            expired_wallets = await app_ctx.db.get_newly_expired_wallets()
            for wallet in expired_wallets:
                await app_ctx.db.update_wallet_status(wallet.id, "expired", expiry_notified=True)
                lines = [
                    "⏰ <b>Druhst Wallet Expired</b>",
                    DIVIDER,
                    f"🏷 <b>Label:</b> <code>{esc(wallet.label)}</code>",
                    f"📍 <b>Address:</b> <code>{esc(short_addr(wallet.address))}</code>",
                ]
                if wallet.auto_sweep_on_expiry:
                    summaries = await sweep_wallet_to_destination(
                        app_ctx, wallet.id, close_wallet=True
                    )
                    if summaries:
                        lines.append("\n🧹 <b>Auto-sweep results:</b>")
                        lines.extend(f"▫️ {esc(s)}" for s in summaries)
                    else:
                        lines.append("\n<i>No balances to auto-sweep.</i>")
                else:
                    lines.append("\nChoose an action below:")

                kb = InlineKeyboardMarkup(
                    [
                        [
                            InlineKeyboardButton("🧹 Sweep & Close", callback_data=f"sw:ask:{wallet.id}"),
                            InlineKeyboardButton("⏳ Extend TTL", callback_data=f"ext:menu:{wallet.id}"),
                        ],
                        [
                            InlineKeyboardButton("👛 Open Wallet", callback_data=f"w:view:{wallet.id}"),
                            InlineKeyboardButton("🏠 Home", callback_data="nav:home"),
                        ],
                    ]
                )
                notice = "\n".join(lines)
                logger.info("Wallet %s expired.", wallet.label)
                for admin_id in app_ctx.settings.admin_user_ids:
                    try:
                        await application.bot.send_message(
                            chat_id=admin_id,
                            text=notice,
                            parse_mode=ParseMode.HTML,
                            reply_markup=kb,
                        )
                    except Exception as exc:
                        logger.warning("Could not notify admin %s: %s", admin_id, exc)
        except asyncio.CancelledError:
            logger.info("Expiry monitor cancelled.")
            raise
        except Exception:
            logger.exception("Unhandled error in expiry monitor loop.")


def build_application(settings: Settings) -> Application:
    db = DruhstDatabase(settings.database_path)
    web3_service = DruhstWeb3Service(
        rpc_url=settings.bsc_rpc_url,
        chain_id=settings.bsc_chain_id,
        token_addresses=settings.token_addresses,
    )
    cipher = SecretCipher(settings.master_encryption_key)
    app_ctx = DruhstContext(settings=settings, db=db, web3_service=web3_service, cipher=cipher)

    bg_tasks: list[asyncio.Task] = []

    async def post_init(application: Application) -> None:
        await db.initialize()
        try:
            await application.bot.set_my_commands(BOT_COMMANDS)
        except Exception as exc:
            logger.warning("Could not register Telegram command menu: %s", exc)
        bg_tasks.append(asyncio.create_task(_expiry_monitor_loop(application, app_ctx)))
        bg_tasks.append(asyncio.create_task(_credit_monitor_loop(application, app_ctx)))

    async def post_shutdown(application: Application) -> None:
        for task in bg_tasks:
            if not task.done():
                task.cancel()
        for task in bg_tasks:
            try:
                await task
            except asyncio.CancelledError:
                pass

    application = (
        Application.builder()
        .token(settings.telegram_bot_token)
        .post_init(post_init)
        .post_shutdown(post_shutdown)
        .build()
    )
    application.bot_data["ctx"] = app_ctx
    register_handlers(application)
    return application


def main() -> None:
    settings = Settings.from_env()
    settings.validate_for_bot()
    application = build_application(settings)
    logger.info("Starting DruhstBot (long polling)...")
    application.run_polling(drop_pending_updates=True)


if __name__ == "__main__":
    main()
