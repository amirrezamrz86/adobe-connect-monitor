"""
Localhost-Only Pure-Python Control Panel for Adobe Connect Attendance Monitor.

- Zero additional dependencies: Python stdlib (`http.server`, `subprocess`, `threading`)
  + `httpx[socks]` (already required by the project).
- Runs identically on Windows 10/11 and Android Termux (Python 3.11–3.15, zero compiled deps).
- Strictly bound to 127.0.0.1 with Host/Origin checks.
- Manages `.env` configuration, built-in Telegram Chat ID discovery (`getUpdates`),
  Telegram connection testing (`getMe` + `sendMessage`), and `src.main` subprocess lifecycle.
"""

from __future__ import annotations

import argparse
import atexit
import json
import os
import re
import shutil
import signal
import subprocess
import sys
import threading
import time
import webbrowser
from collections import deque
from datetime import datetime
from http import HTTPStatus
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import Any
from urllib.parse import urlparse

try:
    import httpx
except ImportError:
    httpx = None  # type: ignore[assignment]

PROJECT_ROOT = Path(__file__).resolve().parent.parent
ENV_PATH = PROJECT_ROOT / ".env"
ENV_EXAMPLE_PATH = PROJECT_ROOT / ".env.example"
SESSIONS_DIR = PROJECT_ROOT / "sessions"
PANEL_UI_PATH = Path(__file__).resolve().parent / "panel_ui.html"

ANSI_ESCAPE_RE = re.compile(r"\x1b\[[0-9;]*[A-Za-z]")
MAX_REQUEST_BODY_BYTES = 65_536

DEFAULT_CONFIG: dict[str, str] = {
    "TELEGRAM_BOT_TOKEN": "",
    "TELEGRAM_CHAT_ID": "",
    "GEMINI_API_KEY": "",
    "GEMINI_AUDIO_MODEL": "gemini-3.5-flash-lite",
    "GEMINI_AUDIO_FALLBACK_MODEL": "gemini-3.1-flash-lite",
    "TARGET_NAME_FA": "",
    "TARGET_NAME_FINGLISH": "",
    "NEIGHBOR_NAMES_FA": "",
    "EXTRA_PROFESSOR_NAMES": "",
    "PROXY_URL": "socks5://127.0.0.1:10808",
    "WS_HOST": "127.0.0.1",
    "WS_PORT": "8765",
    "BURST_WINDOW_SEC": "12",
    "BURST_THRESHOLD": "4",
    "COOLDOWN_SEC": "180",
    "WATCHDOG_TIMEOUT_SEC": "25",
    "AUDIO_ARM_TIMEOUT_MINUTES": "20",
}

MANAGED_KEYS: tuple[str, ...] = tuple(DEFAULT_CONFIG.keys())

PLACEHOLDER_MARKERS: tuple[str, ...] = (
    "YOUR_",
    "PLACEHOLDER",
    "CHANGE_ME",
    "REPLACE_ME",
)


def _strip_quotes(val: str) -> str:
    s = val.strip()
    if len(s) >= 2 and ((s[0] == '"' and s[-1] == '"') or (s[0] == "'" and s[-1] == "'")):
        return s[1:-1]
    return s


def _sanitize_env_value(val: Any) -> str:
    return str(val if val is not None else "").replace("\r", "").replace("\n", "").strip()


def _is_placeholder(val: str) -> bool:
    upper = val.strip().upper()
    if not upper:
        return True
    return any(marker in upper for marker in PLACEHOLDER_MARKERS)


def parse_env_file(path: Path) -> dict[str, str]:
    values: dict[str, str] = {}
    if not path.exists():
        return values
    try:
        text = path.read_text(encoding="utf-8-sig")
    except Exception:
        return values

    for raw_line in text.splitlines():
        line = raw_line.strip()
        if not line or line.startswith("#") or "=" not in line:
            continue
        key, raw_val = line.split("=", 1)
        key = key.strip()
        if not key:
            continue
        values[key] = _strip_quotes(raw_val)
    return values


