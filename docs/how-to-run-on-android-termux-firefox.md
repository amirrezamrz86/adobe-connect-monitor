# How to Run on Android (Termux + Firefox)

## Prerequisites

* **Termux** installed from **F-Droid** or **GitHub Releases** (avoid the outdated Google Play build).
* **Firefox for Android** with the **Tampermonkey** add-on installed (`Menu → Extensions → Tampermonkey`).
* **v2rayNG** configured with a working server.
* *(Optional for one-tap home screen launch)* **Termux:Widget** installed from the **same source** as Termux (both F-Droid or both GitHub).

---

## Step 1: Configure v2rayNG Per-App Bypass

1. Open **v2rayNG → Settings → Per-app proxy**.
2. Enable **Per-app proxy** and enable **Bypass mode**.
3. **Check** **Firefox** (so Adobe Connect connects directly with your local IP).
4. Leave **Termux** and **Telegram** **unchecked** (so outbound API traffic goes through the tunnel).
5. Connect v2rayNG and verify its local SOCKS5 port (default `10808` in v2rayNG settings).

## Step 2: Disable Battery Optimization

In Android **Settings → Apps**, set Battery usage to **Unrestricted** for both **Termux** and **Firefox** so Android does not suspend the WebSocket backend or audio capture when switching apps.

## Step 3: Clone & First-Time Setup in Termux

Open Termux, install Python and Git, and prepare `start_panel.sh`:

```bash
pkg update && pkg upgrade -y
pkg install python git -y
cd ~/adobe-connect-monitor
sed -i 's/\r$//' start_panel.sh
chmod +x start_panel.sh
./start_panel.sh
```

On the first run, `start_panel.sh` automatically creates `.venv`, installs `requirements.txt`, acquires a `termux-wake-lock`, and starts the Control Panel at **`http://127.0.0.1:8766`**.

## Step 4: Set Up a Quick Launch Shortcut (Pick One)

### Option A: One-Word Termux Alias (`ac`)

Run once in Termux (uses `$HOME` so it expands properly):

```bash
echo 'alias ac="$HOME/adobe-connect-monitor/start_panel.sh"' >> ~/.bashrc
echo 'source ~/.bashrc' >> ~/.bash_profile
source ~/.bashrc
```

From now on, just open Termux and type **`ac`** + Enter.

### Option B: One-Tap Home Screen Button (`Termux:Widget`)

1. Grant **Display over other apps** permission to Termux in **Android Settings → Apps → Termux**.
2. Create the shortcut script once in Termux:

   ```bash
   mkdir -p ~/.shortcuts
   cat <<'EOF' > ~/.shortcuts/AC-Monitor.sh
   #!/data/data/com.termux/files/usr/bin/bash
   exec "$HOME/adobe-connect-monitor/start_panel.sh"
   EOF
   chmod +x ~/.shortcuts/AC-Monitor.sh
   ```
3. Long-press your Android home screen → **Widgets** → add **Termux:Widget** (or **Termux Shortcut**) and tap **`AC-Monitor.sh`**.

## Step 5: Configure `.env` & Install Userscript (`v0.3.4`) in Firefox

1. Open **`http://127.0.0.1:8766`** in **Firefox for Android** (bookmark it for quick access).
2. Enter your `TELEGRAM_BOT_TOKEN`, `GEMINI_API_KEY`, `PROXY_URL` (`socks5://127.0.0.1:10808`), and name fields, then tap **`🔍 پیدا کردن آیدی عددی تلگرام من`** (stop the Windows monitor first if both share the same bot token), **`🧪 تست اتصال تلگرام`**, and **`💾 ذخیره تنظیمات (.env)`**.
3. Open **Firefox → Extensions → Tampermonkey → Dashboard**, paste `userscript/ac_monitor.user.js` (**`v0.3.4`**), save, and ensure only one copy is enabled.

## Step 6: Daily Launch Routine on Android

1. Connect **v2rayNG**.
2. Launch the panel via **`ac`** in Termux (or tap **`AC-Monitor.sh`** on your home screen).
3. In Firefox, open **`http://127.0.0.1:8766`** and tap **`▶️ شروع پایش`**.
4. Open your Adobe Connect class tab in Firefox (refresh once if already open):
   * Drag the floating pill by its **`⠿`** header bar if it overlaps any toolbar button.
   * Tap **`🔓 باز کردن قفل صدا`** once if the audio context shows `(قفل)`.
   * Confirm **`🟢 متصل`** and moving **`RMS`** while the professor speaks.
5. Control everything from Telegram: `/status`, **`🎧 شنیدن صدای کلاس (۱۰ ثانیه)`** / `/listen` (**0 Gemini tokens**), `/arm`, and `/disarm`.
6. When class ends, switch back to Termux and press **`Ctrl+C`**—`start_panel.sh` automatically stops the monitor and releases `termux-wake-unlock`.