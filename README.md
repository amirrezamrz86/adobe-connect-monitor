# Adobe Connect Attendance Monitor

A **read-only**, real-time attendance and roll-call detection system for browser-based Adobe Connect classes. It combines a Tampermonkey userscript (`v0.3.4`), a pure-Python local WebSocket backend, a **Localhost Persian RTL Control Panel**, a frugal **Strategy C** Gemini audio pipeline (Blind ASR + local phonetic matching), on-demand live audio listening (**0 Gemini tokens**), and a Persian Telegram bot—engineered to run identically on **Windows 10/11** and **Android (Termux + Firefox)**.

---

## Key Features

### 1. Localhost Persian RTL Control Panel (`http://127.0.0.1:8766`)

* **Zero-Terminal Daily Workflow:** Launch via one-click `start_panel.bat` (Windows) or `start_panel.sh` / `ac` alias / Termux:Widget (Android).
* **Visual `.env` Editor:** Edit and save credentials, proxy settings, monitored names, and thresholds in the browser with masked secret fields (`👁️` show/hide toggle).
* **Built-in Telegram Setup Helpers:** Automatically discover your numeric `TELEGRAM_CHAT_ID` via `getUpdates` (`🔍 پیدا کردن آیدی عددی تلگرام من`) and verify connectivity (`🧪 تست اتصال تلگرام`) without external bots.
* **Process & Live Telemetry Manager:** Start, Stop, and Restart `src.main` directly from the UI with live status badges, recent alerts, token counters, and streaming logs—strictly bound to `127.0.0.1`.

### 2. Tier-0 Native UI Traps (Zero Tokens, Instant Alerts)

* **Poll Pod Detection:** Alerts immediately when a poll window opens.
* **Private Chat Detection:** Alerts when a non-public tab (anything other than `Everyone`) opens in the chat pod.
* **Microphone Permission Grant:** Alerts when microphone controls become active for your session.
* **Breakout Room Changes:** Detects breakout room banners and room switches.
* **Raised-Hand Burst:** Triggers when multiple students raise hands within a short window.

### 3. Smart Chat & Roster Engine (Zero Tokens)

* **Automatic Host/Presenter Discovery:** Continuously reads the Attendee pod (`Hosts` / `Presenters`) to prioritize messages and links from instructors.
* **Persian & Finglish Fuzzy Name Matching:** Detects mentions of your name or configured neighboring list names (`NEIGHBOR_NAMES_FA`) across Persian spelling variations, typos, and Finglish—while suppressing your own messages and bulk-loaded chat history.
* **Attendance Burst & Dynamic Consensus:** Detects rapid "present / حاضر" waves, self-name roll-call lists, and instructor prompts (e.g., "type number 5"), while filtering out class greetings and math decimals.
* **Weak-Signal Auto-Arm:** Temporarily arms audio listening automatically when weak attendance cues appear in chat or status bursts.

### 4. Strategy C Ultra-Frugal Audio Pipeline & On-Demand Live Listen

* **Universal Browser Audio Capture:** Hooks both **Web Audio API (`AudioNode.prototype.connect` for `AudioSchedulerWorklet`)** and **WebRTC / `<audio>` / `<video>`** streams in parallel without muting or modifying class playback.
* **On-Demand Live Class Listen (`🎧 شنیدن صدای کلاس (۱۰ ثانیه)` / `/listen [5-20]`):** Tap the Telegram button or send `/listen 15` anytime—**even while audio is disarmed**—to record continuous raw 16 kHz mono WAV audio directly from the class tab (bypassing the RMS silence gate) and receive it in Telegram via `sendAudio` with **0 Gemini tokens consumed**.
* **Local RMS Silence Gate (Armed Mode):** When armed (`/arm`), encodes 16 kHz mono WAV chunks (`1.5s–4.5s` with `0.7s` overlap and `0.25s` pre-roll) only when speech exceeds the RMS threshold (`0.015`).
* **Blind ASR + Local Matching (Anti-Hallucination):** Prompts Gemini (`gemini-3.5-flash-lite` with automatic 1-retry failover to `gemini-3.1-flash-lite`) for verbatim Persian transcription and general attendance classification **without** injecting student names into the prompt. Name and neighbor detection is performed deterministically in Python.
* **15-Second Audio Ring Buffer:** Pure-Python stdlib `wave` stitching (zero `ffmpeg` dependency) lets you replay the last \~15 seconds of buffered audio via `🎧 ارسال صدای آخر` / `/clip`.

