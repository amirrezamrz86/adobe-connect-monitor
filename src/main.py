"""
Phase 3 Entrypoint: Runs the localhost WebSocket server, Strategy C Gemini Audio
Analyzer, Telegram Bot poller, and Dead-Man's-Switch / Auto-Disarm watchdog.
"""

from __future__ import annotations

import asyncio
import logging
import sys

# Ensure Windows PowerShell stdout/stderr render Persian UTF-8 and emojis cleanly
if hasattr(sys.stdout, "reconfigure"):
    sys.stdout.reconfigure(encoding="utf-8", errors="replace")
if hasattr(sys.stderr, "reconfigure"):
    sys.stderr.reconfigure(encoding="utf-8", errors="replace")

from src.audio_analyzer import GeminiAudioAnalyzer
from src.config import MonitorConfig
from src.detector import AttendanceDetector
from src.normalizer import HAS_RAPIDFUZZ
from src.server import MonitorServer
from src.state_machine import AlertStateMachine
from src.telegram_bot import TelegramBot


def configure_logging() -> None:
    logging.basicConfig(
        level=logging.INFO,
        format="%(asctime)s | %(levelname)-7s | %(name)s | %(message)s",
        datefmt="%H:%M:%S",
        handlers=[logging.StreamHandler(sys.stdout)],
    )
    logging.getLogger("httpx").setLevel(logging.WARNING)
    logging.getLogger("httpcore").setLevel(logging.WARNING)


async def run_app() -> int:
    configure_logging()
    logger = logging.getLogger("ac_monitor.main")

    try:
        config = MonitorConfig.from_env()
    except Exception as exc:
        logger.error("Configuration error: %s", exc)
        return 1

    logger.info("Adobe Connect Monitor (Phase 3 — 0-Token DOM/Chat + Strategy C Armed Audio)")
    logger.info(
        "Python %s | Fuzzy Engine: %s | Proxy: %s",
        sys.version.split()[0],
        "rapidfuzz" if HAS_RAPIDFUZZ else "difflib (Termux fallback)",
        config.proxy_url or "DIRECT",
    )
    logger.info(
        "DOM Thresholds: burst=%d in %ss | cooldown=%ss | watchdog=%ss",
        config.burst_threshold,
        config.burst_window_sec,
        config.cooldown_sec,
        config.watchdog_timeout_sec,
    )
    logger.info(
        "Audio Strategy C: primary=%s | fallback=%s | arm_timeout=%sm | auto_arm=%s | api_key=%s",
        config.gemini_audio_model,
        config.gemini_audio_fallback_model,
        config.audio_arm_timeout_minutes,
        config.auto_arm_on_weak_signal,
        "SET" if config.gemini_api_key else "MISSING (audio disabled)",
    )

    detector = AttendanceDetector(config)
    state_machine = AlertStateMachine(
        cooldown_sec=config.cooldown_sec,
        watchdog_timeout_sec=config.watchdog_timeout_sec,
        audio_arm_timeout_minutes=config.audio_arm_timeout_minutes,
        auto_arm_on_weak_signal=config.auto_arm_on_weak_signal,
        auto_arm_duration_sec=config.auto_arm_duration_sec,
        auto_arm_cooldown_sec=config.auto_arm_cooldown_sec,
    )
    audio_analyzer = GeminiAudioAnalyzer(config)
    await audio_analyzer.start()

    telegram = TelegramBot(
        config=config,
        state_machine=state_machine,
        hosts_count_fn=lambda: len(detector.known_hosts),
        audio_stats_fn=audio_analyzer.stats,
        get_clip_fn=audio_analyzer.ring_buffer.get_clip_for_telegram,
    )
    server = MonitorServer(
        config=config,
        detector=detector,
        state_machine=state_machine,
        telegram=telegram,
        audio_analyzer=audio_analyzer,
    )
    telegram.set_state_change_callback(server.broadcast_status)
    telegram.set_live_clip_callback(server.request_live_clip)

    tg_ok = await telegram.start()
    if not tg_ok:
        logger.warning(
            "Telegram did not connect at startup. Check PROXY_URL / v2ray — alerts will retry when events fire."
        )

    stop_event = asyncio.Event()
    tasks = [
        asyncio.create_task(server.run(stop_event), name="ws_server"),
        asyncio.create_task(server.watchdog_loop(stop_event), name="watchdog"),
        asyncio.create_task(telegram.poll_loop(), name="telegram_poller"),
    ]

    try:
        await asyncio.gather(*tasks)
    except (KeyboardInterrupt, asyncio.CancelledError):
        logger.info("Shutting down cleanly...")
    finally:
        stop_event.set()
        for task in tasks:
            task.cancel()
        await asyncio.gather(*tasks, return_exceptions=True)
        await telegram.close()
        await audio_analyzer.close()

    return 0


def main() -> None:
    try:
        raise SystemExit(asyncio.run(run_app()))
    except KeyboardInterrupt:
        print("\nMonitor stopped.")
        raise SystemExit(0)


if __name__ == "__main__":
    main()
