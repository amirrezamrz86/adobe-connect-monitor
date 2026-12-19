# Adobe Connect Attendance Monitor

A **read-only**, real-time attendance and roll-call detection system for browser-based Adobe Connect classes. It combines a Tampermonkey userscript, a pure-Python local WebSocket backend, a frugal **Strategy C** Gemini audio pipeline (Blind ASR + local phonetic matching), and a Persian Telegram bot—engineered to run identically on **Windows** and **Android (Termux + Firefox)**.

---

## Key Features

### 1. Tier-0 Native UI Traps (Zero Tokens, Instant Alerts)

* **Poll Pod Detection:** Alerts immediately when a poll window opens.
* **Private Chat Detection:** Alerts when a non-public tab (anything other than `Everyone`) opens in the chat pod.
* **Microphone Permission Grant:** Alerts when microphone controls become active for your session.
* **Breakout Room Changes:** Detects breakout room banners and room switches.
* **Raised-Hand Burst:** Triggers when multiple students raise hands within a short window.

### 2. Smart Chat & Roster Engine (Zero Tokens)

* **Automatic Host/Presenter Discovery:** Continuously reads the Attendee pod (`Hosts` / `Presenters`) to prioritize messages and links from instructors.
* **Persian & Finglish Fuzzy Name Matching:** Detects mentions of your name or configured neighboring list names (`NEIGHBOR_NAMES_FA`) across Persian spelling variations, typos, and Finglish—while suppressing your own messages and bulk-loaded chat history.
* **Attendance Burst & Dynamic Consensus:** Detects rapid "present / حاضر" waves, self-name roll-call lists, and instructor prompts (e.g., "type number 5"), while filtering out class greetings and math decimals.
* **Weak-Signal Auto-Arm:** Temporarily arms audio listening automatically when weak attendance cues appear in chat or status bursts.

### 3. Strategy C Ultra-Frugal Audio Pipeline

* **Universal Browser Audio Capture:** Hooks both **Web Audio API (`AudioNode.prototype.connect` for `AudioSchedulerWorklet`)** and **WebRTC / `<audio>` / `<video>`** streams in parallel without muting or modifying class playback.
* **Local RMS Silence Gate:** Encodes 16 kHz mono WAV chunks (`1.5s–4.5s` with `0.7s` overlap and `0.25s` pre-roll) **only when audio is armed** and speech exceeds the RMS threshold (`0.015`). Zero API tokens are spent while disarmed or during silence.
* **Blind ASR + Local Matching (Anti-Hallucination):** Prompts Gemini (`gemini-3.5-flash-lite` with automatic 1-retry failover to `gemini-3.1-flash-lite`) for verbatim Persian transcription and general attendance classification **without** injecting student names into the prompt, preventing prompt-priming hallucinations. Name and neighbor detection is performed deterministically in Python.
* **15-Second Audio Ring Buffer:** Pure-Python stdlib `wave` stitching (zero `ffmpeg` dependency) lets you replay the last \~15 seconds of class audio directly inside Telegram.

### 4. Reliability & Cross-Platform Portability

* **Pure-Python / Zero-Compiled-Dependency Core:** Built with stdlib `dataclasses`, `json`, `wave`, `difflib`, `httpx[socks]`, and `websockets` for seamless execution on Windows and Android ARM Termux.
* **Watchdog & State Machine:** Sends a disconnect alert if the browser stops sending heartbeats for `WATCHDOG_TIMEOUT_SEC` (default 25s), manages alert cooldowns with `CRITICAL` escalation overrides, and logs full session telemetry to `sessions/session_*.jsonl`.

---

## Architecture

```text
[Adobe Connect HTML5 Tab]
   │  (Read-only DOM Observer + WebAudio/WebRTC Parallel Tap)
   ▼
[Tampermonkey Userscript — ac_monitor.user.js]
   │  ws://127.0.0.1:8765 (Localhost only)
   ▼
[Python Backend — src/main.py]
   ├── Detector & Normalizer (Chat, Roster, Tier-0 Traps, Phonetic Match)
   ├── State Machine (Cooldown, Mute, Auto-Disarm, 25s Watchdog)
   ├── 15s Pure-Python WAV Ring Buffer + JSONL Session Logger
   │
   └── Outbound via PROXY_URL (SOCKS5) ──► [Gemini Audio API]
                                       └──► [Telegram Bot API]
```

