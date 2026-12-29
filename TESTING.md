# Testing DruhstBot Locally (BSC Testnet)

This guide walks you through running and testing **Druhst (`DruhstBot`)** safely on your own machine using **BSC Testnet** — free test funds, zero real money at risk.

> **Security rule:** Never paste your BotFather token, seed phrase, or private key into any chat or commit them to Git. Put them only in your local `.env` file.

---

## Step 1: Clone & Install

```bash
git clone https://github.com/Donsirmuel/Druhst.git
cd Druhst
python3 -m venv .venv
source .venv/bin/activate        # Windows PowerShell: .venv\Scripts\Activate.ps1
pip install -r requirements.txt
cp .env.example .env             # Windows: copy .env.example .env
```

---

## Step 2: Gather Your 4 `.env` Values

1. **Telegram Bot Token (`TELEGRAM_BOT_TOKEN`)**
   - Open Telegram and message **`@BotFather`**.
   - Send `/newbot` → name it `Druhst` → choose a username like `DruhstBot` (or `DruhstTestBot` if taken).
   - Copy the HTTP API token it returns.

2. **Your Numeric Telegram User ID (`ADMIN_USER_IDS`)**
   - Message **`@userinfobot`** (or `@RawDataBot`) on Telegram.
   - Copy your numeric `Id` (e.g. `123456789`).

3. **Fresh Throwaway BSC Testnet Wallet (`CENTRAL_WALLET_PRIVATE_KEY`)**
   *(Don't use your real wallet for testing — generate a brand-new one.)*
   ```bash
   python -c "from eth_account import Account; a = Account.create(); print('Address:', a.address); print('Private key:', a.key.hex())"
   ```
   - Copy the **Private key** for `.env`.
   - Keep the **Address** handy if you want to request free Testnet BNB.

4. **Encryption Key (`MASTER_ENCRYPTION_KEY`)**
   ```bash
   python -c "from cryptography.fernet import Fernet; print(Fernet.generate_key().decode())"
   ```
   - Copy the printed Fernet key.

Open `.env` in your editor and fill in these 4 lines (everything else is already pre-set for **BSC Testnet, `chainId=97`**):

```env
TELEGRAM_BOT_TOKEN=your_botfather_token
ADMIN_USER_IDS=your_numeric_telegram_id
CENTRAL_WALLET_PRIVATE_KEY=0x_your_testnet_private_key
MASTER_ENCRYPTION_KEY=your_generated_fernet_key
```

---

## Step 3: Start the Bot

```bash
python -m druhst.main
```

You should see:

```text
INFO druhst.main: Starting DruhstBot (long polling)...
```

Keep that terminal window open while testing. Press `Ctrl+C` anytime to stop.

---

## Step 4: Walk Through the UI & Features in Telegram

Open your bot in Telegram and tap **Start** (or send `/start`):

1. **Dashboard & Status:** Tap `📊 System Status` to confirm BSC Testnet RPC connectivity and your Central Wallet address.
2. **Branding:** Tap `🎨 Branding` → select a preset like `0xd7…57` or enter your own hex prefix/suffix (`0-9`, `a-f`).
3. **Create a Branded Vanity Wallet (single hex private key):**
   - Tap `✨ Create Wallet` → enter a label (e.g. `deal_001`) → choose a branding pattern → pick TTL (`1 Day`) → toggle expiry behavior → tap `🚀 Mine & Create Wallet`.
4. **Create a BIP-39 Mnemonic Wallet (12-word seed phrase + hex private key):**
   - Tap `✨ Create Wallet` → enter a label (e.g. `seed_001`) → tap `📝 BIP-39 Seed Phrase` → pick TTL → tap `🚀 Mine & Create Wallet`.
   - Or run `/create_mnemonic seed_001 12 3` (use `24` for a 24-word phrase).
5. **Transparency / Verify Card:**
   - Tap `🔍 Verify Card` (or send `/verify <full_0x_address>` from a second Telegram account to preview the public non-admin view).
6. **Export & Verify Standard Keys (DM only):**
   - Open any wallet in your **private DM** → tap `🔑 Export Key` → reveal the **single hexadecimal private key** (and the **BIP-39 mnemonic phrase** if it is a mnemonic wallet).
   - Tap `🗑 Hide & Delete Message` once saved to wipe it from chat.
   - To verify a saved key or phrase without echoing secrets back, run `/verify_key <mnemonic_or_hex_key>` in a private DM (your message is deleted automatically).
7. **Optional — Test Live On-Chain Transfers (Free Testnet BNB):**
   - Request free `tBNB` from the official BNB Chain Testnet Faucet (`https://www.bnbchain.org/en/testnet-faucet`) to your throwaway Central Wallet **Address**.
   - In DruhstBot: tap `💸 Fund Wallet` → pick `deal_001` → `🟡 BNB` → `0.005 BNB` → confirm.
   - Tap `📤 Send Funds` (or `🧹 Sweep / Close`) to return funds to `🏦 Central Wallet` and inspect the BscScan Testnet transaction links.

---

## Step 5: Run Automated Tests

```bash
pytest -v
```

All unit tests covering vanity mining, BIP-39 mnemonics, hex key validation, Fernet encryption, SQLite expiry lifecycle, and inline menu callbacks should pass.
