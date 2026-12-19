"""
Localhost WebSocket server (ws://127.0.0.1:8765) receiving read-only DOM events,
Strategy C armed audio chunks, and on-demand live audio clips (0 Gemini tokens)
from userscript/ac_monitor.user.js.
Pure-Python stdlib validation (zero Pydantic dependency).
"""

from __future__ import annotations

import asyncio
import base64
import json
import logging
import uuid
from datetime import datetime
from pathlib import Path
from typing import Any

from websockets.asyncio.server import ServerConnection, serve
from websockets.exceptions import ConnectionClosed

from src.audio_analyzer import GeminiAudioAnalyzer
from src.config import MonitorConfig
from src.detector import AlertCandidate, AttendanceDetector, ClientEvent
from src.state_machine import AlertStateMachine
from src.telegram_bot import TelegramBot

logger = logging.getLogger("ac_monitor.server")

MIN_LIVE_CLIP_SEC = 5
MAX_LIVE_CLIP_SEC = 20
LIVE_CLIP_TIMEOUT_BUFFER_SEC = 10.0


class MonitorServer:
    def __init__(
        self,
        config: MonitorConfig,
        detector: AttendanceDetector,
        state_machine: AlertStateMachine,
        telegram: TelegramBot,
        audio_analyzer: GeminiAudioAnalyzer,
    ) -> None:
        self.config = config
        self.detector = detector
        self.state_machine = state_machine
        self.telegram = telegram
        self.audio_analyzer = audio_analyzer

        self._clients: set[ServerConnection] = set()
        self._last_active_client: ServerConnection | None = None
        self._audio_sem = asyncio.Semaphore(2)
        self._bg_tasks: set[asyncio.Task[Any]] = set()
        self._live_clip_lock = asyncio.Lock()
        self._active_live_request: dict[str, Any] | None = None

        self.config.sessions_dir.mkdir(parents=True, exist_ok=True)
        stamp = datetime.now().strftime("%Y-%m-%d_%H%M%S")
        self.session_log_path: Path = self.config.sessions_dir / f"session_{stamp}.jsonl"

    def _log_jsonl(self, record: dict[str, Any]) -> None:
        line = json.dumps(
            {"logged_at": datetime.now().isoformat(timespec="seconds"), **record},
            ensure_ascii=False,
        )
        with self.session_log_path.open("a", encoding="utf-8") as fh:
            fh.write(line + "\n")

    def _save_dom_dump(self, payload: dict[str, Any]) -> Path:
        stamp = datetime.now().strftime("%Y-%m-%d_%H%M%S")
        dump_path = self.config.sessions_dir / f"dom_dump_{stamp}.json"
        dump_path.write_text(json.dumps(payload, ensure_ascii=False, indent=2), encoding="utf-8")
        return dump_path

    def _spawn_bg_task(self, coro: Any) -> asyncio.Task[Any]:
        task = asyncio.create_task(coro)
        self._bg_tasks.add(task)
        task.add_done_callback(self._bg_tasks.discard)
        return task

    def _build_status_payload(self) -> str:
        stats = self.audio_analyzer.stats()
        return json.dumps(
            {
                "type": "server_status",
                "state": self.state_machine.state_name,
                "hosts_count": len(self.detector.known_hosts),
                "alerts_sent": self.state_machine.alerts_sent,
                "alerts_suppressed": self.state_machine.alerts_suppressed,
                "audio_armed": self.state_machine.audio_armed,
                "audio_remaining_sec": self.state_machine.audio_remaining_sec(),
                "audio_chunks_analyzed": stats["chunks_analyzed"],
                "audio_failovers": stats["failovers"],
                "gemini_total_tokens": stats["total_tokens"],
            },
            ensure_ascii=False,
        )

    async def _send_client_status(self, ws: ServerConnection) -> None:
        try:
            await ws.send(self._build_status_payload())
        except Exception:
            pass

    async def broadcast_status(self) -> None:
        """Immediately syncs armed/disarmed & server status to every connected browser tab."""
        if not self._clients:
            return
        payload = self._build_status_payload()
        await asyncio.gather(
            *(self._safe_send(ws, payload) for ws in list(self._clients)),
            return_exceptions=True,
        )

    @staticmethod
    async def _safe_send(ws: ServerConnection, payload: str) -> None:
        try:
            await ws.send(payload)
        except Exception:
            pass

    def _pick_live_client(self) -> ServerConnection | None:
        if self._last_active_client is not None and self._last_active_client in self._clients:
            return self._last_active_client
        if not self._clients:
            return None
        return next(iter(self._clients))

    def _clear_active_live_request(self, cancel_timeout: bool = True) -> dict[str, Any] | None:
        active = self._active_live_request
        self._active_live_request = None
        if active is not None and cancel_timeout:
            timeout_task = active.get("timeout_task")
            if isinstance(timeout_task, asyncio.Task) and not timeout_task.done():
                timeout_task.cancel()
        return active

    async def _live_clip_timeout_watcher(self, request_id: str, timeout_sec: float) -> None:
        try:
            await asyncio.sleep(timeout_sec)
        except asyncio.CancelledError:
            return

        timed_out = False
        async with self._live_clip_lock:
            active = self._active_live_request
            if active is not None and active.get("request_id") == request_id:
                self._clear_active_live_request(cancel_timeout=False)
                timed_out = True

        if timed_out:
            logger.warning("[LIVE CLIP TIMEOUT] request_id=%s after %.1fs", request_id, timeout_sec)
            self._log_jsonl(
                {
                    "kind": "live_clip_timeout",
                    "request_id": request_id,
                    "timeout_sec": timeout_sec,
                }
            )
            await self.telegram.send_html(
                "⏱️ <b>زمان ضبط صدای زنده کلاس به پایان رسید</b> و پاسخی از مرورگر دریافت نشد.\n"
                "مطمئن شوید تب کلاس باز است و در صورت نیاز یک‌بار دکمه «🔓 باز کردن قفل صدا» را بزنید.",
                silent=False,
                with_buttons=True,
            )

    async def request_live_clip(self, duration_sec: int = 10) -> tuple[bool, str]:
        """
        Requests an on-demand raw WAV capture directly from the connected browser tab.
        Works even while audio is disarmed and consumes 0 Gemini tokens.
        """
        clamped_sec = max(MIN_LIVE_CLIP_SEC, min(MAX_LIVE_CLIP_SEC, int(duration_sec)))

        async with self._live_clip_lock:
            ws = self._pick_live_client()
            if ws is None:
                return (
                    False,
                    "❌ مرورگر به سرور متصل نیست. ابتدا تب کلاس ادوبی کانکت را باز کنید و مطمئن شوید پنل شناور «🟢 متصل» است.",
                )

            if self._active_live_request is not None:
                return (
                    False,
                    "⏳ یک ضبط زنده هم‌اکنون در حال انجام است؛ لطفاً چند ثانیه صبر کنید تا ارسال شود.",
                )

            request_id = uuid.uuid4().hex[:12]
            cmd_payload = json.dumps(
                {
                    "type": "capture_live_clip",
                    "request_id": request_id,
                    "duration_sec": clamped_sec,
                },
                ensure_ascii=False,
            )

            try:
                await ws.send(cmd_payload)
            except Exception as exc:
                logger.warning("Failed to dispatch capture_live_clip: %s", exc)
                self._clients.discard(ws)
                if self._last_active_client is ws:
                    self._last_active_client = next(iter(self._clients), None)
                return (
                    False,
                    "❌ ارسال دستور ضبط به مرورگر ناموفق بود (مرورگر متصل نیست).",
                )

            timeout_sec = float(clamped_sec) + LIVE_CLIP_TIMEOUT_BUFFER_SEC
            timeout_task = self._spawn_bg_task(
                self._live_clip_timeout_watcher(request_id, timeout_sec)
            )
            self._active_live_request = {
                "request_id": request_id,
                "duration_sec": clamped_sec,
                "ws": ws,
                "timeout_task": timeout_task,
            }

        logger.info("[LIVE CLIP REQUEST] request_id=%s duration=%ds (0 Gemini tokens)", request_id, clamped_sec)
        self._log_jsonl(
            {
                "kind": "live_clip_request",
                "request_id": request_id,
                "duration_sec": clamped_sec,
            }
        )
        return True, f"🎙️ در حال ضبط {clamped_sec} ثانیه از صدای زنده کلاس..."

    async def handle_live_clip_audio(self, payload: dict[str, Any]) -> bool:
        """
        Routes an on-demand `live_clip_audio` WAV payload straight to Telegram.
        Strictly bypasses `audio_analyzer` (0 Gemini API calls, 0 Gemini tokens).
        """
        request_id = str(payload.get("request_id") or "")

        async with self._live_clip_lock:
            active = self._active_live_request
            if active is not None:
                if request_id and active.get("request_id") != request_id:
                    logger.debug("Ignoring stale live_clip_audio request_id=%s", request_id)
                    return False
                self._clear_active_live_request(cancel_timeout=True)

        audio_b64 = str(payload.get("data_b64") or "")
        mime_type = str(payload.get("mime_type") or "audio/wav")
        duration_sec = float(payload.get("duration_sec") or 0.0)
        peak_rms = float(payload.get("peak_rms") or 0.0)

        try:
            audio_bytes = base64.b64decode(audio_b64) if audio_b64 else b""
        except Exception as exc:
            logger.warning("Invalid base64 in live_clip_audio: %s", exc)
            await self.telegram.send_html(
                "❌ فایل صوتی دریافتی از مرورگر خراب بود.",
                silent=False,
                with_buttons=True,
            )
            return False

        if len(audio_bytes) < 44 or not audio_bytes.startswith(b"RIFF"):
            logger.warning("Invalid WAV payload in live_clip_audio (%d bytes)", len(audio_bytes))
            await self.telegram.send_html(
                "❌ فایل صوتی معتبری از صفحه کلاس ضبط نشد.",
                silent=False,
                with_buttons=True,
            )
            return False

        delivered = await self.telegram.send_live_audio_clip(
            audio_bytes=audio_bytes,
            duration_sec=duration_sec,
            peak_rms=peak_rms,
            mime_type=mime_type,
        )
        self._log_jsonl(
            {
                "kind": "live_clip_audio",
                "request_id": request_id,
                "duration_sec": duration_sec,
                "peak_rms": peak_rms,
                "size_bytes": len(audio_bytes),
                "delivered": delivered,
                "gemini_tokens": 0,
            }
        )
        if not delivered:
            await self.telegram.send_html(
                "❌ ارسال فایل صوتی زنده به تلگرام ناموفق بود. اتصال پروکسی (v2ray) را بررسی کنید.",
                silent=False,
                with_buttons=True,
            )
        return delivered

    async def handle_live_clip_error(self, payload: dict[str, Any]) -> None:
        request_id = str(payload.get("request_id") or "")
        code = str(payload.get("code") or "capture_failed")
        message = str(payload.get("message") or "⚠️ خطا در ضبط صدای زنده کلاس.").strip()

        async with self._live_clip_lock:
            active = self._active_live_request
            if active is not None:
                if request_id and active.get("request_id") != request_id:
                    return
                self._clear_active_live_request(cancel_timeout=True)

        logger.warning("[LIVE CLIP ERROR] request_id=%s code=%s msg=%s", request_id, code, message)
        self._log_jsonl(
            {
                "kind": "live_clip_error",
                "request_id": request_id,
                "code": code,
                "message": message,
            }
        )
        await self.telegram.send_html(message, silent=False, with_buttons=True)

    async def _dispatch_candidate(self, candidate: AlertCandidate) -> None:
        decision = self.state_machine.evaluate(candidate)
        self._log_jsonl(
            {
                "kind": "alert_decision",
                "should_send": decision.should_send,
                "reason": decision.reason,
                "severity": candidate.severity,
                "category": candidate.category,
                "title": candidate.title,
                "evidence": candidate.evidence,
            }
        )
        if decision.should_send:
            logger.warning(
                "[ALERT -> TELEGRAM] %s | %s | %s (%s)",
                candidate.severity,
                candidate.title,
                candidate.evidence,
                decision.reason,
            )
            await self.telegram.send_alert(candidate)
        else:
            logger.info(
                "[SUPPRESSED] %s | %s (%s)",
                candidate.category,
                candidate.title,
                decision.reason,
            )

    async def _process_audio_chunk(self, payload: dict[str, Any]) -> None:
        try:
            # Strategy C hard gate: drop immediately with 0 Gemini tokens when disarmed
            if not self.state_machine.audio_armed:
                logger.debug("Dropped audio_chunk while disarmed (0 tokens).")
                return

            audio_b64 = str(payload.get("data_b64") or "")
            if not audio_b64:
                return
            mime_type = str(payload.get("mime_type") or "audio/wav")
            duration_sec = float(payload.get("duration_sec") or 3.5)

            try:
                audio_bytes = base64.b64decode(audio_b64)
            except Exception as exc:
                logger.warning("Invalid base64 in audio_chunk: %s", exc)
                return

            if len(audio_bytes) < 1000:
                return

            async with self._audio_sem:
                if not self.state_machine.audio_armed:
                    return

                fusion_summary = self.detector.recent_chat_fusion_summary(window_sec=20.0)
                outcome = await self.audio_analyzer.analyze_chunk(
                    audio_bytes=audio_bytes,
                    mime_type=mime_type,
                    duration_sec=duration_sec,
                    chat_fusion_summary=fusion_summary,
                )

            self._log_jsonl(
                {
                    "kind": "audio_analysis",
                    "ok": outcome.ok,
                    "model": outcome.model_used,
                    "failover": outcome.used_failover,
                    "latency_sec": outcome.latency_sec,
                    "duration_sec": duration_sec,
                    "tokens": outcome.total_tokens,
                    "verdict": outcome.verdict.model_dump() if outcome.verdict else None,
                    "error": outcome.error,
                }
            )

            if outcome.ok and outcome.verdict is not None:
                logger.info(
                    "[AUDIO] model=%s failover=%s latency=%ss tokens=%d verdict=%s",
                    outcome.model_used,
                    outcome.used_failover,
                    outcome.latency_sec,
                    outcome.total_tokens,
                    outcome.verdict.model_dump(),
                )
                if outcome.alert is not None:
                    await self._dispatch_candidate(outcome.alert)
            else:
                logger.warning("[AUDIO ERROR] model=%s err=%s", outcome.model_used, outcome.error)
        finally:
            await self.broadcast_status()

    def _spawn_audio_task(self, payload: dict[str, Any]) -> None:
        self._spawn_bg_task(self._process_audio_chunk(payload))

    async def handle_connection(self, ws: ServerConnection) -> None:
        self._clients.add(ws)
        self._last_active_client = ws
        peer = getattr(ws, "remote_address", "local")
        logger.info("WebSocket client connected: %s (active=%d)", peer, len(self._clients))
        await self._send_client_status(ws)

        try:
            async for raw_msg in ws:
                if not isinstance(raw_msg, str):
                    continue
                try:
                    event = ClientEvent.model_validate_json(raw_msg)
                except ValueError as exc:
                    logger.warning("Ignoring malformed event: %s", exc)
                    continue

                self._last_active_client = ws

                if event.type not in ("heartbeat", "audio_chunk", "live_clip_audio", "live_clip_error"):
                    self._log_jsonl({"kind": "event", "type": event.type, "payload": event.payload})

                if event.type == "dom_dump":
                    dump_path = self._save_dom_dump(event.payload)
                    logger.info("Saved DOM dump to %s", dump_path)
                    await ws.send(json.dumps({"type": "dom_dump_saved", "path": str(dump_path)}))
                    continue

                if event.type == "audio_control":
                    action = str(event.payload.get("action") or "").lower()
                    if action == "arm":
                        mins = event.payload.get("minutes")
                        dur = float(mins) * 60.0 if mins is not None else None
                        self.state_machine.arm_audio(duration_sec=dur, reason="local_control")
                        logger.info("Audio ARMED via local control (%ds)", self.state_machine.audio_remaining_sec())
                    elif action == "disarm":
                        self.state_machine.disarm_audio(reason="local_control")
                        logger.info("Audio DISARMED via local control")
                    await self.broadcast_status()
                    continue

                if event.type == "live_clip_audio":
                    self.state_machine.on_heartbeat()
                    if bool(event.payload.get("sync", False)):
                        await self.handle_live_clip_audio(event.payload)
                    else:
                        self._spawn_bg_task(self.handle_live_clip_audio(event.payload))
                    continue

                if event.type == "live_clip_error":
                    self.state_machine.on_heartbeat()
                    if bool(event.payload.get("sync", False)):
                        await self.handle_live_clip_error(event.payload)
                    else:
                        self._spawn_bg_task(self.handle_live_clip_error(event.payload))
                    continue

                if event.type == "audio_chunk":
                    self.state_machine.on_heartbeat()
                    if bool(event.payload.get("sync", False)):
                        await self._process_audio_chunk(event.payload)
                    else:
                        self._spawn_audio_task(event.payload)
                    continue

                if event.type == "session_hello":
                    room = str(event.payload.get("room_title") or event.payload.get("url") or "Adobe Connect")
                    recovered = self.state_machine.on_session_connected(room)
                    logger.info("Session active: %s", room)
                    if recovered is not None:
                        await self.telegram.send_alert(recovered)
                    await self._send_client_status(ws)
                    continue

                if event.type == "heartbeat":
                    recovered = self.state_machine.on_heartbeat()
                    if recovered is not None:
                        await self.telegram.send_alert(recovered)
                    await self._send_client_status(ws)
                    continue

                # Real DOM/chat event refreshes heartbeat
                self.state_machine.on_heartbeat()

                candidates = self.detector.process_event(event)
                for candidate in candidates:
                    await self._dispatch_candidate(candidate)

                # Strategy C: Auto-arm audio briefly on weak signal when disarmed
                weak_reason = self.detector.consume_weak_signal()
                if weak_reason and not candidates:
                    auto_arm_alert = self.state_machine.try_auto_arm(weak_reason)
                    if auto_arm_alert is not None:
                        logger.info("[AUTO-ARM] %s", weak_reason)
                        await self.broadcast_status()
                        await self.telegram.send_alert(auto_arm_alert)

                await self._send_client_status(ws)
        except ConnectionClosed:
            pass
        finally:
            self._clients.discard(ws)
            if self._last_active_client is ws:
                self._last_active_client = next(iter(self._clients), None)

            interrupted_live = False
            async with self._live_clip_lock:
                active = self._active_live_request
                if active is not None and active.get("ws") is ws:
                    self._clear_active_live_request(cancel_timeout=True)
                    interrupted_live = True

            if interrupted_live:
                self._spawn_bg_task(
                    self.telegram.send_html(
                        "❌ اتصال مرورگر حین ضبط صدای زنده قطع شد. لطفاً تب کلاس را بررسی کنید.",
                        silent=False,
                        with_buttons=True,
                    )
                )

            logger.info("WebSocket client disconnected: %s (active=%d)", peer, len(self._clients))

    async def watchdog_loop(self, stop_event: asyncio.Event) -> None:
        while not stop_event.is_set():
            wd_alert = self.state_machine.check_watchdog()
            if wd_alert is not None:
                logger.error("[WATCHDOG] %s — %s", wd_alert.title, wd_alert.evidence)
                self._log_jsonl(
                    {
                        "kind": "watchdog_alert",
                        "title": wd_alert.title,
                        "evidence": wd_alert.evidence,
                    }
                )
                await self.telegram.send_alert(wd_alert)

            timeout_alert = self.state_machine.check_audio_timeout()
            if timeout_alert is not None:
                logger.info("[AUDIO TIMEOUT] %s", timeout_alert.evidence)
                self._log_jsonl(
                    {
                        "kind": "audio_auto_disarmed",
                        "evidence": timeout_alert.evidence,
                    }
                )
                await self.broadcast_status()
                await self.telegram.send_alert(timeout_alert)

            try:
                await asyncio.wait_for(stop_event.wait(), timeout=5.0)
            except asyncio.TimeoutError:
                continue

    async def run(self, stop_event: asyncio.Event) -> None:
        logger.info("Starting WebSocket server on ws://%s:%d", self.config.ws_host, self.config.ws_port)
        logger.info("Session log file: %s", self.session_log_path)
        async with serve(
            self.handle_connection,
            self.config.ws_host,
            self.config.ws_port,
            max_size=4 * 1024 * 1024,
        ):
            await stop_event.wait()
