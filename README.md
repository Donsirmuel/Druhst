# Druhst (`DruhstBot`)

A Python Telegram bot for **BNB Smart Chain (BSC)** that manages a central Treasury wallet (key stored strictly in `.env`) and creates **branded vanity EOA escrow wallets** with private keys encrypted at rest, configurable holding windows (e.g., 2–7 days), 2-party transparency verification, and optional 2-of-2 split key shares.

## Workflow

1. **Central BSC Wallet (`.env`)** — Holds operational liquidity; its private key is loaded only from `CENTRAL_WALLET_PRIVATE_KEY` in `.env` (never accepted in Telegram chat).
2. **Create Branded Vanity Wallet** — Supply prefix and/or suffix hex patterns right in chat (e.g. `/create_wallet deal_104 d7 57 3`). DruhstBot mines a real BSC EOA wallet (`coincurve` / libsecp256k1), encrypts its private key at rest with Fernet, sets a holding window (`ttl_days`), and attaches a clear anti-address-poisoning warning.
3. **Fund from Central Wallet** — `/fund_bnb` or `/fund_token` sends BNB or BEP-20 tokens (e.g. USDT/USDC) directly into the vanity wallet.
4. **2-Party Transparency & Optional 2-of-2 Key Shares**
   - **Open verification:** Either party can run `/verify <0x_address>` (or click the BscScan link) to confirm the wallet belongs to Druhst and see live on-chain balances—no keys required.
   - **2-of-2 split shares:** Admins can run `/export_shares <wallet>` in a private DM to generate two XOR shares (`druhst1:...` and `druhst2:...`). Neither share alone exposes the private key; combining both recovers the exact key.
5. **Send, Receive & Close** — While active, the vanity wallet can receive funds from anyone and send BNB or BEP-20 tokens out (`/send_bnb`, `/send_token`, supporting `all` minus exact gas). When the holding window expires, DruhstBot notifies admins (and can auto-sweep if enabled for that wallet). `/sweep` returns all remaining tokens and BNB back to the Central Wallet and closes the wallet.

> **Security notice:** Short prefix/suffix vanity patterns are **for branding/recognition only**. Attackers can run address-poisoning scripts to match the first and last few hex characters. Every Druhst wallet card reminds users to verify the **full address** on BscScan before sending funds.

---

## Sleek Inline Menu UX

Send `/start` or `/menu` to open the live **Druhst Control Center** — zero command-typing required:

- **In-place navigation:** Every button edits the active card smoothly with instant spinner dismissal, `◀️ Back`, and `🏠 Home` controls.
- **Guided wizards:** Tap `✨ Create Wallet`, `💸 Fund Wallet`, `📤 Send Funds`, `🧹 Sweep / Close`, `🎨 Branding`, or `🔍 Verify Card` to step through pill buttons, quick amount presets (`0.005`–`0.1 BNB`, `💯 Send ALL`), and confirmation cards.
- **Filterable, paginated wallet browser:** Switch between `All`, `🟢 Active`, `⏰ Exp`, and `🔒 Closed` with one tap.
- **Interactive expiry alerts:** Expired wallet notifications arrive with direct `🧹 Sweep & Close`, `⏳ Extend TTL`, and `👛 Open Wallet` buttons.
- **Public 2-party portal:** Non-admin users get a clean `🔍 Verify Escrow Wallet` + `ℹ️ How Druhst Works` view without exposing admin controls or other wallets.
- **Native `/` command menu:** Registered automatically on startup via `set_my_commands`.

All slash commands continue to work alongside the buttons for power users.

---

## Project Layout

```
druhst-bot/
├── druhst/
│   ├── config.py        # .env loader & validation
│   ├── crypto_store.py  # Fernet encryption at rest + 2-of-2 split/combine helpers
│   ├── vanity.py        # Fast coincurve (libsecp256k1) EOA prefix/suffix generator
│   ├── db.py            # Async SQLite wallet registry, expiry & transaction ledger
│   ├── web3_service.py  # BSC Web3 wrapper (PoA middleware, BNB/BEP-20 send/all)
│   ├── ui.py            # Modern emoji cards, badges, pagination & inline keyboards
│   ├── handlers.py      # Inline callbacks, guided wizards & slash commands
│   └── main.py          # Entrypoint, command menu & interactive expiry alerts
├── tests/               # Pytest suite (vanity, 2-of-2 shares, crypto, DB, UI)
├── requirements.txt
├── pyproject.toml
└── .env.example
```

