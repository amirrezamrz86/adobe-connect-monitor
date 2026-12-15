"""Typed runtime configuration loaded from .env (Phase 2 + Phase 3, stdlib dataclasses)."""

from __future__ import annotations

import os
from dataclasses import dataclass, field
from pathlib import Path

from dotenv import load_dotenv


def normalize_proxy_url(raw_proxy: str | None) -> str | None:
    if not raw_proxy or not raw_proxy.strip():
        return None
    proxy = raw_proxy.strip()
    if proxy.lower().startswith("socks5h://"):
        proxy = "socks5://" + proxy[len("socks5h://") :]
    return proxy


def parse_csv_list(raw: str | None) -> list[str]:
    if not raw:
        return []
    return [item.strip() for item in raw.split(",") if item.strip()]


def parse_bool(raw: str | None, default: bool) -> bool:
    if raw is None or not raw.strip():
        return default
    return raw.strip().lower() in {"1", "true", "yes", "on"}


@dataclass
class MonitorConfig:
    telegram_bot_token: str
    telegram_chat_id: str
    proxy_url: str | None = None

    target_names_fa: list[str] = field(default_factory=list)
    target_names_finglish: list[str] = field(default_factory=list)
    neighbor_names_fa: list[str] = field(default_factory=list)
    extra_professor_names: list[str] = field(default_factory=list)

    ws_host: str = "127.0.0.1"
    ws_port: int = 8765

    burst_window_sec: float = 12.0
    burst_threshold: int = 4
    cooldown_sec: float = 180.0
    watchdog_timeout_sec: float = 25.0

    lms_domains: list[str] = field(
        default_factory=lambda: ["um.ac.ir", "forms.gle", "docs.google.com", "porsline.ir"]
    )
    sessions_dir: Path = field(default_factory=lambda: Path("sessions"))

    # Phase 3: Strategy C Ultra-Frugal Gemini Audio
    gemini_api_key: str = ""
    gemini_audio_model: str = "gemini-3.5-flash-lite"
    gemini_audio_fallback_model: str = "gemini-3.1-flash-lite"
    audio_arm_timeout_minutes: float = 20.0
    auto_arm_on_weak_signal: bool = True
    auto_arm_duration_sec: float = 120.0
    auto_arm_cooldown_sec: float = 300.0
    audio_ring_buffer_sec: float = 15.0
    audio_request_timeout_sec: float = 12.0

    def __post_init__(self) -> None:
        if not isinstance(self.sessions_dir, Path):
            self.sessions_dir = Path(self.sessions_dir)

    @classmethod
    def from_env(cls, env_path: str | Path | None = None) -> "MonitorConfig":
        load_dotenv(dotenv_path=env_path)

        token = (os.getenv("TELEGRAM_BOT_TOKEN") or "").strip()
        chat_id = (os.getenv("TELEGRAM_CHAT_ID") or "").strip()
        if not token or "your_telegram_bot_token" in token:
            raise ValueError("TELEGRAM_BOT_TOKEN is missing or still set to placeholder in .env")
        if not chat_id or "your_numeric_telegram_chat_id" in chat_id:
            raise ValueError("TELEGRAM_CHAT_ID is missing or still set to placeholder in .env")

        raw_key = (os.getenv("GEMINI_API_KEY") or "").strip()
        gemini_key = "" if "your_gemini_api_key" in raw_key else raw_key

        primary_model = (
            os.getenv("GEMINI_AUDIO_MODEL")
            or os.getenv("GEMINI_MODEL")
            or "gemini-3.5-flash-lite"
        ).strip()
        fallback_model = (os.getenv("GEMINI_AUDIO_FALLBACK_MODEL") or "gemini-3.1-flash-lite").strip()

        raw_lms = parse_csv_list(os.getenv("LMS_DOMAINS"))
        return cls(
            telegram_bot_token=token,
            telegram_chat_id=chat_id,
            proxy_url=normalize_proxy_url(os.getenv("PROXY_URL")),
            target_names_fa=parse_csv_list(os.getenv("TARGET_NAME_FA")),
            target_names_finglish=parse_csv_list(os.getenv("TARGET_NAME_FINGLISH")),
            neighbor_names_fa=parse_csv_list(os.getenv("NEIGHBOR_NAMES_FA")),
            extra_professor_names=parse_csv_list(os.getenv("EXTRA_PROFESSOR_NAMES")),
            ws_host=(os.getenv("WS_HOST") or "127.0.0.1").strip(),
            ws_port=int(os.getenv("WS_PORT") or "8765"),
            burst_window_sec=float(os.getenv("BURST_WINDOW_SEC") or "12"),
            burst_threshold=int(os.getenv("BURST_THRESHOLD") or "4"),
            cooldown_sec=float(os.getenv("COOLDOWN_SEC") or "180"),
            watchdog_timeout_sec=float(os.getenv("WATCHDOG_TIMEOUT_SEC") or "25"),
            lms_domains=raw_lms or ["um.ac.ir", "forms.gle", "docs.google.com", "porsline.ir"],
            sessions_dir=Path((os.getenv("SESSIONS_DIR") or "sessions").strip()),
            gemini_api_key=gemini_key,
            gemini_audio_model=primary_model,
            gemini_audio_fallback_model=fallback_model,
            audio_arm_timeout_minutes=float(os.getenv("AUDIO_ARM_TIMEOUT_MINUTES") or "20"),
            auto_arm_on_weak_signal=parse_bool(os.getenv("AUTO_ARM_ON_WEAK_SIGNAL"), True),
            auto_arm_duration_sec=float(os.getenv("AUTO_ARM_DURATION_SEC") or "120"),
            auto_arm_cooldown_sec=float(os.getenv("AUTO_ARM_COOLDOWN_SEC") or "300"),
            audio_ring_buffer_sec=float(os.getenv("AUDIO_RING_BUFFER_SEC") or "15"),
            audio_request_timeout_sec=float(os.getenv("AUDIO_REQUEST_TIMEOUT_SEC") or "12"),
        )
