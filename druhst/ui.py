from __future__ import annotations

import html
import time
from typing import Optional, Sequence

from telegram import InlineKeyboardButton, InlineKeyboardMarkup

from druhst.db import TxLedgerRecord, VanityWalletRecord
from druhst.web3_service import explorer_base_url

ANTI_POISON_WARNING = (
    "⚠️ <b>Verify the FULL address!</b>\n"
    "Prefix &amp; suffix patterns are for Druhst branding only — attackers can imitate "
    "short starting/ending characters (<i>address poisoning</i>). Always double-check "
    "every character on BscScan before sending funds."
)

DIVIDER = "━━━━━━━━━━━━━━━━━━"


def esc(val: object) -> str:
    return html.escape(str(val))


def short_addr(address: str, head: int = 6, tail: int = 4) -> str:
    if len(address) <= head + tail + 2:
        return address
    return f"{address[:head]}…{address[-tail:]}"


def network_badge(chain_id: int) -> str:
    if chain_id == 56:
        return "🟢 BSC Mainnet"
    if chain_id == 97:
        return "🧪 BSC Testnet"
    return f"🔗 Chain {chain_id}"


def status_emoji(status: str) -> str:
    return {
        "active": "🟢",
        "expired": "⏰",
        "closed": "🔒",
    }.get(status.lower(), "⚪")


def tx_kind_badge(kind: str) -> str:
    return {
        "fund_bnb": "💸 FUND BNB",
        "fund_token": "💰 FUND TOKEN",
        "send_bnb": "📤 SEND BNB",
        "send_token": "🪙 SEND TOKEN",
        "sweep_bnb": "🧹 SWEEP BNB",
        "sweep_token": "🧹 SWEEP TOKEN",
    }.get(kind, f"🔹 {kind.upper()}")


def tx_link(chain_id: int, tx_hash: str) -> str:
    return f"{explorer_base_url(chain_id)}/tx/{tx_hash}"


def addr_link(chain_id: int, address: str) -> str:
    return f"{explorer_base_url(chain_id)}/address/{address}"


def format_expiry(expires_at: Optional[int]) -> str:
    if expires_at is None:
        return "No expiry"
    stamp = time.strftime("%b %d, %H:%M UTC", time.gmtime(expires_at))
    remaining = expires_at - int(time.time())
    if remaining <= 0:
        return f"{stamp} · <b>EXPIRED</b>"
    hours = remaining / 3600
    if hours >= 48:
        return f"{stamp} · {hours / 24:.1f}d left"
    return f"{stamp} · {hours:.1f}h left"


def format_relative_time(ts: int) -> str:
    delta = max(0, int(time.time()) - ts)
    if delta < 60:
        return f"{delta}s ago"
    if delta < 3600:
        return f"{delta // 60}m ago"
    if delta < 86_400:
        return f"{delta // 3600}h ago"
    return f"{delta // 86_400}d ago"


def format_snapshot_lines(snap: dict) -> list[str]:
    lines = [f"▫️ <b>BNB:</b> <code>{esc(snap['bnb_human'])}</code>"]
    for sym, info in snap["tokens"].items():
        if "error" in info:
            lines.append(f"▫️ <b>{esc(sym)}:</b> <i>unavailable</i>")
        else:
            lines.append(f"▫️ <b>{esc(sym)}:</b> <code>{esc(info['balance_human'])}</code>")
    return lines


def cancel_kb(back_cb: str = "nav:home", label: str = "❌ Cancel") -> InlineKeyboardMarkup:
    return InlineKeyboardMarkup([[InlineKeyboardButton(label, callback_data=back_cb)]])


def public_home_card(chain_id: int) -> str:
    return (
        "🛡️ <b>Druhst</b> · <i>Transparent BSC Escrow</i>\n"
        f"{DIVIDER}\n"
        f"🌐 {network_badge(chain_id)}\n\n"
        "Verify any Druhst vanity escrow wallet address and inspect its live "
        "on-chain BNB &amp; BEP-20 balances directly — no login or private key needed.\n\n"
        f"{ANTI_POISON_WARNING}"
    )