def load_config_payload() -> dict[str, Any]:
    env_exists = ENV_PATH.exists()
    merged = dict(DEFAULT_CONFIG)
    if ENV_EXAMPLE_PATH.exists():
        for k, v in parse_env_file(ENV_EXAMPLE_PATH).items():
            if k in merged and not _is_placeholder(v):
                merged[k] = v
    if env_exists:
        for k, v in parse_env_file(ENV_PATH).items():
            if k in merged:
                merged[k] = v

    return {
        "env_exists": env_exists,
        "env_path": str(ENV_PATH),
        "values": merged,
    }


def save_env_values(updates: dict[str, Any]) -> dict[str, str]:
    """
    Updates `.env` cleanly in UTF-8 (no BOM), preserving existing comments,
    key ordering, and any unmanaged custom keys.
    """
    clean_updates: dict[str, str] = {}
    for key in MANAGED_KEYS:
        if key in updates:
            clean_updates[key] = _sanitize_env_value(updates[key])

    template_path = ENV_PATH if ENV_PATH.exists() else ENV_EXAMPLE_PATH
    existing_lines: list[str] = []
    if template_path.exists():
        try:
            existing_lines = template_path.read_text(encoding="utf-8-sig").splitlines()
        except Exception:
            existing_lines = []

    written_keys: set[str] = set()
    output_lines: list[str] = []

    for raw_line in existing_lines:
        stripped = raw_line.strip()
        if not stripped or stripped.startswith("#") or "=" not in stripped:
            output_lines.append(raw_line)
            continue
        key, _ = stripped.split("=", 1)
        key = key.strip()
        if key in clean_updates:
            output_lines.append(f"{key}={clean_updates[key]}")
            written_keys.add(key)
        else:
            output_lines.append(raw_line)

    missing_keys = [k for k in MANAGED_KEYS if k in clean_updates and k not in written_keys]
    if missing_keys:
        if output_lines and output_lines[-1].strip():
            output_lines.append("")
        for k in missing_keys:
            output_lines.append(f"{k}={clean_updates[k]}")

    content = "\n".join(output_lines).rstrip("\n") + "\n"
    ENV_PATH.write_text(content, encoding="utf-8", newline="\n")
    return parse_env_file(ENV_PATH)


def _format_httpx_error(exc: Exception, proxy_url: str) -> str:
    if httpx is not None:
        if isinstance(exc, httpx.ConnectTimeout | httpx.ReadTimeout | httpx.TimeoutException):
            return (
                "درخواست به سرور تلگرام تایم‌اوت شد. "
                "اتصال اینترنت و وضعیت سرور v2ray / v2rayNG را بررسی کنید."
            )
        if isinstance(exc, httpx.ProxyError | httpx.ConnectError):
            proxy_note = proxy_url or "(بدون پروکسی)"
            return (
                f"اتصال از طریق پروکسی «{proxy_note}» برقرار نشد. "
                "مطمئن شوید v2ray یا v2rayNG روشن است و پورت SOCKS5 آن با PROXY_URL یکی است."
            )
    return f"خطای شبکه: {type(exc).__name__}: {exc}"


def _build_http_client(proxy_url: str, timeout: float = 15.0) -> Any:
    if httpx is None:
        raise RuntimeError(
            "کتابخانه httpx در این محیط پایتون نصب نیست. لطفاً پنل را از داخل .venv اجرا کنید."
        )
    kwargs: dict[str, Any] = {"timeout": timeout}
    if proxy_url:
        kwargs["proxy"] = proxy_url
    return httpx.Client(**kwargs)


