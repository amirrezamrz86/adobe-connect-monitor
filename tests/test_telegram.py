"""Offline unit tests for Persian Telegram formatting, HTML escaping, and inline buttons."""

from src.audio_analyzer import AudioClip
from src.config import MonitorConfig
from src.detector import AlertCandidate
from src.state_machine import AlertStateMachine
from src.telegram_bot import TelegramBot


def make_bot(with_clip: bool = False) -> tuple[TelegramBot, AlertStateMachine]:
    cfg = MonitorConfig(
        telegram_bot_token="test:token",
        telegram_chat_id="12345",
    )
    sm = AlertStateMachine()
    clip = AudioClip(ts=1.0, data=b"RIFF", mime_type="audio/wav", duration_sec=3.0) if with_clip else None
    bot = TelegramBot(
        config=cfg,
        state_machine=sm,
        hosts_count_fn=lambda: 1,
        audio_stats_fn=lambda: {
            "chunks_analyzed": 2,
            "chunks_failed": 0,
            "failovers": 1,
            "prompt_tokens": 350,
            "output_tokens": 60,
            "total_tokens": 410,
        },
        get_clip_fn=lambda: clip,
    )
    return bot, sm


def test_alert_html_is_persian_and_escapes_untrusted_html() -> None:
    bot, _ = make_bot()
    alert = AlertCandidate(
        severity="CRITICAL",
        category="direct_name",
        title="اسمتون در چت نوشته شد",
        evidence="استاد <script> & تست",
        action_hint="فوری پاسخ دهید!",
        bypasses_cooldown=True,
    )
    rendered = bot.format_alert_html(alert)
    assert "🚨 <b>فوری — اسمتون در چت نوشته شد</b>" in rendered
    assert "&lt;script&gt; &amp; تست" in rendered
    assert "<script>" not in rendered
    assert "<b>جزئیات:</b>" in rendered
    assert "<b>اقدام:</b>" in rendered


def test_watchdog_alert_uses_warning_header() -> None:
    bot, _ = make_bot()
    alert = AlertCandidate(
        severity="CRITICAL",
        category="watchdog_disconnected",
        title="قطع اتصال مانیتور",
        evidence="بیش از 25 ثانیه سیگنال دریافت نشد",
        action_hint="تب کلاس را چک کنید!",
        bypasses_cooldown=True,
    )
    rendered = bot.format_alert_html(alert)
    assert "⚠️ <b>هشدار — قطع اتصال مانیتور</b>" in rendered


def test_inline_keyboard_persian_labels_preserve_callback_data() -> None:
    bot, sm = make_bot(with_clip=True)

    kb_disarmed = bot._build_inline_keyboard(include_clip_btn=True)
    rows = kb_disarmed["inline_keyboard"]
    assert rows[0][0] == {"text": "✅ تایید / سکوت ۳ دقیقه", "callback_data": "cb:ack"}
    assert rows[0][1] == {"text": "⏸️ سکوت ۱۵ دقیقه", "callback_data": "cb:mute15"}
    assert rows[1][0] == {"text": "📊 وضعیت", "callback_data": "cb:status"}
    assert rows[1][1] == {"text": "🎙️ فعال‌سازی صدا", "callback_data": "cb:arm_audio"}
    assert rows[2][0] == {"text": "🎧 ارسال صدای آخر", "callback_data": "cb:send_clip"}

    sm.arm_audio(reason="دستی")
    kb_armed = bot._build_inline_keyboard(include_clip_btn=False)
    assert kb_armed["inline_keyboard"][1][1] == {"text": "🔇 غیرفعال‌سازی صدا", "callback_data": "cb:disarm_audio"}
    assert len(kb_armed["inline_keyboard"]) == 2


def test_status_html_renders_persian_summary_for_disarmed_and_armed() -> None:
    bot, sm = make_bot()
    status_off = bot.format_status_html()
    assert "📊 <b>وضعیت مانیتور ادوبی کانکت</b>" in status_off
    assert "🔇 <b>غیرفعال</b>" in status_off
    assert "<code>410</code>" in status_off

    sm.arm_audio(duration_sec=600, reason="دستی")
    status_on = bot.format_status_html()
    assert "🎙️ <b>فعال</b>" in status_on
    assert "دستی" in status_on