def public_home_kb() -> InlineKeyboardMarkup:
    return InlineKeyboardMarkup(
        [
            [InlineKeyboardButton("🔍 Verify Escrow Wallet", callback_data="ver:ask")],
            [InlineKeyboardButton("ℹ️ How Druhst Works", callback_data="pub:info")],
        ]
    )


def public_info_card() -> str:
    return (
        "ℹ️ <b>How Druhst Works</b>\n"
        f"{DIVIDER}\n"
        "1️⃣ Druhst generates a unique, branded BSC escrow wallet for each deal.\n"
        "2️⃣ Both parties can verify the wallet's full address and live balance on BscScan.\n"
        "3️⃣ Funds stay inside for an agreed holding window before release or return.\n\n"
        f"{ANTI_POISON_WARNING}"
    )


def admin_home_card(
    *,
    chain_id: int,
    central_address: str,
    central_bnb: Optional[str],
    prefix: str,
    suffix: str,
    active_cnt: int,
    expired_cnt: int,
    closed_cnt: int,
) -> str:
    bal = f"<code>{esc(central_bnb)} BNB</code>" if central_bnb is not None else "<i>—</i>"
    return (
        f"🛡️ <b>Druhst</b> · {network_badge(chain_id)}\n"
        f"{DIVIDER}\n"
        f"🏦 <b>Main:</b> <a href=\"{addr_link(chain_id, central_address)}\">"
        f"<code>{esc(short_addr(central_address))}</code></a> · {bal}\n"
        f"👛 <b>Active:</b> <code>{active_cnt}</code>  "
        f"⏰ <code>{expired_cnt}</code>  "
        f"🔒 <code>{closed_cnt}</code>\n"
        f"{DIVIDER}\n"
        "Tap an action below:"
    )


def admin_home_kb() -> InlineKeyboardMarkup:
    return InlineKeyboardMarkup(
        [
            [
                InlineKeyboardButton("✨ New Wallet", callback_data="c:start"),
                InlineKeyboardButton("👛 Wallets", callback_data="w:list:all:0"),
            ],
            [
                InlineKeyboardButton("🔍 Verify", callback_data="ver:ask"),
                InlineKeyboardButton("⚙️ Settings", callback_data="nav:settings"),
            ],
        ]
    )


def settings_kb() -> InlineKeyboardMarkup:
    return InlineKeyboardMarkup(
        [
            [
                InlineKeyboardButton("🎨 Branding", callback_data="brand:menu"),
                InlineKeyboardButton("📜 History", callback_data="hist:0"),
            ],
            [
                InlineKeyboardButton("📊 Status", callback_data="nav:status"),
                InlineKeyboardButton("🔄 Refresh", callback_data="nav:home"),
            ],
            [InlineKeyboardButton("◀️ Back", callback_data="nav:home")],
        ]
    )