def telegram_find_chat_id(
    bot_token: str,
    proxy_url: str,
    monitor_running: bool,
) -> dict[str, Any]:
    token = _sanitize_env_value(bot_token)
    proxy = _sanitize_env_value(proxy_url)

    if _is_placeholder(token) or ":" not in token:
        return {
            "ok": False,
            "error": "ابتدا توکن معتبر ربات (TELEGRAM_BOT_TOKEN) دریافتی از @BotFather را وارد کنید.",
        }

    base_url = f"https://api.telegram.org/bot{token}"
    try:
        with _build_http_client(proxy, timeout=15.0) as client:
            me_resp = client.get(f"{base_url}/getMe")
            if me_resp.status_code == 401:
                return {
                    "ok": False,
                    "error": "توکن ربات نامعتبر است (خطای 401). لطفاً توکن را از @BotFather دوباره بررسی کنید.",
                }
            if me_resp.status_code != 200:
                return {
                    "ok": False,
                    "error": f"خطا در بررسی ربات (HTTP {me_resp.status_code}): {me_resp.text[:200]}",
                }
            me_data = me_resp.json()
            if not me_data.get("ok"):
                return {
                    "ok": False,
                    "error": f"پاسخ نامعتبر از تلگرام: {me_data.get('description', 'نامشخص')}",
                }
            bot_info = me_data.get("result") or {}
            bot_username = bot_info.get("username", "")

            upd_resp = client.get(f"{base_url}/getUpdates", params={"limit": 30})
            if upd_resp.status_code == 409:
                extra = (
                    "سرور پایش در همین پنل در حال اجراست و از getUpdates استفاده می‌کند. "
                    "ابتدا دکمه «⏹️ توقف» را بزنید و دوباره تلاش کنید."
                    if monitor_running
                    else "این ربات هم‌زمان در جای دیگری در حال دریافت پیام (polling) است. "
                    "آن را متوقف کنید و دوباره تلاش کنید."
                )
                return {
                    "ok": False,
                    "bot_username": bot_username,
                    "error": f"تداخل دریافت پیام تلگرام (کد 409): {extra}",
                }
            if upd_resp.status_code != 200:
                return {
                    "ok": False,
                    "bot_username": bot_username,
                    "error": f"خطا در دریافت پیام‌ها (HTTP {upd_resp.status_code}): {upd_resp.text[:200]}",
                }

            upd_data = upd_resp.json()
            results = upd_data.get("result") or []
    except Exception as exc:
        return {"ok": False, "error": _format_httpx_error(exc, proxy)}

    seen_ids: set[int] = set()
    chats: list[dict[str, Any]] = []

    for item in reversed(results):
        if not isinstance(item, dict):
            continue
        msg = (
            item.get("message")
            or item.get("edited_message")
            or item.get("channel_post")
            or (item.get("callback_query") or {}).get("message")
            or item.get("my_chat_member")
            or item.get("chat_member")
        )
        if not isinstance(msg, dict):
            continue
        chat = msg.get("chat")
        if not isinstance(chat, dict) or "id" not in chat:
            continue
        chat_id = int(chat["id"])
        if chat_id in seen_ids:
            continue
        seen_ids.add(chat_id)

        first = str(chat.get("first_name") or "").strip()
        last = str(chat.get("last_name") or "").strip()
        full_name = f"{first} {last}".strip()
        title = str(chat.get("title") or full_name or chat.get("username") or chat_id)
        chats.append(
            {
                "id": str(chat_id),
                "type": str(chat.get("type") or "unknown"),
                "title": title,
                "username": str(chat.get("username") or ""),
                "last_text": str(msg.get("text") or "").strip()[:60],
            }
        )

    if not chats:
        bot_ref = f"@{bot_username}" if bot_username else "ربات خود"
        return {
            "ok": False,
            "needs_message": True,
            "bot_username": bot_username,
            "error": (
                f"هنوز پیامی از شما پیدا نشد. در تلگرام وارد {bot_ref} شوید، "
                "دستور /start یا یک پیام کوتاه بفرستید و دوباره روی دکمه «🔍 پیدا کردن آیدی عددی» کلیک کنید."
            ),
        }

    # Prefer the most recent private chat; otherwise fall back to the newest chat
    selected = next((c for c in chats if c["type"] == "private"), chats[0])
    return {
        "ok": True,
        "bot_username": bot_username,
        "selected_chat_id": selected["id"],
        "selected_chat": selected,
        "chats": chats,
    }


