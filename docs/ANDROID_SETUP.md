# Android Mobile Setup Guide (Termux + Firefox + v2rayNG)

This guide runs the exact same Python backend (`src/`) and read-only Userscript (`userscript/ac_monitor.user.js`) directly on an Android phone with:
- **Direct Iranian IP** for **Firefox for Android** (so `webinar3.um.ac.ir` / `webinar2.um.ac.ir` never block your login),
- **v2rayNG tunnel** for **Termux** (Gemini + Telegram) and **Telegram**,
- **Localhost WebSocket (`ws://127.0.0.1:8765`)** between Firefox and Termux (allowed by browsers even on HTTPS pages because `127.0.0.1` is a trustworthy origin),
- **Zero C++ compilation headaches** (automatically uses pure-Python `difflib` when `rapidfuzz` is omitted).

---

## 1. Per-App Split Tunneling in v2rayNG

Configure **v2rayNG** first so Firefox uses your Iranian IP while Termux and Telegram go through your v2ray server:

1. Open **v2rayNG** → tap the **☰ menu** (top-left) → **Settings**.
2. Enable **Per-app proxy** (`پروکسی برای هر برنامه`).
3. Enable **Bypass mode** (`حالت دور زدن` / `Bypass selected apps`).
4. In the app list, **check ONLY**:
   - **Firefox** (and any university LMS app if you use one).
   - Leave **Termux** and **Telegram** **UNCHECKED** so both route through v2ray.
5. Check **Settings → Local SOCKS5 port** (default is `10808`).
6. Connect v2rayNG normally.

### How to Set `PROXY_URL` in `.env` on Android
- **Option A — Recommended (v2rayNG VPN Mode with Firefox Bypassed):**
  Because v2rayNG's Android VPN automatically tunnels all traffic from Termux, leave `PROXY_URL` **blank** in Termux's `.env`:
  ```dotenv
  PROXY_URL=
