# How to Run on Desktop (Windows 10/11)

## Prerequisites

* **Python 3.11+** installed and added to `PATH`.
* **Chrome, Edge, or Firefox** with the **Tampermonkey** browser extension installed.
* **v2ray client** (e.g., v2rayN) configured with a working server and local SOCKS5 port `127.0.0.1:10808`.
* **Credentials ready:** Telegram Bot Token (from `@BotFather`), your numeric Telegram Chat ID (from `@userinfobot`), and a Gemini API Key.

---

## Step 1: Configure Split-Tunnel Proxy (v2ray)

1. Start your v2ray client and verify the local SOCKS5 inbound port is **`10808`**.
2. Set **System Proxy = OFF** and **TUN Mode = OFF**.
   * *Why:* Your browser connects to the university Adobe Connect server directly with your local IP, while the Python backend routes only Gemini and Telegram API traffic through `socks5://127.0.0.1:10808`.

## Step 2: Set Up the Python Environment

Open PowerShell in your project directory:

```powershell
cd D:\Gem-proj\adobe-connect-monitor
python -m venv .venv
```

Allow local PowerShell activation scripts once (if you get an `UnauthorizedAccess` error):

```powershell
Set-ExecutionPolicy -ExecutionPolicy RemoteSigned -Scope CurrentUser
```

Activate the virtual environment and install dependencies:

```powershell
.\.venv\Scripts\Activate.ps1
python -m pip install -r requirements.txt
```

*(If `pip` cannot reach PyPI without your proxy, run `python -m pip install --proxy socks5://127.0.0.1:10808 -r requirements.txt`.)*

## Step 3: Create and Fill `.env`

```powershell
Copy-Item .env.example .env
notepad .env
```

Fill in your credentials (no quotes around values), keep `PROXY_URL=socks5://127.0.0.1:10808`, save (`Ctrl+S`), and close Notepad. Confirm the file is named `.env` (not `.env.txt`) via:

```powershell
Get-ChildItem -Force .env*
```

## Step 4: Install the Browser Userscript

1. Open the **Tampermonkey** dashboard in your browser and click **+** (Create a new script).
2. Copy the full contents of `userscript/ac_monitor.user.js` (`v0.3.2`) into the editor and press `Ctrl+S`.
3. Confirm the script toggle is **ON**.

## Step 5: Start & Verify

1. Run the test suite once (optional) and start the backend:

   ```powershell
   pytest -v
   python -m src.main
   ```

   Confirm the terminal logs `Telegram connected` and `server listening on 127.0.0.1:8765`.
2. Open your Adobe Connect class tab (or press `F5` to refresh if it was already open).
3. Check the floating pill in the top-right corner:
   * Status shows **`🟢 متصل | آماده‌باش | میزبان: 1+`**.
   * When the professor speaks, **`ترک`** is `1` (or higher) and **`RMS`** moves above `0.000`.
   * If the pill shows `(قفل)` (`suspended`), click **`🔓 باز کردن قفل صدا`** once.
4. Send `/status` to your Telegram bot to verify end-to-end alerts. Use `/arm` to enable Gemini audio listening and `/disarm` to turn it off.