def telegram_test_connection(bot_token: str, chat_id: str, proxy_url: str) -> dict[str, Any]:
    token = _sanitize_env_value(bot_token)
    cid = _sanitize_env_value(chat_id)
    proxy = _sanitize_env_value(proxy_url)

    if _is_placeholder(token) or ":" not in token:
        return {"ok": False, "error": "توکن ربات (TELEGRAM_BOT_TOKEN) معتبر نیست."}
    if _is_placeholder(cid) or not re.fullmatch(r"-?\d+", cid):
        return {
            "ok": False,
            "error": "آیدی عددی تلگرام (TELEGRAM_CHAT_ID) خالی یا نامعتبر است. ابتدا روی «🔍 پیدا کردن آیدی عددی» کلیک کنید.",
        }

    base_url = f"https://api.telegram.org/bot{token}"
    t0 = time.perf_counter()
    try:
        with _build_http_client(proxy, timeout=15.0) as client:
            me_resp = client.get(f"{base_url}/getMe")
            if me_resp.status_code == 401:
                return {"ok": False, "error": "توکن ربات نامعتبر است (خطای 401)."}
            if me_resp.status_code != 200:
                return {"ok": False, "error": f"خطا در getMe (HTTP {me_resp.status_code})."}
            me_json = me_resp.json()
            bot_username = (me_json.get("result") or {}).get("username", "")

            now_str = datetime.now().strftime("%H:%M:%S")
            send_resp = client.post(
                f"{base_url}/sendMessage",
                json={
                    "chat_id": cid,
                    "text": (
                        f"✅ تست اتصال پنل کنترل ادوبی کانکت با موفقیت انجام شد.\n"
                        f"🕒 ساعت: {now_str}\n"
                        f"🤖 ربات: @{bot_username}"
                    ),
                },
            )
            latency_ms = int((time.perf_counter() - t0) * 1000)
            if send_resp.status_code != 200:
                desc = ""
                try:
                    desc = str(send_resp.json().get("description") or "")
                except Exception:
                    desc = send_resp.text[:160]
                return {
                    "ok": False,
                    "bot_username": bot_username,
                    "error": (
                        f"ارسال پیام به آیدی {cid} ناموفق بود ({desc}). "
                        f"مطمئن شوید حداقل یک‌بار در تلگرام به @{bot_username} پیام /start داده‌اید."
                    ),
                }
            return {
                "ok": True,
                "bot_username": bot_username,
                "chat_id": cid,
                "latency_ms": latency_ms,
            }
    except Exception as exc:
        return {"ok": False, "error": _format_httpx_error(exc, proxy)}


