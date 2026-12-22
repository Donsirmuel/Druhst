from __future__ import annotations

import asyncio
import logging
from typing import Optional

from telegram import InlineKeyboardButton, InlineKeyboardMarkup
from telegram.constants import ParseMode
from telegram.ext import Application

from druhst.config import Settings
from druhst.crypto_store import SecretCipher
from druhst.db import DruhstDatabase
from druhst.handlers import (
    BOT_COMMANDS,
    DruhstContext,
    register_handlers,
    sweep_wallet_to_destination,
)
from druhst.ui import DIVIDER, esc, short_addr
from druhst.web3_service import DruhstWeb3Service

logging.basicConfig(
    level=logging.INFO,
    format="%(asctime)s [%(levelname)s] %(name)s: %(message)s",
)
logger = logging.getLogger(__name__)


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

    monitor_task: Optional[asyncio.Task] = None

    async def post_init(application: Application) -> None:
        nonlocal monitor_task
        await db.initialize()
        try:
            await application.bot.set_my_commands(BOT_COMMANDS)
        except Exception as exc:
            logger.warning("Could not register Telegram command menu: %s", exc)
        monitor_task = asyncio.create_task(_expiry_monitor_loop(application, app_ctx))

    async def post_shutdown(application: Application) -> None:
        if monitor_task and not monitor_task.done():
            monitor_task.cancel()
            try:
                await monitor_task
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
