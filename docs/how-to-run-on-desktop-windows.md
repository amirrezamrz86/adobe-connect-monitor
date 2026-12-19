# How to Run on Desktop (Windows 10/11)

## Prerequisites

* **Python 3.11+** installed and added to `PATH`.
* **Chrome, Edge, or Firefox** with the **Tampermonkey** browser extension installed.
* **v2ray client** (e.g., v2rayN) configured with a working server and local SOCKS5 port `127.0.0.1:10808`.
* **Credentials ready:** Telegram Bot Token (from `@BotFather`) and a Gemini API Key. *(You do not need `@userinfobot`—the Control Panel detects your numeric Telegram Chat ID automatically.)*

---

## Step 1: Configure Split-Tunnel Proxy (v2ray)

1. Start your v2ray client and verify the local SOCKS5 inbound port is **`10808`**.
2. Set **System Proxy = OFF** and **TUN Mode = OFF**.
   * *Why:* Your browser connects to the university Adobe Connect server directly with your local IP, while the Python backend routes only Gemini and Telegram API traffic through `socks5://127.0.0.1:10808`.

## Step 2: Launch the Control Panel (One-Click)

1. Open your project folder (`D:\Gem-proj\adobe-connect-monitor\`) and double-click **`start_panel.bat`**.
   * On the first run, `start_panel.bat` automatically creates `.venv`, installs `requirements.txt` (falling back to your local SOCKS5 proxy if needed), and opens **`http://127.0.0.1:8766`** in your browser.
2. *(Optional Desktop Shortcut)* Right-click `start_panel.bat` → **Show more options** → **Send to → Desktop (create shortcut)** and rename it to **AC Monitor Panel**.

## Step 3: Configure `.env` in the Control Panel

In **`http://127.0.0.1:8766`**:

1. Verify **`PROXY_URL`** is `socks5://127.0.0.1:10808`.
2. Paste your **`TELEGRAM_BOT_TOKEN`**, **`GEMINI_API_KEY`**, and your Persian/Finglish name fields (`TARGET_NAME_FA`, `TARGET_NAME_FINGLISH`).
3. To auto-fill **`TELEGRAM_CHAT_ID`**:
   * Open your bot in Telegram and send `/start` (make sure no other instance of the monitor is running on Windows or Android).
   * Click **`🔍 پیدا کردن آیدی عددی تلگرام من`** in the Control Panel—it detects your numeric ID and saves it to `.env`.
4. Click **`🧪 تست اتصال تلگرام`** to confirm you receive the Persian test message, then click **`💾 ذخیره تنظیمات (.env)`**.

## Step 4: Install / Update the Browser Userscript (`v0.3.4`)

1. Open the **Tampermonkey** dashboard in your browser and create (or edit) **Adobe Connect Attendance Monitor**.
2. Paste the full contents of `userscript/ac_monitor.user.js` (**`v0.3.4`**) and press `Ctrl+S`.
3. Confirm only one copy of the script is installed and its toggle is **ON**.

## Step 5: Start Monitoring & Verify

1. In the Control Panel (`http://127.0.0.1:8766`), click **`▶️ شروع پایش`**.
   * Confirm the status badge turns **`در حال اجرا`** and the live log box prints `Telegram connected` and `Starting WebSocket server on ws://127.0.0.1:8765`.
2. Open your Adobe Connect class tab (or press `F5` to refresh if it was already open).
3. Check the floating pill:
   * Status shows **`🟢 متصل | آماده‌باش | میزبان: 1+`**.
   * Grab the **`⠿`** header bar to drag the pill anywhere (position is saved automatically; double-click the header to reset to top-right).
   * When the professor speaks, **`ترک`** is `1+` and **`RMS`** moves above `0.000`. If it shows `(قفل)`, click **`🔓 باز کردن قفل صدا`** once.
4. Test in Telegram:
   * Send `/status` to see live health and token stats.
   * Tap **`🎧 شنیدن صدای کلاس (۱۰ ثانیه)`** (or send `/listen 15`) to hear live class audio right now with **0 Gemini tokens**.
   * Use `/arm` to enable Gemini verbal roll-call detection and `/disarm` to turn it off.

---

## Optional: Running Unit Tests (PowerShell)

```powershell
cd D:\Gem-proj\adobe-connect-monitor
.\.venv\Scripts\Activate.ps1
pytest -v
```

All **33** offline tests should pass.