class MonitorProcessManager:
    """Thread-safe subprocess manager and telemetry aggregator for `python -m src.main`."""

    def __init__(self) -> None:
        self._lock = threading.Lock()
        self._proc: subprocess.Popen[str] | None = None
        self._started_at: float | None = None
        self._last_exit_code: int | None = None
        self._logs: deque[str] = deque(maxlen=250)

        # Log-derived hints (complemented by live `sessions/session_*.jsonl` telemetry)
        self._log_ws_connected: bool = False
        self._log_audio_armed: bool = False
        self._log_telegram_ready: bool = False
        self._log_last_error: str = ""

    def _append_log_unlocked(self, line: str) -> None:
        clean = ANSI_ESCAPE_RE.sub("", line).rstrip("\r\n")
        if not clean:
            return
        self._logs.append(clean)
        low = clean.lower()

        if "telegram connected" in low:
            self._log_telegram_ready = True
        if "websocket client connected" in low or "session active:" in low:
            self._log_ws_connected = True
        elif "websocket client disconnected" in low or "watchdog" in low:
            self._log_ws_connected = False

        if (
            "audio disarmed" in low
            or "auto-disarm" in low
            or "disarming audio" in low
            or "غیرفعال" in clean
        ):
            self._log_audio_armed = False
        elif "audio armed" in low or "armed audio" in low or "auto-armed" in low:
            self._log_audio_armed = True

        if "| error" in low or "traceback" in low or "configuration error" in low:
            self._log_last_error = clean[-240:]

    def _reader_loop(self, proc: subprocess.Popen[str]) -> None:
        assert proc.stdout is not None
        try:
            for raw_line in iter(proc.stdout.readline, ""):
                if not raw_line:
                    break
                with self._lock:
                    self._append_log_unlocked(raw_line)
        except Exception as exc:
            with self._lock:
                self._append_log_unlocked(f"[panel] Log reader stopped: {exc}")
        finally:
            code = proc.poll()
            with self._lock:
                if self._proc is proc:
                    self._last_exit_code = code
                    self._log_ws_connected = False
                    self._log_audio_armed = False
                    self._log_telegram_ready = False
                    self._append_log_unlocked(
                        f"[panel] Monitor process exited (code={code})."
                    )

    def is_running(self) -> bool:
        with self._lock:
            return self._proc is not None and self._proc.poll() is None

    def start(self) -> dict[str, Any]:
        with self._lock:
            if self._proc is not None and self._proc.poll() is None:
                return {"ok": True, "already_running": True, "pid": self._proc.pid}

            if not ENV_PATH.exists():
                return {
                    "ok": False,
                    "error": "فایل .env هنوز ساخته نشده است. ابتدا تنظیمات را پر و ذخیره کنید.",
                }

            env_vals = parse_env_file(ENV_PATH)
            if _is_placeholder(env_vals.get("TELEGRAM_BOT_TOKEN", "")):
                return {
                    "ok": False,
                    "error": "مقدار TELEGRAM_BOT_TOKEN در .env تنظیم نشده است. ابتدا آن را ذخیره کنید.",
                }

            child_env = os.environ.copy()
            child_env["PYTHONUTF8"] = "1"
            child_env["PYTHONIOENCODING"] = "utf-8"
            child_env["PYTHONUNBUFFERED"] = "1"

            self._log_ws_connected = False
            self._log_audio_armed = False
            self._log_telegram_ready = False
            self._log_last_error = ""
            self._last_exit_code = None

            cmd = [sys.executable, "-u", "-m", "src.main"]
            try:
                proc = subprocess.Popen(
                    cmd,
                    cwd=str(PROJECT_ROOT),
                    env=child_env,
                    stdout=subprocess.PIPE,
                    stderr=subprocess.STDOUT,
                    text=True,
                    encoding="utf-8",
                    errors="replace",
                    bufsize=1,
                )
            except Exception as exc:
                self._log_last_error = str(exc)
                return {"ok": False, "error": f"خطا در اجرای src.main: {exc}"}

            self._proc = proc
            self._started_at = time.time()
            self._append_log_unlocked(
                f"[panel] Started monitor (PID {proc.pid}): {' '.join(cmd)}"
            )
            reader = threading.Thread(
                target=self._reader_loop, args=(proc,), daemon=True, name="ac-log-reader"
            )
            reader.start()
            return {"ok": True, "pid": proc.pid}

    def stop(self) -> dict[str, Any]:
        with self._lock:
            proc = self._proc
            if proc is None or proc.poll() is not None:
                self._proc = None
                self._log_ws_connected = False
                self._log_audio_armed = False
                self._log_telegram_ready = False
                return {"ok": True, "already_stopped": True}

        try:
            proc.terminate()
            try:
                proc.wait(timeout=4.0)
            except subprocess.TimeoutExpired:
                proc.kill()
                proc.wait(timeout=2.0)
        except Exception as exc:
            return {"ok": False, "error": f"خطا در توقف سرور: {exc}"}

        with self._lock:
            self._last_exit_code = proc.poll()
            self._proc = None
            self._started_at = None
            self._log_ws_connected = False
            self._log_audio_armed = False
            self._log_telegram_ready = False
            self._append_log_unlocked("[panel] Monitor stopped by user.")
        return {"ok": True}

    def restart(self) -> dict[str, Any]:
        stop_res = self.stop()
        if not stop_res.get("ok"):
            return stop_res
        time.sleep(0.35)
        return self.start()

    def clear_logs(self) -> None:
        with self._lock:
            self._logs.clear()

    def _read_session_telemetry(
        self, running: bool, started_at: float | None
    ) -> dict[str, Any]:
        stats: dict[str, Any] = {
            "session_file": None,
            "is_current_session": False,
            "room_title": "",
            "hosts_count": 0,
            "audio_chunks": 0,
            "gemini_tokens": 0,
            "alerts_sent": 0,
            "recent_alerts": [],
            "last_activity_age_sec": None,
        }
        if not SESSIONS_DIR.exists():
            return stats

        candidates = sorted(
            SESSIONS_DIR.glob("session_*.jsonl"),
            key=lambda p: p.stat().st_mtime,
            reverse=True,
        )
        if not candidates:
            return stats

        latest = candidates[0]
        mtime = latest.stat().st_mtime
        is_current = bool(running and started_at is not None and mtime >= started_at - 2.0)

        stats["session_file"] = latest.name
        stats["is_current_session"] = is_current
        if running and not is_current:
            # Running freshly, no session log written yet for this run
            return stats

        recent_alerts: deque[dict[str, str]] = deque(maxlen=12)
        last_event_dt: datetime | None = None

        try:
            with latest.open("r", encoding="utf-8", errors="replace") as fh:
                for line in fh:
                    line = line.strip()
                    if not line:
                        continue
                    try:
                        rec = json.loads(line)
                    except Exception:
                        continue
                    if not isinstance(rec, dict):
                        continue

                    logged_at = str(rec.get("logged_at") or "")
                    if logged_at:
                        try:
                            last_event_dt = datetime.fromisoformat(logged_at)
                        except ValueError:
                            pass

                    kind = rec.get("kind")
                    if kind == "audio_analysis":
                        stats["audio_chunks"] += 1
                        stats["gemini_tokens"] += int(rec.get("tokens") or 0)
                    elif kind == "alert_decision" and rec.get("should_send") is True:
                        stats["alerts_sent"] += 1
                        recent_alerts.append(
                            {
                                "logged_at": logged_at,
                                "severity": str(rec.get("severity") or "INFO"),
                                "category": str(rec.get("category") or ""),
                                "title": str(rec.get("title") or ""),
                                "evidence": str(rec.get("evidence") or ""),
                            }
                        )
                    elif kind == "event":
                        ev_type = rec.get("type")
                        payload = rec.get("payload") or {}
                        if ev_type == "session_hello" and isinstance(payload, dict):
                            stats["room_title"] = str(payload.get("room_title") or "")
                        elif ev_type == "roster_snapshot" and isinstance(payload, dict):
                            hosts = payload.get("hosts") or []
                            if isinstance(hosts, list):
                                stats["hosts_count"] = len(hosts)
        except Exception:
            pass

        if last_event_dt is not None:
            stats["last_activity_age_sec"] = max(
                0.0, round((datetime.now() - last_event_dt).total_seconds(), 1)
            )
        stats["recent_alerts"] = list(reversed(recent_alerts))
        return stats

    def snapshot(self) -> dict[str, Any]:
        with self._lock:
            running = self._proc is not None and self._proc.poll() is None
            pid = self._proc.pid if running and self._proc is not None else None
            started_at = self._started_at if running else None
            exit_code = self._last_exit_code
            log_ws = self._log_ws_connected if running else False
            log_audio_armed = self._log_audio_armed if running else False
            log_tg = self._log_telegram_ready if running else False
            last_error = self._log_last_error
            logs = list(self._logs)[-120:]

        telemetry = self._read_session_telemetry(running, started_at)
        recent_hb = (
            running
            and telemetry["is_current_session"]
            and telemetry["last_activity_age_sec"] is not None
            and telemetry["last_activity_age_sec"] <= 30.0
        )
        ws_connected = bool(running and (log_ws or recent_hb))

        uptime_sec = int(time.time() - started_at) if (running and started_at) else 0
        return {
            "running": running,
            "pid": pid,
            "uptime_sec": uptime_sec,
            "exit_code": exit_code,
            "ws_connected": ws_connected,
            "telegram_ready": log_tg,
            "audio_armed": log_audio_armed,
            "last_error": last_error,
            "telemetry": telemetry,
            "logs": logs,
        }