def wallet_list_kb(
    wallets: Sequence[VanityWalletRecord],
    status_filter: str,
    page: int,
    page_size: int = 6,
    mode: str = "view",
) -> InlineKeyboardMarkup:
    """Builds a sleek filterable, paginated wallet picker for view/fund/send/sweep modes."""
    total_pages = max(1, (len(wallets) + page_size - 1) // page_size)
    page = max(0, min(page, total_pages - 1))
    start = page * page_size
    chunk = wallets[start : start + page_size]

    rows: list[list[InlineKeyboardButton]] = []
    if mode == "view":
        filter_row = []
        for key, title in (
            ("all", "All"),
            ("active", "🟢 Active"),
            ("expired", "⏰ Exp"),
            ("closed", "🔒 Closed"),
        ):
            mark = "• " if status_filter == key else ""
            filter_row.append(
                InlineKeyboardButton(f"{mark}{title}", callback_data=f"w:list:{key}:0")
            )
        rows.append(filter_row)

    prefix_cb = {
        "view": "w:view",
        "fund": "f:w",
        "send": "s:w",
        "sweep": "sw:ask",
    }[mode]

    for w in chunk:
        badge = status_emoji(w.status)
        label = f"{badge} {w.label} · {short_addr(w.address, 6, 4)}"
        rows.append([InlineKeyboardButton(label, callback_data=f"{prefix_cb}:{w.id}")])

    if total_pages > 1:
        nav_prefix = {
            "view": f"w:list:{status_filter}",
            "fund": "f:pick",
            "send": "s:pick",
            "sweep": "sw:pick",
        }[mode]
        nav_row: list[InlineKeyboardButton] = []
        if page > 0:
            nav_row.append(InlineKeyboardButton("◀️ Prev", callback_data=f"{nav_prefix}:{page - 1}"))
        nav_row.append(InlineKeyboardButton(f"{page + 1}/{total_pages}", callback_data="noop"))
        if page < total_pages - 1:
            nav_row.append(InlineKeyboardButton("Next ▶️", callback_data=f"{nav_prefix}:{page + 1}"))
        rows.append(nav_row)

    footer = [InlineKeyboardButton("🏠 Home", callback_data="nav:home")]
    if mode == "view":
        footer.insert(0, InlineKeyboardButton("✨ New Wallet", callback_data="c:start"))
    rows.append(footer)
    return InlineKeyboardMarkup(rows)


def wallet_detail_card(
    record: VanityWalletRecord,
    chain_id: int,
    snap: Optional[dict] = None,
    error_note: Optional[str] = None,
) -> str:
    pat = f"0x{record.prefix or '*'}…{record.suffix or '*'}"
    dest_txt = (
        f"<code>{esc(short_addr(record.default_destination))}</code>"
        if record.default_destination
        else "Central Wallet"
    )
    key_badge = (
        "BIP-39 Seed + Hex Key" if record.key_type == "mnemonic" else "Single Hex Private Key"
    )
    lines = [
        f"{status_emoji(record.status)} <b>{esc(record.label)}</b>  <i>(#{record.id} · {esc(record.status.upper())})</i>",
        DIVIDER,
        "📍 <b>Full Address:</b>",
        f"<code>{esc(record.address)}</code>",
        f"🎨 <b>Branding:</b> <code>{esc(pat)}</code>",
        f"🔑 <b>Key Type:</b> {key_badge}",
        f"⏳ <b>Window:</b> {format_expiry(record.expires_at)}",
        f"🔄 <b>Auto-sweep:</b> {'ON' if record.auto_sweep_on_expiry else 'OFF (notify)'} → {dest_txt}",
        "",
        "💰 <b>Live On-Chain Balances</b>",
    ]
    if snap is not None:
        lines.extend(format_snapshot_lines(snap))
    elif error_note:
        lines.append(f"▫️ <i>{esc(error_note)}</i>")
    else:
        lines.append("▫️ <i>Loading…</i>")
    lines.extend(["", ANTI_POISON_WARNING])
    return "\n".join(lines)


def wallet_detail_kb(record: VanityWalletRecord, chain_id: int) -> InlineKeyboardMarkup:
    wid = record.id
    return InlineKeyboardMarkup(
        [
            [
                InlineKeyboardButton("💸 Fund", callback_data=f"f:w:{wid}"),
                InlineKeyboardButton("📤 Send", callback_data=f"s:w:{wid}"),
            ],
            [
                InlineKeyboardButton("🧹 Sweep", callback_data=f"sw:ask:{wid}"),
                InlineKeyboardButton("🔑 Key", callback_data=f"key:ask:{wid}"),
            ],
            [
                InlineKeyboardButton("🔎 BscScan", url=addr_link(chain_id, record.address)),
                InlineKeyboardButton("⋯ More", callback_data=f"w:more:{wid}"),
            ],
            [InlineKeyboardButton("◀️ Wallets", callback_data="w:list:all:0")],
        ]
    )


def wallet_more_kb(record: VanityWalletRecord) -> InlineKeyboardMarkup:
    wid = record.id
    return InlineKeyboardMarkup(
        [
            [
                InlineKeyboardButton("🔍 Verify Card", callback_data=f"ver:w:{wid}"),
                InlineKeyboardButton("⏳ Extend TTL", callback_data=f"ext:menu:{wid}"),
            ],
            [
                InlineKeyboardButton("🔄 Refresh", callback_data=f"w:view:{wid}"),
                InlineKeyboardButton("◀️ Wallet", callback_data=f"w:view:{wid}"),
            ],
        ]
    )


def verify_card(
    record: VanityWalletRecord,
    chain_id: int,
    snap: Optional[dict] = None,
    error_note: Optional[str] = None,
) -> str:
    pat = f"0x{record.prefix or '*'}…{record.suffix or '*'}"
    lines = [
        "✅ <b>Verified Druhst Escrow Wallet</b>",
        DIVIDER,
        "📍 <b>Full Address:</b>",
        f"<code>{esc(record.address)}</code>",
        f"🎨 <b>Branding:</b> <code>{esc(pat)}</code>",
        f"📌 <b>Status:</b> {status_emoji(record.status)} {esc(record.status.upper())}",
        f"⏳ <b>Window:</b> {format_expiry(record.expires_at)}",
        "",
        "💎 <b>On-Chain Balances (Live)</b>",
    ]
    if snap is not None:
        lines.extend(format_snapshot_lines(snap))
    elif error_note:
        lines.append(f"▫️ <i>{esc(error_note)}</i>")
    lines.extend(["", ANTI_POISON_WARNING])
    return "\n".join(lines)


def verify_kb(record: VanityWalletRecord, chain_id: int, is_admin: bool) -> InlineKeyboardMarkup:
    rows = [
        [InlineKeyboardButton("🔎 Inspect on BscScan", url=addr_link(chain_id, record.address))],
        [InlineKeyboardButton("🔄 Refresh Balances", callback_data=f"ver:w:{record.id}")],
    ]
    if is_admin:
        rows.append(
            [
                InlineKeyboardButton("◀️ Wallet", callback_data=f"w:view:{record.id}"),
                InlineKeyboardButton("🏠 Home", callback_data="nav:home"),
            ]
        )
    else:
        rows.append(
            [
                InlineKeyboardButton("🔍 Check Another", callback_data="ver:ask"),
                InlineKeyboardButton("🏠 Home", callback_data="nav:home"),
            ]
        )
    return InlineKeyboardMarkup(rows)


def asset_picker_kb(
    wallet_id: int,
    token_symbols: Sequence[str],
    prefix: str,  # "f:a" or "s:a"
    back_cb: str,
) -> InlineKeyboardMarkup:
    rows: list[list[InlineKeyboardButton]] = [
        [InlineKeyboardButton("🟡 BNB (Native)", callback_data=f"{prefix}:{wallet_id}:BNB")]
    ]
    token_btns = [
        InlineKeyboardButton(f"🪙 {sym}", callback_data=f"{prefix}:{wallet_id}:{sym}")
        for sym in token_symbols
    ]
    for i in range(0, len(token_btns), 2):
        rows.append(token_btns[i : i + 2])
    rows.append([InlineKeyboardButton("✏️ Custom BEP-20 Address", callback_data=f"{prefix}:{wallet_id}:_custom")])
    rows.append([InlineKeyboardButton("◀️ Back", callback_data=back_cb)])
    return InlineKeyboardMarkup(rows)


def branding_kb(prefix: str, suffix: str) -> InlineKeyboardMarkup:
    presets = [
        ("d7", "57"),
        ("da", "57"),
        ("ab", "cd"),
        ("", ""),
    ]
    rows: list[list[InlineKeyboardButton]] = []
    pair: list[InlineKeyboardButton] = []
    for p, s in presets:
        label = f"0x{p or '*'}…{s or '*'}" if (p or s) else "⚡ Random"
        if p == prefix and s == suffix:
            label = f"✅ {label}"
        pair.append(InlineKeyboardButton(label, callback_data=f"brand:set:{p or '-'}:{s or '-'}"))
        if len(pair) == 2:
            rows.append(pair)
            pair = []
    if pair:
        rows.append(pair)
    rows.append([InlineKeyboardButton("✏️ Custom Prefix / Suffix", callback_data="brand:custom")])
    rows.append([InlineKeyboardButton("🏠 Home", callback_data="nav:home")])
    return InlineKeyboardMarkup(rows)


def history_card(txs: Sequence[TxLedgerRecord], chain_id: int, page: int, page_size: int = 6) -> str:
    if not txs:
        return (
            "📜 <b>Transaction History</b>\n"
            f"{DIVIDER}\n"
            "<i>No transactions recorded yet.</i>"
        )
    total_pages = max(1, (len(txs) + page_size - 1) // page_size)
    page = max(0, min(page, total_pages - 1))
    chunk = txs[page * page_size : (page + 1) * page_size]

    lines = [f"📜 <b>Transaction History</b>  <i>(Page {page + 1}/{total_pages})</i>", DIVIDER]
    for t in chunk:
        icon = "✅" if t.status == "confirmed" else "❌"
        lines.append(
            f"{icon} <b>{tx_kind_badge(t.kind)}</b> · <code>{esc(t.amount_human)} {esc(t.token_symbol)}</code>\n"
            f"   <code>{esc(short_addr(t.from_address))}</code> → <code>{esc(short_addr(t.to_address))}</code> "
            f"· {format_relative_time(t.created_at)} · <a href=\"{tx_link(chain_id, t.tx_hash)}\">tx</a>"
        )
    return "\n".join(lines)


def history_kb(total_count: int, page: int, page_size: int = 6) -> InlineKeyboardMarkup:
    total_pages = max(1, (total_count + page_size - 1) // page_size)
    rows: list[list[InlineKeyboardButton]] = []
    if total_pages > 1:
        nav: list[InlineKeyboardButton] = []
        if page > 0:
            nav.append(InlineKeyboardButton("◀️ Prev", callback_data=f"hist:{page - 1}"))
        nav.append(InlineKeyboardButton(f"{page + 1}/{total_pages}", callback_data="noop"))
        if page < total_pages - 1:
            nav.append(InlineKeyboardButton("Next ▶️", callback_data=f"hist:{page + 1}"))
        rows.append(nav)
    rows.append(
        [
            InlineKeyboardButton("🔄 Refresh", callback_data=f"hist:{page}"),
            InlineKeyboardButton("🏠 Home", callback_data="nav:home"),
        ]
    )
    return InlineKeyboardMarkup(rows)


def credit_alert_card(
    wallet: VanityWalletRecord,
    *,
    symbol: str,
    delta_human: str,
    new_balance_human: str,
) -> str:
    return (
        f"💰 <b>Wallet Credited!</b>\n"
        f"{DIVIDER}\n"
        f"🏷 <b>Wallet:</b> <code>{esc(wallet.label)}</code>\n"
        f"📍 <b>Address:</b> <code>{esc(short_addr(wallet.address))}</code>\n"
        f"➕ <b>Received:</b> <code>+{esc(delta_human)} {esc(symbol)}</code>\n"
        f"💎 <b>New Balance:</b> <code>{esc(new_balance_human)} {esc(symbol)}</code>"
    )


def credit_alert_kb(wallet: VanityWalletRecord, chain_id: int) -> InlineKeyboardMarkup:
    return InlineKeyboardMarkup(
        [
            [
                InlineKeyboardButton("👛 Open Wallet", callback_data=f"w:view:{wallet.id}"),
                InlineKeyboardButton("🧹 Sweep", callback_data=f"sw:ask:{wallet.id}"),
            ],
            [InlineKeyboardButton("🔎 View on BscScan", url=addr_link(chain_id, wallet.address))],
        ]
    )