### 5. Draggable Floating Pill (`v0.3.4`) & Cross-Platform Portability

* **Movable & Clamped Pill:** Grab the `⠿` header bar with mouse (Windows) or touch (Android) to move the pill away from Adobe Connect buttons. Position persists in `localStorage`, clamps inside the viewport on resize/orientation change, and resets to top-right on double-click.
* **Pure-Python / Zero-Compiled-Dependency Core:** Built with stdlib `http.server`, `subprocess`, `dataclasses`, `json`, `wave`, `difflib`, `httpx[socks]`, and `websockets` for seamless execution on Windows 10/11 and Android ARM Termux.
* **Watchdog & State Machine:** Sends a disconnect alert if the browser stops sending heartbeats for `WATCHDOG_TIMEOUT_SEC` (default 25s), manages alert cooldowns with `CRITICAL` escalation overrides, and logs full session telemetry to `sessions/session_*.jsonl`.

---

## Architecture

```text
[Browser: Control Panel UI] ◄──► http://127.0.0.1:8766 (src/control_panel.py)
                                        │ (manages .env & subprocess lifecycle)
                                        ▼
[Adobe Connect HTML5 Tab]
   │  (Read-only DOM Observer + WebAudio/WebRTC Parallel Tap)
   ▼
[Tampermonkey Userscript — ac_monitor.user.js v0.3.4]
   │  ws://127.0.0.1:8765 (Localhost only)
   ▼
[Python Backend — src/main.py]
   ├── Detector & Normalizer (Chat, Roster, Tier-0 Traps, Phonetic Match)
   ├── State Machine (Cooldown, Mute, Auto-Disarm, 25s Watchdog)
   ├── 15s Pure-Python WAV Ring Buffer + On-Demand Live Listen (0 Tokens)
   ├── JSONL Session Logger
   │
   └── Outbound via PROXY_URL (SOCKS5) ──► [Gemini Audio API (Armed Only)]
                                       └──► [Telegram Bot API]
```

---

## Project Structure

```text
adobe-connect-monitor/
├── start_panel.bat             # One-click Windows 10/11 Control Panel launcher
├── start_panel.sh              # One-command / Termux:Widget Android launcher
├── docs/
│   ├── HOW_TO_RUN_DESKTOP.md   # Full Windows 10/11 setup & run guide
│   └── HOW_TO_RUN_ANDROID.md   # Full Android (Termux + Firefox) setup & run guide
├── userscript/
│   └── ac_monitor.user.js      # v0.3.4 userscript (DOM + WebAudio/WebRTC + draggable pill + live listen)
├── src/
│   ├── control_panel.py        # Localhost Control Panel server, .env editor & Telegram ID finder
│   ├── panel_ui.html           # Responsive Persian RTL Control Panel UI
│   ├── main.py                 # Entrypoint & lifecycle wiring
│   ├── config.py               # .env loader and validation
│   ├── server.py               # Local WebSocket server, event routing & live-clip dispatch
│   ├── detector.py             # Chat burst, consensus, and Tier-0 detection rules
│   ├── normalizer.py           # Persian/Finglish normalization & phonetic matching
│   ├── audio_analyzer.py       # Gemini Strategy C Blind-ASR client & WAV ring buffer
│   ├── state_machine.py        # Cooldown, mute, arm timeout, and watchdog logic
│   └── telegram_bot.py         # Persian Telegram notifications, /listen & command handlers
├── tests/                      # 33 offline unit tests (pytest)
├── sessions/                   # Runtime JSONL session logs & DOM dumps (gitignored)
├── .env.example                # Configuration template
└── requirements.txt            # Python dependencies
```

---

## Configuration (`.env`)

You can edit all settings visually in the Control Panel (`http://127.0.0.1:8766`), or manually copy `.env.example` to `.env`:

```ini
# --- Required Credentials ---
TELEGRAM_BOT_TOKEN=YOUR_BOT_TOKEN_HERE
TELEGRAM_CHAT_ID=YOUR_NUMERIC_CHAT_ID_HERE
GEMINI_API_KEY=YOUR_GEMINI_API_KEY_HERE

# --- Gemini Audio Models (Strategy C) ---
GEMINI_AUDIO_MODEL=gemini-3.5-flash-lite
GEMINI_AUDIO_FALLBACK_MODEL=gemini-3.1-flash-lite

# --- Monitored Names ---
TARGET_NAME_FA=نام و نام خانوادگی شما
TARGET_NAME_FINGLISH=your full name
NEIGHBOR_NAMES_FA=
EXTRA_PROFESSOR_NAMES=

# --- Proxy & Local WebSocket ---
PROXY_URL=socks5://127.0.0.1:10808
WS_HOST=127.0.0.1
WS_PORT=8765

# --- Detection & Watchdog Thresholds ---
BURST_WINDOW_SEC=12
BURST_THRESHOLD=4
COOLDOWN_SEC=180
WATCHDOG_TIMEOUT_SEC=25
AUDIO_ARM_TIMEOUT_MINUTES=20
```

> **Security Note:** Never commit `.env` or `sessions/` to version control.

---

## Setup Guides

* **Desktop (Windows 10/11):** See [`docs/HOW_TO_RUN_DESKTOP.md`](docs/HOW_TO_RUN_DESKTOP.md)
* **Android (Termux + Firefox):** See [`docs/HOW_TO_RUN_ANDROID.md`](docs/HOW_TO_RUN_ANDROID.md)

---

## Controls & UI Reference

| Control | Where | What It Does | Consumes Tokens? |
| :--- | :--- | :--- | :---: |
| **`▶️ شروع پایش` / `⏹️ توقف`** | Control Panel (`:8766`) | Starts, stops, or restarts `src.main` with live logs. | No |
| **`🔍 پیدا کردن آیدی عددی`** | Control Panel (`:8766`) | Auto-detects your Telegram Chat ID via `getUpdates` and saves to `.env`. | No |
| **`⠿` Header Bar** | Browser Pill | Drag to reposition (mouse/touch); double-click to reset to top-right. | No |
| **`🔓 باز کردن قفل صدا`** | Browser Pill | Resumes the browser's `AudioContext` if locked by autoplay (`قفل` → `فعال`). | No |
| **`🔄 بروزرسانی`** | Browser Pill | Rescans host roster, polls, and audio tracks. | No |
| **`📋 کپی ساختار صفحه`** | Browser Pill | Saves a debug DOM snapshot to `sessions/` and copies it to clipboard. | No |
| **`🎧 شنیدن صدای کلاس (۱۰ ثانیه)`** / **`/listen [5-20]`** | Telegram | Records 5–20s of live class audio right now (even when disarmed) and sends `.wav` to Telegram. | **No (0 tokens)** |
| **`/arm`** (or **`🎙️ فعال‌سازی صدا`**) | Telegram | Arms Gemini verbal roll-call listening (auto-disarms after 20 min). | Yes (on speech only) |
| **`/disarm`** (or **`🔇 غیرفعال‌سازی صدا`**) | Telegram | Disarms Gemini audio listening immediately. | No |
| **`/status`** | Telegram | Returns connection health, active hosts, heartbeat age, and token count. | No |
| **`/mute` / `/unmute`** | Telegram | Temporarily silences or resumes Telegram alerts. | No |
| **`🎧 ارسال صدای آخر`** / **`/clip`** | Telegram | Sends the last \~15s stitched WAV clip from the local ring buffer. | No |

---

## Read-Only Guarantee

This monitor is strictly passive:

* **Never** posts chat messages, clicks polls, raises hands, or interacts with Adobe Connect controls.
* **Never** enables, disables, or alters your microphone or speaker audio.
* **Never** exposes its WebSocket (`:8765`) or Control Panel (`:8766`) outside `127.0.0.1`.

---

## Troubleshooting

* **Pill shows `ترک: 0` / `RMS: 0.000` during a live lecture:** Ensure Tampermonkey is running **`v0.3.4`** (delete any duplicate older script) and refresh the class tab (`F5`) so hooks register at `document-start`.
* **Telegram `🔍 پیدا کردن آیدی عددی` says no message found:** Stop any running monitor instance on Windows and Android (`⏹️ توقف`), send a fresh `/start` message to your bot in Telegram, and click the find button again.
* **Live listen (`/listen`) says audio is locked:** Click **`🔓 باز کردن قفل صدا`** once on the floating pill in your Adobe Connect tab, then retry `/listen`.
* **Pill is `🟢 متصل` but Telegram `/status` does not reply:** Check that v2ray/v2rayNG is connected and its local SOCKS5 port matches `PROXY_URL` in `.env`.