MANAGER = MonitorProcessManager()
atexit.register(MANAGER.stop)


class ControlPanelHandler(BaseHTTPRequestHandler):
    server_version = "ACMonitorPanel/0.3.3"

    def log_message(self, format: str, *args: Any) -> None:
        # Suppress noisy per-poll HTTP access logs in terminal
        return

    def _is_local_request(self) -> bool:
        host = (self.headers.get("Host") or "").split(":")[0].strip().lower()
        if host not in ("127.0.0.1", "localhost"):
            return False
        origin = self.headers.get("Origin")
        if origin:
            parsed = urlparse(origin)
            if (parsed.hostname or "").lower() not in ("127.0.0.1", "localhost"):
                return False
        return True

    def _send_json(self, status: int, data: dict[str, Any]) -> None:
        raw = json.dumps(data, ensure_ascii=False).encode("utf-8")
        self.send_response(status)
        self.send_header("Content-Type", "application/json; charset=utf-8")
        self.send_header("Content-Length", str(len(raw)))
        self.send_header("Cache-Control", "no-store")
        self.end_headers()
        self.wfile.write(raw)

    def _read_json_body(self) -> dict[str, Any] | None:
        length_str = self.headers.get("Content-Length") or "0"
        try:
            length = int(length_str)
        except ValueError:
            self._send_json(HTTPStatus.BAD_REQUEST, {"ok": False, "error": "Invalid Content-Length"})
            return None
        if length > MAX_REQUEST_BODY_BYTES:
            self._send_json(HTTPStatus.REQUEST_ENTITY_TOO_LARGE, {"ok": False, "error": "Payload too large"})
            return None
        if length <= 0:
            return {}
        raw = self.rfile.read(length)
        try:
            obj = json.loads(raw.decode("utf-8"))
            if not isinstance(obj, dict):
                raise ValueError("JSON object expected")
            return obj
        except Exception:
            self._send_json(HTTPStatus.BAD_REQUEST, {"ok": False, "error": "Invalid JSON body"})
            return None

    def do_GET(self) -> None:
        if not self._is_local_request():
            self._send_json(HTTPStatus.FORBIDDEN, {"ok": False, "error": "Localhost access only"})
            return

        path = urlparse(self.path).path
        if path in ("/", "/index.html"):
            if not PANEL_UI_PATH.exists():
                self._send_json(
                    HTTPStatus.INTERNAL_SERVER_ERROR,
                    {"ok": False, "error": f"Missing UI file: {PANEL_UI_PATH}"},
                )
                return
            html_bytes = PANEL_UI_PATH.read_bytes()
            self.send_response(HTTPStatus.OK)
            self.send_header("Content-Type", "text/html; charset=utf-8")
            self.send_header("Content-Length", str(len(html_bytes)))
            self.send_header("Cache-Control", "no-store")
            self.end_headers()
            self.wfile.write(html_bytes)
            return

        if path == "/api/config":
            self._send_json(HTTPStatus.OK, {"ok": True, **load_config_payload()})
            return

        if path == "/api/status":
            self._send_json(HTTPStatus.OK, {"ok": True, **MANAGER.snapshot()})
            return

        self._send_json(HTTPStatus.NOT_FOUND, {"ok": False, "error": "Not found"})

    def do_POST(self) -> None:
        if not self._is_local_request():
            self._send_json(HTTPStatus.FORBIDDEN, {"ok": False, "error": "Localhost access only"})
            return

        path = urlparse(self.path).path
        body = self._read_json_body()
        if body is None:
            return

        if path == "/api/config":
            values = body.get("values") if isinstance(body.get("values"), dict) else body
            try:
                save_env_values(values)
                self._send_json(
                    HTTPStatus.OK,
                    {
                        "ok": True,
                        "running": MANAGER.is_running(),
                        **load_config_payload(),
                    },
                )
            except Exception as exc:
                self._send_json(
                    HTTPStatus.INTERNAL_SERVER_ERROR,
                    {"ok": False, "error": f"خطا در ذخیره .env: {exc}"},
                )
            return

        if path == "/api/telegram/find-chat-id":
            res = telegram_find_chat_id(
                bot_token=str(body.get("bot_token") or ""),
                proxy_url=str(body.get("proxy_url") or ""),
                monitor_running=MANAGER.is_running(),
            )
            self._send_json(HTTPStatus.OK, res)
            return

        if path == "/api/telegram/test":
            res = telegram_test_connection(
                bot_token=str(body.get("bot_token") or ""),
                chat_id=str(body.get("chat_id") or ""),
                proxy_url=str(body.get("proxy_url") or ""),
            )
            self._send_json(HTTPStatus.OK, res)
            return

        if path == "/api/monitor/start":
            self._send_json(HTTPStatus.OK, MANAGER.start())
            return

        if path == "/api/monitor/stop":
            self._send_json(HTTPStatus.OK, MANAGER.stop())
            return

        if path == "/api/monitor/restart":
            self._send_json(HTTPStatus.OK, MANAGER.restart())
            return

        if path == "/api/monitor/clear-logs":
            MANAGER.clear_logs()
            self._send_json(HTTPStatus.OK, {"ok": True})
            return

        self._send_json(HTTPStatus.NOT_FOUND, {"ok": False, "error": "Not found"})