---

## Quick Start

```bash
cd druhst-bot
python3 -m venv .venv
source .venv/bin/activate
pip install -r requirements.txt
cp .env.example .env
```

Generate a `MASTER_ENCRYPTION_KEY`:

```bash
python3 -c "from cryptography.fernet import Fernet; print(Fernet.generate_key().decode())"
```

Fill in `.env`:
- `TELEGRAM_BOT_TOKEN` — from `@BotFather` (for `DruhstBot`)
- `ADMIN_USER_IDS` — comma-separated numeric Telegram user IDs
- `CENTRAL_WALLET_PRIVATE_KEY` — private key of your central BSC wallet (test on **BSC Testnet `chainId=97`** first!)
- `MASTER_ENCRYPTION_KEY` — the Fernet key generated above
- `TOKEN_ADDRESSES_JSON` — BEP-20 tokens (Testnet USDT/USDC included in `.env.example`; Mainnet USDT is `0x55d398326f99059fF775485246999027B3197955`, USDC is `0x8AC76a51cc950d9822D68b83fE1Ad97B32Cd580d` — always double-check on BscScan).
- `DEFAULT_VANITY_PREFIX` / `DEFAULT_VANITY_SUFFIX` — hex chars only (`0-9`, `a-f`), without `0x`.

Start the bot:

```bash
python -m druhst.main
```

---

## Commands

| Command | Access | Description |
|---|---|---|
| `/verify <0x_address>` | **Public** | Confirms whether an address is a Druhst wallet and displays live on-chain balances + BscScan link |
| `/start`, `/help` | Admin | Overview & current config |
| `/status` | Admin | BSC RPC health, Central Wallet balances, active/expired counts |
| `/set_vanity <prefix\|-> <suffix\|->` | Admin | Set default hex branding prefix/suffix |
| `/create_wallet <label> [prefix\|-] [suffix\|-] [ttl_days\|-] [dest\|-] [auto_sweep:yes\|no]` | Admin | Mine a new vanity EOA wallet with expiry window |
| `/wallets` | Admin | List vanity wallets & status |
| `/wallet <label_or_id_or_addr>` | Admin | Full details & live balances |
| `/extend_ttl <label_or_id> <extra_days>` | Admin | Extend active holding period |
| `/export_shares <label_or_id>` | Admin (DM) | Export 2-of-2 split key shares |
| `/check_shares <share1> <share2>` | Admin (DM) | Verify shares reconstruct the wallet (deletes message, doesn't echo key) |
| `/fund_bnb <label_or_id> <amount_bnb>` | Admin | Fund vanity wallet from Central Wallet |
| `/fund_token <label_or_id> <symbol_or_addr> <amount>` | Admin | Fund BEP-20 tokens from Central Wallet |
| `/send_bnb <label_or_id> <dest> <amount\|all> [force]` | Admin | Send BNB out from vanity wallet |
| `/send_token <label_or_id> <symbol_or_addr> <dest> <amount\|all> [force]` | Admin | Send BEP-20 tokens out from vanity wallet |
| `/sweep <label_or_id>` | Admin | Sweep tokens + remaining BNB back to Central Wallet & close |
| `/history [limit]` | Admin | Show recent ledger transactions |

## Hex Note & Mining Speed

- BSC addresses only contain hexadecimal characters (`0-9`, `a-f`), so letters like `r`, `u`, `s`, `t`, `h` cannot appear in an address (e.g., use hex branding like `d7...57` or `da...57`).
- Each extra hex character increases expected search time by `16×`. Keep combined `prefix + suffix` at **≤ 4–5 hex characters** for fast interactive creation inside Telegram chat.

## Running Tests

```bash
pytest -v
```
