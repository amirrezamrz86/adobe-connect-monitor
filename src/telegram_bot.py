"""
Async Telegram Bot client strictly routed through optional PROXY_URL (v2ray).
All user-facing alerts, /status reports, command responses, and inline buttons
are localized in concise, natural Persian (Farsi) while preserving internal
callback_data IDs and slash command names.
"""

from __future__ import annotations

import asyncio
import html
import logging
import time
from typing import Awaitable, Callable

import httpx

from src.audio_analyzer import AudioClip
from src.config import MonitorConfig
from src.detector import AlertCandidate
from src.state_machine import AlertStateMachine

logger = logging.getLogger("ac_monitor.telegram")

SEVERITY_EMOJI = {
    "CRITICAL": "🚨",
    "HIGH": "⚠️",
    "INFO": "ℹ️",
}

SEVERITY_LABEL_FA = {
    "CRITICAL": "فوری",
    "HIGH": "مهم",
    "INFO": "اطلاع",
}

STATE_LABEL_FA = {
    "IDLE": "آماده‌باش (IDLE)",
    "ROLL_CALL_ACTIVE": "حضور و غیاب فعال (کول‌داون)",
    "MUTED": "بی‌صدا (MUTED)",
}


class TelegramBot:
    def __init__(
        self,
        config: MonitorConfig,
        state_machine: AlertStateMachine,
        hosts_count_fn: Callable[[], int],
        audio_stats_fn: Callable[[], dict[str, int]] | None = None,
        get_clip_fn: Callable[[], AudioClip | None] | None = None,
        on_state_change: Callable[[], Awaitable[None]] | None = None,
    ) -> None:
        self.config = config
        self.state_machine = state_machine
        self._hosts_count_fn = hosts_count_fn
        self._audio_stats_fn = audio_stats_fn or (lambda: {})
        self._get_clip_fn = get_clip_fn or (lambda: None)
        self._on_state_change = on_state_change

        self._base_url = f"https://api.telegram.org/bot{config.telegram_bot_token}"
        self._client: httpx.AsyncClient | None = None
        self._offset: int = 0
        self._stop_event = asyncio.Event()

    def set_state_change_callback(self, cb: Callable[[], Awaitable[None]]) -> None:
        self._on_state_change = cb

    async def start(self) -> bool:
        self._client = httpx.AsyncClient(proxy=self.config.proxy_url, timeout=20.0)
        try:
            t0 = time.perf_counter()
            resp = await self._client.get(f"{self._base_url}/getMe")
            latency = round(time.perf_counter() - t0, 3)
            data = resp.json()
            if resp.status_code == 200 and data.get("ok"):
                username = data["result"].get("username", "unknown")
                mode = f"proxy={self.config.proxy_url}" if self.config.proxy_url else "DIRECT"
                logger.info("Telegram connected as @%s (%s, %ss)", username, mode, latency)
                await self._drain_initial_updates()
                return True
            logger.error("Telegram getMe failed: %s %s", resp.status_code, resp.text[:200])
            return False
        except Exception as exc:
            logger.error("Telegram startup failed: %s: %s", type(exc).__name__, exc)
            return False

    async def close(self) -> None:
        self._stop_event.set()
        if self._client is not None:
            await self._client.aclose()
            self._client = None

    async def _drain_initial_updates(self) -> None:
        if self._client is None:
            return
        try:
            resp = await self._client.get(f"{self._base_url}/getUpdates", params={"timeout": 0})
            if resp.status_code == 200:
                results = resp.json().get("result") or []
                if results:
                    self._offset = results[-1]["update_id"] + 1
        except Exception as exc:
            logger.warning("Could not drain initial Telegram updates: %s", exc)

    def _build_inline_keyboard(self, include_clip_btn: bool = False) -> dict[str, object]:
        arm_btn = (
            {"text": "🔇 غیرفعال‌سازی صدا", "callback_data": "cb:disarm_audio"}
            if self.state_machine.audio_armed
            else {"text": "🎙️ فعال‌سازی صدا", "callback_data": "cb:arm_audio"}
        )
        rows: list[list[dict[str, str]]] = [
            [
                {"text": "✅ تایید / سکوت ۳ دقیقه", "callback_data": "cb:ack"},
                {"text": "⏸️ سکوت ۱۵ دقیقه", "callback_data": "cb:mute15"},
            ],
            [
                {"text": "📊 وضعیت", "callback_data": "cb:status"},
                arm_btn,
            ],
        ]
        if include_clip_btn and self._get_clip_fn() is not None:
            rows.append([{"text": "🎧 ارسال صدای آخر", "callback_data": "cb:send_clip"}])
        return {"inline_keyboard": rows}

    def format_alert_html(self, alert: AlertCandidate) -> str:
        icon = SEVERITY_EMOJI.get(alert.severity, "🔔")
        sev_label = SEVERITY_LABEL_FA.get(alert.severity, alert.severity)
        if alert.category == "watchdog_disconnected":
            icon = "⚠️"
            sev_label = "هشدار"

        title = html.escape(alert.title)
        evidence = html.escape(alert.evidence)
        action = html.escape(alert.action_hint)
        return (
            f"{icon} <b>{sev_label} — {title}</b>\n"
            f"<b>جزئیات:</b> <code>{evidence}</code>\n"
            f"<b>اقدام:</b> {action}"
        )

    def format_status_html(self) -> str:
        s = self.state_machine.status_summary(
            hosts_count=self._hosts_count_fn(),
            audio_stats=self._audio_stats_fn(),
        )
        state_fa = STATE_LABEL_FA.get(str(s["state"]), str(s["state"]))
        hb = (
            f"{s['last_heartbeat_age_sec']} ثانیه قبل"
            if s["last_heartbeat_age_sec"] is not None
            else "هنوز دریافت نشده"
        )

        if s["audio_armed"]:
            rem_sec = int(s["audio_remaining_sec"])
            rem_min = rem_sec // 60
            rem_s = rem_sec % 60
            audio_line = (
                f"🎙️ <b>فعال</b> ({rem_min} دقیقه و {rem_s} ثانیه باقی‌مانده — "
                f"{html.escape(str(s['audio_arm_reason']))})"
            )
        else:
            audio_line = "🔇 <b>غیرفعال</b> (۰ توکن در دقیقه)"

        return (
            "📊 <b>وضعیت مانیتور ادوبی کانکت</b>\n"
            f"• <b>وضعیت سیستم:</b> <code>{html.escape(state_fa)}</code>\n"
            f"• <b>اتاق کلاس:</b> {html.escape(str(s['room_title']))}\n"
            f"• <b>آخرین Heartbeat مرورگر:</b> {hb}\n"
            f"• <b>استاد / میزبان شناسایی‌شده:</b> {s['hosts_detected']}\n"
            f"• <b>هشدار ارسال‌شده / فیلترشده:</b> {s['alerts_sent']} / {s['alerts_suppressed']}\n"
            f"• <b>کول‌داون باقی‌مانده:</b> {s['cooldown_remaining_sec']} ثانیه | "
            f"<b>سکوت باقی‌مانده:</b> {s['mute_remaining_sec']} ثانیه\n"
            f"• <b>وضعیت صدا:</b> {audio_line}\n"
            f"• <b>قطعات صوتی بررسی‌شده:</b> {s['audio_chunks_analyzed']} "
            f"(فیل‌اور: {s['audio_failovers']} | خطا: {s['audio_chunks_failed']})\n"
            f"• <b>توکن مصرفی Gemini:</b> <code>{s['gemini_total_tokens']}</code> "
            f"(ورودی: {s['gemini_prompt_tokens']} | خروجی: {s['gemini_output_tokens']})"
        )

    async def send_html(
        self,
        text_html: str,
        silent: bool = False,
        with_buttons: bool = True,
        include_clip_btn: bool = False,
    ) -> bool:
        if self._client is None:
            return False

        payload: dict[str, object] = {
            "chat_id": self.config.telegram_chat_id,
            "text": text_html,
            "parse_mode": "HTML",
            "disable_notification": silent,
            "disable_web_page_preview": True,
        }
        if with_buttons:
            payload["reply_markup"] = self._build_inline_keyboard(include_clip_btn=include_clip_btn)

        for attempt in (1, 2):
            try:
                t0 = time.perf_counter()
                resp = await self._client.post(f"{self._base_url}/sendMessage", json=payload)
                elapsed = round(time.perf_counter() - t0, 3)
                if resp.status_code == 200 and resp.json().get("ok"):
                    logger.info("Telegram alert delivered in %ss (silent=%s)", elapsed, silent)
                    return True
                logger.warning(
                    "Telegram sendMessage attempt %d failed: %s %s",
                    attempt,
                    resp.status_code,
                    resp.text[:200],
                )
            except Exception as exc:
                logger.warning("Telegram sendMessage attempt %d error: %s: %s", attempt, type(exc).__name__, exc)
            if attempt == 1:
                await asyncio.sleep(1.0)
        return False

    async def send_alert(self, alert: AlertCandidate) -> bool:
        silent = alert.severity == "INFO"
        include_clip = alert.severity == "CRITICAL" or alert.category.startswith("audio_")
        return await self.send_html(
            self.format_alert_html(alert),
            silent=silent,
            with_buttons=True,
            include_clip_btn=include_clip,
        )

    async def send_audio_clip(self, clip: AudioClip) -> bool:
        """Uploads the buffered audio clip on-demand without delaying text alerts."""
        if self._client is None:
            return False

        is_ogg = "ogg" in clip.mime_type or "opus" in clip.mime_type
        endpoint = "sendVoice" if is_ogg else "sendAudio"
        field_name = "voice" if is_ogg else "audio"
        ext = "ogg" if is_ogg else "wav"
        filename = f"class_clip.{ext}"
        caption = f"🎧 آخرین صدای ضبط‌شده کلاس (حدود {clip.duration_sec} ثانیه)"

        try:
            t0 = time.perf_counter()
            resp = await self._client.post(
                f"{self._base_url}/{endpoint}",
                data={
                    "chat_id": self.config.telegram_chat_id,
                    "caption": caption,
                    "disable_notification": "true",
                },
                files={field_name: (filename, clip.data, clip.mime_type)},
                timeout=30.0,
            )
            elapsed = round(time.perf_counter() - t0, 3)
            if resp.status_code == 200 and resp.json().get("ok"):
                logger.info("Telegram audio clip sent (%s, %d KB) in %ss", filename, len(clip.data) // 1024, elapsed)
                return True
            logger.warning("Telegram %s failed: %s %s", endpoint, resp.status_code, resp.text[:200])
        except Exception as exc:
            logger.warning("Telegram audio upload error: %s: %s", type(exc).__name__, exc)
        return False

    async def poll_loop(self) -> None:
        while not self._stop_event.is_set():
            if self._client is None:
                await asyncio.sleep(2.0)
                continue
            try:
                resp = await self._client.get(
                    f"{self._base_url}/getUpdates",
                    params={
                        "offset": self._offset,
                        "timeout": 15,
                        "allowed_updates": '["message","callback_query"]',
                    },
                    timeout=25.0,
                )
                if resp.status_code != 200:
                    await asyncio.sleep(2.0)
                    continue

                data = resp.json()
                if not data.get("ok"):
                    await asyncio.sleep(2.0)
                    continue

                for upd in data.get("result") or []:
                    self._offset = upd["update_id"] + 1
                    await self._handle_update(upd)
            except asyncio.CancelledError:
                break
            except Exception as exc:
                logger.debug("Telegram poll warning: %s: %s", type(exc).__name__, exc)
                await asyncio.sleep(2.0)

    async def _notify_state_change(self) -> None:
        if self._on_state_change is not None:
            try:
                await self._on_state_change()
            except Exception as exc:
                logger.debug("State change broadcast error: %s", exc)

    async def _handle_update(self, upd: dict[str, object]) -> None:
        allowed_chat = str(self.config.telegram_chat_id)

        cq = upd.get("callback_query")
        if isinstance(cq, dict):
            msg = cq.get("message") or {}
            chat = msg.get("chat") or {} if isinstance(msg, dict) else {}
            if str(chat.get("id", "")) != allowed_chat:
                return
            await self._handle_callback(cq)
            return

        msg = upd.get("message")
        if isinstance(msg, dict):
            chat = msg.get("chat") or {}
            if str(chat.get("id", "")) != allowed_chat:
                return
            text = str(msg.get("text") or "").strip()
            await self._handle_command(text)

    async def _handle_callback(self, cq: dict[str, object]) -> None:
        cb_id = str(cq.get("id") or "")
        cb_data = str(cq.get("data") or "")
        toast = "انجام شد"

        if cb_data == "cb:ack":
            sec = self.state_machine.ack_and_snooze()
            toast = f"✅ تایید شد — هشدارهای عمومی تا {sec} ثانیه ساکت شدند"
            await self._notify_state_change()
        elif cb_data == "cb:mute15":
            mins = self.state_machine.mute(15)
            toast = f"⏸️ همه هشدارها تا {mins} دقیقه بی‌صدا شدند."
            await self._notify_state_change()
            await self.send_html(
                f"⏸️ <b>مانیتور تا {mins} دقیقه بی‌صدا شد.</b> برای فعال‌سازی مجدد /unmute را بفرستید.",
                silent=True,
                with_buttons=False,
            )
        elif cb_data == "cb:status":
            toast = "در حال ارسال وضعیت..."
            await self.send_html(self.format_status_html(), silent=True, with_buttons=True)
        elif cb_data == "cb:arm_audio":
            dur = self.state_machine.arm_audio(reason="دستی")
            mins = max(1, dur // 60)
            toast = f"🎙️ پایش صدا برای {mins} دقیقه فعال شد"
            await self._notify_state_change()
            await self.send_html(
                f"🎙️ <b>پایش صدا برای {mins} دقیقه فعال شد.</b>\n"
                "فقط هنگام صحبت استاد ارسال انجام می‌شود (سکوت حذف می‌شود). برای قطع زودتر دکمه زیر را بزنید.",
                silent=True,
                with_buttons=True,
            )
        elif cb_data == "cb:disarm_audio":
            self.state_machine.disarm_audio(reason="دستی")
            toast = "🔇 پایش صدا غیرفعال شد (۰ توکن)"
            await self._notify_state_change()
            await self.send_html(
                "🔇 <b>پایش صدا غیرفعال شد.</b> پایش چت و صفحه کلاس بدون مصرف توکن همچنان فعال است.",
                silent=True,
                with_buttons=True,
            )
        elif cb_data == "cb:send_clip":
            clip = self._get_clip_fn()
            if clip is None:
                toast = "فعلا فایل صوتی ذخیره‌شده‌ای موجود نیست."
            else:
                toast = "در حال ارسال آخرین کلیپ صوتی..."
                asyncio.create_task(self.send_audio_clip(clip))

        if self._client is not None and cb_id:
            try:
                await self._client.post(
                    f"{self._base_url}/answerCallbackQuery",
                    json={"callback_query_id": cb_id, "text": toast[:190], "show_alert": False},
                )
            except Exception as exc:
                logger.debug("answerCallbackQuery failed: %s", exc)

    async def _handle_command(self, raw_text: str) -> None:
        text = raw_text.strip().lower()
        if text.startswith("/status"):
            await self.send_html(self.format_status_html(), silent=True, with_buttons=True)
        elif text.startswith("/ack"):
            sec = self.state_machine.ack_and_snooze()
            await self._notify_state_change()
            await self.send_html(
                f"✅ تایید شد — کول‌داون هشدارهای عمومی روی {sec} ثانیه تنظیم شد.",
                silent=True,
                with_buttons=False,
            )
        elif text.startswith("/mute"):
            mins = self.state_machine.mute(15)
            await self._notify_state_change()
            await self.send_html(
                f"⏸️ همه هشدارها برای {mins} دقیقه بی‌صدا شدند. برای لغو /unmute را بفرستید.",
                silent=True,
                with_buttons=False,
            )
        elif text.startswith("/unmute"):
            self.state_machine.unmute()
            await self._notify_state_change()
            await self.send_html("🔊 حالت سکوت لغو شد — مانیتور دوباره در حالت آماده‌باش است.", silent=True, with_buttons=True)
        elif text.startswith("/disarm"):
            self.state_machine.disarm_audio(reason="دستور تلگرام")
            await self._notify_state_change()
            await self.send_html(
                "🔇 <b>پایش صدا غیرفعال شد.</b> پایش چت و صفحه کلاس بدون مصرف توکن فعال است.",
                silent=True,
                with_buttons=True,
            )
        elif text.startswith("/arm"):
            parts = text.split()
            custom_min: float | None = None
            if len(parts) >= 2:
                try:
                    custom_min = max(1.0, min(60.0, float(parts[1])))
                except ValueError:
                    custom_min = None
            dur_sec = self.state_machine.arm_audio(
                duration_sec=(custom_min * 60.0 if custom_min is not None else None),
                reason="دستور تلگرام",
            )
            await self._notify_state_change()
            await self.send_html(
                f"🎙️ <b>پایش صدا برای {max(1, dur_sec // 60)} دقیقه فعال شد.</b> برای غیرفعال‌سازی /disarm را بفرستید.",
                silent=True,
                with_buttons=True,
            )
        elif text.startswith("/clip"):
            clip = self._get_clip_fn()
            if clip is None:
                await self.send_html("ℹ️ فعلا کلیپ صوتی ذخیره‌شده‌ای موجود نیست.", silent=True, with_buttons=False)
            else:
                await self.send_audio_clip(clip)