def _open_url_cross_platform(url: str) -> None:
    try:
        termux_opener = shutil.which("termux-open-url")
        if termux_opener:
            subprocess.Popen(
                [termux_opener, url],
                stdout=subprocess.DEVNULL,
                stderr=subprocess.DEVNULL,
            )
            return
        webbrowser.open(url)
    except Exception:
        pass


def main() -> None:
    parser = argparse.ArgumentParser(
        description="Adobe Connect Attendance Monitor — Localhost Control Panel"
    )
    parser.add_argument(
        "--port",
        type=int,
        default=int(os.environ.get("CONTROL_PANEL_PORT", "8766")),
        help="Localhost HTTP port (default: 8766)",
    )
    parser.add_argument(
        "--open-browser",
        action="store_true",
        help="Automatically open the control panel URL in the browser",
    )
    parser.add_argument(
        "--autostart",
        action="store_true",
        help="Automatically start src.main as soon as the panel boots",
    )
    args = parser.parse_args()

    host = "127.0.0.1"
    url = f"http://{host}:{args.port}"

    try:
        httpd = ThreadingHTTPServer((host, args.port), ControlPanelHandler)
    except OSError as exc:
        print(f"[Control Panel] Could not bind to {url}: {exc}", file=sys.stderr)
        print("Maybe another instance of the Control Panel is already running.", file=sys.stderr)
        sys.exit(1)

    def _handle_signal(_signum: int, _frame: Any) -> None:
        print("\n[Control Panel] Shutting down...")
        MANAGER.stop()
        threading.Thread(target=httpd.shutdown, daemon=True).start()

    signal.signal(signal.SIGINT, _handle_signal)
    if hasattr(signal, "SIGTERM"):
        signal.signal(signal.SIGTERM, _handle_signal)

    print("============================================================")
    print(f"  Adobe Connect Monitor — Control Panel")
    print(f"  Local URL (localhost only): {url}")
    print(f"  Press Ctrl+C to stop both the panel and the monitor.")
    print("============================================================")

    if args.autostart:
        res = MANAGER.start()
        if not res.get("ok"):
            print(f"[Control Panel] Autostart skipped: {res.get('error')}")

    if args.open_browser:
        threading.Timer(0.6, _open_url_cross_platform, args=(url,)).start()

    try:
        httpd.serve_forever()
    finally:
        MANAGER.stop()
        httpd.server_close()


if __name__ == "__main__":
    main()
