"""
Alert cooldown, escalation override, mute controls, dead-man's-switch watchdog,
and Phase 3 Strategy C audio arming / auto-disarm / weak-signal auto-arm state.
Uses injectable clock `now_fn` for deterministic offline unit testing.
"""

from __future__ import annotations

import time
from dataclasses import dataclass
from typing import Callable

from src.detector import AlertCandidate


@dataclass
class DispatchDecision:
    should_send: bool
    reason: str
    alert: AlertCandidate


class AlertStateMachine:
    def __init__(
        self,
        cooldown_sec: float = 180.0,
        watchdog_timeout_sec: float = 25.0,
        audio_arm_timeout_minutes: float = 20.0,
        auto_arm_on_weak_signal: bool = True,
        auto_arm_duration_sec: float = 120.0,
        auto_arm_cooldown_sec: float = 300.0,
        now_fn: Callable[[], float] = time.monotonic,
    ) -> None:
        self.cooldown_sec = cooldown_sec
        self.watchdog_timeout_sec = watchdog_timeout_sec
        self.audio_arm_timeout_minutes = audio_arm_timeout_minutes
        self.auto_arm_on_weak_signal = auto_arm_on_weak_signal
        self.auto_arm_duration_sec = auto_arm_duration_sec
        self.auto_arm_cooldown_sec = auto_arm_cooldown_sec
        self._now = now_fn

        self.cooldown_until: float = 0.0
        self.muted_until: float = 0.0

        # Phase 3 Strategy C Audio State
        self.audio_armed: bool = False
        self.audio_armed_until: float = 0.0
        self.audio_arm_reason: str = "غیرفعال"
        self.audio_armed_duration_sec: float = 0.0
        self.auto_arm_cooldown_until: float = 0.0

        self.session_active: bool = False
        self.room_title: str = "متصل نیست"
        self.last_heartbeat_ts: float | None = None
        self.disconnect_alert_sent: bool = False

        self.alerts_sent: int = 0
        self.alerts_suppressed: int = 0

    @property
    def state_name(self) -> str:
        now = self._now()
        if now < self.muted_until:
            return "MUTED"
        if now < self.cooldown_until:
            return "ROLL_CALL_ACTIVE"
        return "IDLE"

    def audio_remaining_sec(self, now: float | None = None) -> int:
        if not self.audio_armed:
            return 0
        ts = now if now is not None else self._now()
        return max(0, int(self.audio_armed_until - ts))

    def arm_audio(
        self,
        duration_sec: float | None = None,
        reason: str = "دستی",
        now: float | None = None,
    ) -> int:
        ts = now if now is not None else self._now()
        dur = duration_sec if duration_sec is not None else (self.audio_arm_timeout_minutes * 60.0)
        self.audio_armed = True
        self.audio_armed_duration_sec = dur
        self.audio_armed_until = ts + dur
        self.audio_arm_reason = reason
        return int(dur)

    def disarm_audio(self, reason: str = "دستی") -> bool:
        was_armed = self.audio_armed
        self.audio_armed = False
        self.audio_armed_until = 0.0
        self.audio_armed_duration_sec = 0.0
        self.audio_arm_reason = f"غیرفعال ({reason})"
        return was_armed

    def toggle_audio_arm(self, now: float | None = None) -> bool:
        if self.audio_armed:
            self.disarm_audio(reason="تغییر وضعیت")
            return False
        self.arm_audio(reason="دستی", now=now)
        return True

    def toggle_audio_arm_stub(self) -> bool:
        """Backwards-compatible alias for Phase 2 unit tests."""
        return self.toggle_audio_arm()

    def try_auto_arm(self, trigger_reason: str, now: float | None = None) -> AlertCandidate | None:
        """
        Arms Gemini audio briefly on a weak DOM/chat cue when disarmed, subject to a
        cooldown so noisy classes never burn tokens continuously.
        """
        if not self.auto_arm_on_weak_signal:
            return None
        ts = now if now is not None else self._now()
        if self.audio_armed or ts < self.muted_until or ts < self.auto_arm_cooldown_until:
            return None

        dur_sec = self.arm_audio(
            duration_sec=self.auto_arm_duration_sec,
            reason=f"خودکار: {trigger_reason[:48]}",
            now=ts,
        )
        self.auto_arm_cooldown_until = ts + self.auto_arm_duration_sec + self.auto_arm_cooldown_sec
        mins = max(1, dur_sec // 60)
        return AlertCandidate(
            severity="INFO",
            category="audio_auto_armed",
            title=f"فعال‌سازی خودکار صدا ({mins} دقیقه)",
            evidence=trigger_reason[:160],
            action_hint="شنود صدای استاد به‌صورت موقت روشن شد. برای قطع سریع، دکمه «🔇 غیرفعال‌سازی صدا» را بزنید.",
            bypasses_cooldown=True,
        )

    def check_audio_timeout(self, now: float | None = None) -> AlertCandidate | None:
        """Auto-disarms audio when the safety timeout expires so tokens cannot leak."""
        if not self.audio_armed:
            return None
        ts = now if now is not None else self._now()
        if ts >= self.audio_armed_until:
            mins = max(1, round(self.audio_armed_duration_sec / 60.0))
            prev_reason = self.audio_arm_reason
            self.disarm_audio(reason="اتمام تایمر")
            return AlertCandidate(
                severity="INFO",
                category="audio_auto_disarmed",
                title="غیرفعال‌سازی خودکار صدا (تایم‌اوت ایمنی)",
                evidence=f"تایمر {mins} دقیقه‌ای صدا تمام شد (منبع: {prev_reason}).",
                action_hint="پایش چت و صفحه کلاس بدون مصرف توکن همچنان فعال است. در صورت نیاز دوباره صدا را فعال کنید.",
                bypasses_cooldown=True,
            )
        return None

    def evaluate(self, candidate: AlertCandidate, now: float | None = None) -> DispatchDecision:
        ts = now if now is not None else self._now()

        if ts < self.muted_until:
            self.alerts_suppressed += 1
            remaining = int(self.muted_until - ts)
            return DispatchDecision(
                should_send=False,
                reason=f"muted ({remaining}s left)",
                alert=candidate,
            )

        if candidate.bypasses_cooldown:
            self.alerts_sent += 1
            return DispatchDecision(
                should_send=True,
                reason="escalation_override" if ts < self.cooldown_until else "direct_dispatch",
                alert=candidate,
            )

        if ts < self.cooldown_until:
            self.alerts_suppressed += 1
            remaining = int(self.cooldown_until - ts)
            return DispatchDecision(
                should_send=False,
                reason=f"cooldown ({remaining}s left)",
                alert=candidate,
            )

        self.cooldown_until = ts + self.cooldown_sec
        self.alerts_sent += 1
        return DispatchDecision(
            should_send=True,
            reason="entered_roll_call_cooldown",
            alert=candidate,
        )

    def ack_and_snooze(self, now: float | None = None) -> int:
        ts = now if now is not None else self._now()
        self.cooldown_until = ts + self.cooldown_sec
        return int(self.cooldown_sec)

    def mute(self, minutes: int = 15, now: float | None = None) -> int:
        ts = now if now is not None else self._now()
        self.muted_until = ts + (minutes * 60.0)
        return minutes

    def unmute(self) -> None:
        self.muted_until = 0.0
        self.cooldown_until = 0.0

    def on_session_connected(self, room_title: str, now: float | None = None) -> AlertCandidate | None:
        ts = now if now is not None else self._now()
        was_disconnected = self.disconnect_alert_sent
        self.session_active = True
        self.room_title = room_title or "کلاس ادوبی کانکت"
        self.last_heartbeat_ts = ts
        self.disconnect_alert_sent = False
        if was_disconnected:
            return AlertCandidate(
                severity="INFO",
                category="watchdog_recovered",
                title="اتصال مانیتور برقرار شد",
                evidence=f"اتصال WebSocket به اتاق «{self.room_title}» دوباره برقرار شد.",
                action_hint="پایش زنده چت و وضعیت کلاس دوباره فعال است.",
                bypasses_cooldown=True,
            )
        return None

    def on_heartbeat(self, now: float | None = None) -> AlertCandidate | None:
        ts = now if now is not None else self._now()
        was_disconnected = self.disconnect_alert_sent
        self.session_active = True
        self.last_heartbeat_ts = ts
        self.disconnect_alert_sent = False
        if was_disconnected:
            return AlertCandidate(
                severity="INFO",
                category="watchdog_recovered",
                title="اتصال مانیتور برقرار شد",
                evidence=f"سیگنال Heartbeat اتاق «{self.room_title}» دوباره دریافت شد.",
                action_hint="پایش زنده چت و وضعیت کلاس دوباره فعال است.",
                bypasses_cooldown=True,
            )
        return None

    def check_watchdog(self, now: float | None = None) -> AlertCandidate | None:
        ts = now if now is not None else self._now()
        if not self.session_active or self.last_heartbeat_ts is None:
            return None
        elapsed = ts - self.last_heartbeat_ts
        if elapsed > self.watchdog_timeout_sec and not self.disconnect_alert_sent:
            self.disconnect_alert_sent = True
            return AlertCandidate(
                severity="CRITICAL",
                category="watchdog_disconnected",
                title="قطع اتصال مانیتور",
                evidence=(
                    f"بیش از {int(elapsed)} ثانیه سیگنال Heartbeat از مرورگر دریافت نشد "
                    f"(اتاق: {self.room_title}). ممکن است تب بسته یا در خواب (Sleep) باشد."
                ),
                action_hint="سریع تب ادوبی کانکت را چک کنید — در حال حاضر پایش متوقف است!",
                bypasses_cooldown=True,
            )
        return None

    def status_summary(
        self,
        hosts_count: int = 0,
        audio_stats: dict[str, int] | None = None,
        now: float | None = None,
    ) -> dict[str, object]:
        ts = now if now is not None else self._now()
        hb_age = round(ts - self.last_heartbeat_ts, 1) if self.last_heartbeat_ts is not None else None
        stats = audio_stats or {}
        return {
            "state": self.state_name,
            "session_active": self.session_active,
            "room_title": self.room_title,
            "hosts_detected": hosts_count,
            "last_heartbeat_age_sec": hb_age,
            "cooldown_remaining_sec": max(0, int(self.cooldown_until - ts)),
            "mute_remaining_sec": max(0, int(self.muted_until - ts)),
            "alerts_sent": self.alerts_sent,
            "alerts_suppressed": self.alerts_suppressed,
            "audio_armed": self.audio_armed,
            "audio_arm_reason": self.audio_arm_reason,
            "audio_remaining_sec": self.audio_remaining_sec(now=ts),
            "audio_chunks_analyzed": stats.get("chunks_analyzed", 0),
            "audio_chunks_failed": stats.get("chunks_failed", 0),
            "audio_failovers": stats.get("failovers", 0),
            "gemini_prompt_tokens": stats.get("prompt_tokens", 0),
            "gemini_output_tokens": stats.get("output_tokens", 0),
            "gemini_total_tokens": stats.get("total_tokens", 0),
        }
