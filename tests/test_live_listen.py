"""
Offline unit tests for On-Demand Live Audio Listen (`🎧 شنیدن صدای کلاس`):
- `/listen` command (default, custom, clamped, Persian digits) & inline button callback
- Disconnected browser error handling
- Single-flight duplicate capture guard
- `live_clip_audio` bypassing Gemini completely (0 Gemini API calls, 0 tokens) while disarmed
- Valid WAV delivery via Telegram `sendAudio` with Persian caption
- `live_clip_error` forwarding from browser to Telegram
"""

from __future__ import annotations

import asyncio
import base64
import io
import json
import wave
from pathlib import Path
from typing import Any

import httpx

from src.audio_analyzer import GeminiAudioAnalyzer
from src.config import MonitorConfig
from src.detector import AttendanceDetector
from src.server import MonitorServer
from src.state_machine import AlertStateMachine
from src.telegram_bot import TelegramBot


def make_test_wav(duration_sec: float = 1.0, sample_rate: int = 16000) -> bytes:
    buf = io.BytesIO()
    n_frames = int(duration_sec * sample_rate)
    with wave.open(buf, "wb") as wf:
        wf.setnchannels(1)
        wf.setsampwidth(2)
        wf.setframerate(sample_rate)
        wf.writeframes(b"\x10\x00" * n_frames)
    return buf.getvalue()


class FakeWebSocket:
    def __init__(self) -> None:
        self.sent: list[dict[str, Any]] = []

    async def send(self, payload: str) -> None:
        self.sent.append(json.loads(payload))


def make_stack(tmp_path: Path) -> tuple[MonitorServer, TelegramBot, GeminiAudioAnalyzer, list[dict[str, Any]], list[int]]:
    tg_requests: list[dict[str, Any]] = []
    gemini_calls: list[int] = []

    def tg_handler(req: httpx.Request) -> httpx.Response:
        endpoint = req.url.path.rsplit("/", 1)[-1]
        content_type = req.headers.get("content-type", "")
        parsed_json = None
        if "application/json" in content_type:
            parsed_json = json.loads(req.content.decode("utf-8"))
        tg_requests.append(
            {
                "endpoint": endpoint,
                "json": parsed_json,
                "raw": req.content,
            }
        )
        return httpx.Response(200, json={"ok": True, "result": {"message_id": 1}})

    def gemini_handler(_req: httpx.Request) -> httpx.Response:
        gemini_calls.append(1)
        return httpx.Response(500, json={"error": "Gemini must never be called for live listen"})

    cfg = MonitorConfig(
        telegram_bot_token="test:token",
        telegram_chat_id="12345",
        gemini_api_key="test-gemini-key",
        sessions_dir=tmp_path,
    )
    sm = AlertStateMachine()
    detector = AttendanceDetector(cfg)
    analyzer = GeminiAudioAnalyzer(cfg, client=httpx.AsyncClient(transport=httpx.MockTransport(gemini_handler)))
    bot = TelegramBot(
        config=cfg,
        state_machine=sm,
        hosts_count_fn=lambda: 1,
        audio_stats_fn=analyzer.stats,
        get_clip_fn=analyzer.ring_buffer.get_clip_for_telegram,
    )
    bot._client = httpx.AsyncClient(transport=httpx.MockTransport(tg_handler))

    server = MonitorServer(
        config=cfg,
        detector=detector,
        state_machine=sm,
        telegram=bot,
        audio_analyzer=analyzer,
    )
    bot.set_live_clip_callback(server.request_live_clip)
    return server, bot, analyzer, tg_requests, gemini_calls


def test_status_menu_includes_live_listen_button_and_disconnected_errors(tmp_path: Path) -> None:
    async def _run() -> None:
        server, bot, analyzer, tg_reqs, gemini_calls = make_stack(tmp_path)

        # /status menu includes the live listen inline button
        await bot._handle_command("/status")
        assert len(tg_reqs) == 1
        assert tg_reqs[0]["endpoint"] == "sendMessage"
        kb_rows = tg_reqs[0]["json"]["reply_markup"]["inline_keyboard"]
        assert any(
            btn == {"text": "🎧 شنیدن صدای کلاس (۱۰ ثانیه)", "callback_data": "cb:listen_live"}
            for row in kb_rows
            for btn in row
        )

        # /listen with no browser connected returns clear Persian error
        await bot._handle_command("/listen")
        assert tg_reqs[-1]["endpoint"] == "sendMessage"
        assert "مرورگر به سرور متصل نیست" in tg_reqs[-1]["json"]["text"]

        # Inline button callback with no browser connected answers callback & notifies user
        await bot._handle_callback({"id": "cb-1", "data": "cb:listen_live"})
        endpoints = [r["endpoint"] for r in tg_reqs[-2:]]
        assert endpoints == ["sendMessage", "answerCallbackQuery"]
        assert "مرورگر به سرور متصل نیست" in tg_reqs[-2]["json"]["text"]
        assert "مرورگر به سرور متصل نیست" in tg_reqs[-1]["json"]["text"]

        assert len(gemini_calls) == 0
        await bot.close()
        await analyzer.close()

    asyncio.run(_run())


