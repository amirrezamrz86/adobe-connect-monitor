# How to Run on Android (Termux + Firefox)

## Prerequisites

* **Termux** installed from **F-Droid** or **GitHub Releases** (avoid the outdated Google Play build).
* **Firefox for Android** with the **Tampermonkey** add-on installed (`Menu → Extensions → Tampermonkey`).
* **v2rayNG** configured with a working server.

---

## Step 1: Configure v2rayNG Per-App Bypass

1. Open **v2rayNG → Settings → Per-app proxy**.
2. Enable **Per-app proxy** and enable **Bypass mode**.
3. **Check** **Firefox** (so Adobe Connect connects directly with your local IP).
4. Leave **Termux** and **Telegram** **unchecked** (so outbound API traffic goes through the tunnel).
5. Connect v2rayNG and note its local SOCKS5 port (default `10808` in v2rayNG settings).

## Step 2: Disable Battery Optimization

In Android **Settings → Apps**, set Battery usage to **Unrestricted** for both **Termux** and **Firefox** so Android does not suspend the WebSocket backend or audio capture when switching apps.

## Step 3: Set Up Termux & Dependencies

Open Termux and install Python and Git:

```bash
pkg update && pkg upgrade -y
pkg install python git -y
```

Place your project in `~/adobe-connect-monitor` (via `git clone` or file copy), then create the virtual environment:

```bash
cd ~/adobe-connect-monitor
python -m venv .venv
source .venv/bin/activate
python -m pip install -r requirements.txt
```

Create and edit `.env`:

```bash
cp .env.example .env
nano .env
```

Use the same `TELEGRAM_BOT_TOKEN`, `TELEGRAM_CHAT_ID`, `GEMINI_API_KEY`, and name fields as Desktop, with `PROXY_URL=socks5://127.0.0.1:10808` (matching v2rayNG's local SOCKS port). Save with `Ctrl+O`, `Enter`, `Ctrl+X`.

## Step 4: Install the Userscript in Firefox for Android

1. Open **Firefox → Extensions → Tampermonkey → Dashboard**.
2. Create a new script, paste `userscript/ac_monitor.user.js` (`v0.3.2`), save, and ensure it is **Enabled**.

## Step 5: Daily Launch Routine on Android

1. Connect **v2rayNG**.
2. In **Termux**, acquire a wake lock and start the backend:

   ```bash
   termux-wake-lock
   cd ~/adobe-connect-monitor
   source .venv/bin/activate
   python -m src.main
   ```
3. Open your Adobe Connect class in **Firefox** (refresh once if already open).
4. Tap **`🔓 باز کردن قفل صدا`** on the top-right pill if the audio context shows `(قفل)` (mobile browsers often lock autoplay until tapped).
5. Confirm **`🟢 متصل`** and moving **`RMS`** while the professor speaks, then control audio monitoring from Telegram (`/status`, `/arm`, `/disarm`). When class ends, press `Ctrl+C` in Termux and run `termux-wake-unlock`.