---

## Project Structure

```text
adobe-connect-monitor/
├── docs/
│   ├── HOW_TO_RUN_DESKTOP.md   # Full Windows 10/11 setup & run guide
│   └── HOW_TO_RUN_ANDROID.md   # Full Android (Termux + Firefox) setup & run guide
├── userscript/
│   └── ac_monitor.user.js      # Browser userscript (DOM + WebAudio/WebRTC hooks + Persian UI pill)
├── src/
│   ├── main.py                 # Entrypoint & lifecycle wiring
│   ├── config.py               # .env loader and validation
│   ├── server.py               # Local WebSocket server & event routing
│   ├── detector.py             # Chat burst, consensus, and Tier-0 detection rules
│   ├── normalizer.py           # Persian/Finglish normalization & phonetic matching
│   ├── audio_analyzer.py       # Gemini Strategy C Blind-ASR client & WAV ring buffer
│   ├── state_machine.py        # Cooldown, mute, arm timeout, and watchdog logic
│   └── telegram_bot.py         # Persian Telegram notifications & command handlers
├── tests/                      # 29 offline unit tests (pytest)
├── sessions/                   # Runtime JSONL session logs & DOM dumps (gitignored)
├── .env.example                # Configuration template
└── requirements.txt            # Python dependencies
```

---

## Configuration (`.env`)

Copy `.env.example` to `.env` and populate your credentials:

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
| **`🔓 باز کردن قفل صدا`** | Browser Pill | Resumes the browser's `AudioContext` if locked by autoplay (`قفل` → `فعال`). | No |
| **`🔄 بروزرسانی`** | Browser Pill | Rescans host roster, polls, and audio tracks. | No |
| **`📋 کپی ساختار صفحه`** | Browser Pill | Saves a debug DOM snapshot to `sessions/` and copies it to clipboard. | No |
| **`/arm`** (or **`🎙️ فعال‌سازی صدا`**) | Telegram | Arms Gemini verbal roll-call listening (auto-disarms after 20 min). | Yes (on speech only) |
| **`/disarm`** (or **`🔇 غیرفعال‌سازی صدا`**) | Telegram | Disarms Gemini audio listening immediately. | No |
| **`/status`** | Telegram | Returns connection health, active hosts, heartbeat age, and token count. | No |
| **`/mute` / `/unmute`** | Telegram | Temporarily silences or resumes Telegram alerts. | No |
| **`🎧 ارسال صدای آخر`** | Telegram | Sends the last \~15s stitched WAV clip from the local ring buffer. | No |

---

## Read-Only Guarantee

This monitor is strictly passive:

* **Never** posts chat messages, clicks polls, raises hands, or interacts with Adobe Connect controls.
* **Never** enables, disables, or alters your microphone or speaker audio.
* **Never** exposes its WebSocket outside `127.0.0.1`.

---

## Troubleshooting

* **Pill shows `ترک: 0` / `RMS: 0.000` during a live lecture:** Ensure you are running userscript `v0.3.2+` (which hooks `AudioNode.prototype.connect` for `AudioSchedulerWorklet`) and refresh the class tab (`F5`) so hooks register at `document-start`.
* **PowerShell blocks `Activate.ps1`:** Run `Set-ExecutionPolicy -ExecutionPolicy RemoteSigned -Scope CurrentUser` once, or run `.\.venv\Scripts\python.exe -m src.main` directly.
* **Pill is `🟢 متصل` but Telegram `/status` does not reply:** Check that v2ray/v2rayNG is connected and its local SOCKS5 port matches `PROXY_URL` in `.env`.
* **`Configuration error: TELEGRAM_BOT_TOKEN is missing`:** Verify `.env` exists in the project root (not `.env.txt`) and contains your real tokens.