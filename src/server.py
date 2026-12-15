"""
Localhost WebSocket server (ws://127.0.0.1:8765) receiving read-only DOM events and
Strategy C armed audio chunks from userscript/ac_monitor.user.js.
"""

from __future__ import annotations

import asyncio
import base64
import json
import logging
from datetime import datetime
from pathlib import Path
from typing import Any

from pydantic import ValidationError
from websockets.asyncio.server import ServerConnection, serve
from websockets.exceptions import ConnectionClosed

from src.audio_analyzer import GeminiAudioAnalyzer
from src.config import MonitorConfig
from src.detector import AlertCandidate, AttendanceDetector, ClientEvent
from src.state_machine import AlertStateMachine
from src.telegram_bot import TelegramBot

logger = logging.getLogger("ac_monitor.server")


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
        self._audio_sem = asyncio.Semaphore(2)
        self._bg_tasks: set[asyncio.Task[Any]] = set()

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
        task = asyncio.create_task(self._process_audio_chunk(payload))
        self._bg_tasks.add(task)
        task.add_done_callback(self._bg_tasks.discard)

    async def handle_connection(self, ws: ServerConnection) -> None:
        self._clients.add(ws)
        peer = getattr(ws, "remote_address", "local")
        logger.info("WebSocket client connected: %s (active=%d)", peer, len(self._clients))
        await self._send_client_status(ws)

        try:
            async for raw_msg in ws:
                if not isinstance(raw_msg, str):
                    continue
                try:
                    event = ClientEvent.model_validate_json(raw_msg)
                except ValidationError as exc:
                    logger.warning("Ignoring malformed event: %s", exc)
                    continue

                if event.type not in ("heartbeat", "audio_chunk"):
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
            logger.info("WebSocket client disconnected: %s (active=%d)", peer, len(self._clients))

    async def watchdog_loop(self, stop_event: asyncio.Event) -> None:
        while not stop_event.is_set():
            # 1. Dead-Man's-Switch browser heartbeat watchdog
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

            # 2. Strategy C safety auto-disarm timeout watchdog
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
            max_size=4 * 1024 * 1024,  # Allow up to 4 MB audio chunk frames safely
        ):
            await stop_event.wait()