def test_listen_command_duration_clamping_and_button_triggers_ws_command(tmp_path: Path) -> None:
    async def _run() -> None:
        server, bot, analyzer, tg_reqs, _ = make_stack(tmp_path)
        fake_ws = FakeWebSocket()
        server._clients.add(fake_ws)  # type: ignore[arg-type]
        server._last_active_client = fake_ws  # type: ignore[assignment]

        # Test clamping above max (99 -> 20)
        await bot._handle_command("/listen 99")
        assert len(fake_ws.sent) == 1
        cmd = fake_ws.sent[0]
        assert cmd["type"] == "capture_live_clip"
        assert cmd["duration_sec"] == 20
        assert "۲۰" in tg_reqs[-1]["json"]["text"] or "20" in tg_reqs[-1]["json"]["text"]

        # Duplicate overlapping request is blocked while first is active
        await bot._handle_command("/listen 10")
        assert len(fake_ws.sent) == 1
        assert "در حال انجام است" in tg_reqs[-1]["json"]["text"]

        # Clear active request, then test Persian digits (/listen ۱۲ -> 12)
        server._clear_active_live_request(cancel_timeout=True)
        await bot._handle_command("/listen ۱۲")
        assert len(fake_ws.sent) == 2
        assert fake_ws.sent[1]["duration_sec"] == 12

        # Clear active request, then test clamping below min (/listen 1 -> 5)
        server._clear_active_live_request(cancel_timeout=True)
        await bot._handle_command("/listen 1")
        assert len(fake_ws.sent) == 3
        assert fake_ws.sent[2]["duration_sec"] == 5

        # Clear active request, then test inline button (default 10s)
        server._clear_active_live_request(cancel_timeout=True)
        await bot._handle_callback({"id": "cb-2", "data": "cb:listen_live"})
        assert len(fake_ws.sent) == 4
        assert fake_ws.sent[3]["duration_sec"] == 10

        server._clear_active_live_request(cancel_timeout=True)
        await bot.close()
        await analyzer.close()

    asyncio.run(_run())


def test_live_clip_audio_bypasses_gemini_while_disarmed_and_delivers_wav(tmp_path: Path) -> None:
    async def _run() -> None:
        server, bot, analyzer, tg_reqs, gemini_calls = make_stack(tmp_path)
        assert server.state_machine.audio_armed is False

        fake_ws = FakeWebSocket()
        server._clients.add(fake_ws)  # type: ignore[arg-type]
        server._last_active_client = fake_ws  # type: ignore[assignment]

        ok, msg = await server.request_live_clip(10)
        assert ok is True
        assert "10" in msg
        req_id = fake_ws.sent[0]["request_id"]

        wav_bytes = make_test_wav(duration_sec=1.5)
        delivered = await server.handle_live_clip_audio(
            {
                "request_id": req_id,
                "mime_type": "audio/wav",
                "sample_rate": 16000,
                "duration_sec": 10.0,
                "peak_rms": 0.084,
                "data_b64": base64.b64encode(wav_bytes).decode("ascii"),
            }
        )
        assert delivered is True

        # Strictly 0 Gemini API calls and 0 tokens consumed
        assert len(gemini_calls) == 0
        assert analyzer.stats()["chunks_analyzed"] == 0
        assert analyzer.stats()["total_tokens"] == 0

        # Telegram sendAudio called with valid WAV bytes and Persian metadata caption
        assert len(tg_reqs) == 1
        assert tg_reqs[0]["endpoint"] == "sendAudio"
        raw_body = tg_reqs[0]["raw"]
        assert b"RIFF" in raw_body and b"WAVE" in raw_body
        assert "10.0".encode("utf-8") in raw_body
        assert "0.084".encode("utf-8") in raw_body

        # Active request lock is released so next capture succeeds
        ok2, _ = await server.request_live_clip(8)
        assert ok2 is True

        server._clear_active_live_request(cancel_timeout=True)
        await bot.close()
        await analyzer.close()

    asyncio.run(_run())


def test_live_clip_error_releases_lock_and_notifies_telegram(tmp_path: Path) -> None:
    async def _run() -> None:
        server, bot, analyzer, tg_reqs, gemini_calls = make_stack(tmp_path)
        fake_ws = FakeWebSocket()
        server._clients.add(fake_ws)  # type: ignore[arg-type]
        server._last_active_client = fake_ws  # type: ignore[assignment]

        ok, _ = await server.request_live_clip(10)
        assert ok is True
        req_id = fake_ws.sent[0]["request_id"]

        await server.handle_live_clip_error(
            {
                "request_id": req_id,
                "code": "audio_locked",
                "message": "⚠️ قفل صدای مرورگر بسته است؛ یک‌بار دکمه «🔓 باز کردن قفل صدا» را در صفحه کلاس بزنید.",
            }
        )

        assert server._active_live_request is None
        assert len(gemini_calls) == 0
        assert tg_reqs[-1]["endpoint"] == "sendMessage"
        assert "قفل صدای مرورگر بسته است" in tg_reqs[-1]["json"]["text"]

        await bot.close()
        await analyzer.close()

    asyncio.run(_run())
