"""
Offline Phase 3 Unit Tests (0 real Gemini API calls).

Uses httpx.MockTransport + FakeClock to deterministically verify:
- Disarmed audio drop (0 HTTP calls, 0 tokens)
- HTTP 503 primary -> fallback model failover + token accounting
- Strict neighbor_call guard (empty neighbors vs. matched neighbors)
- Auto-disarm safety timeout & weak-signal auto-arm cooldown
- Alert severity mapping (a=0/1/2), local phonetic rescue, and 15s WAV ring buffer stitching
"""

from __future__ import annotations

import asyncio
import base64
import io
import json
import struct
import wave

import httpx

from src.audio_analyzer import AudioRingBuffer, GeminiAudioAnalyzer
from src.config import MonitorConfig
from src.detector import AttendanceDetector, ClientEvent
from src.server import MonitorServer
from src.state_machine import AlertStateMachine


class FakeClock:
    def __init__(self, start: float = 1000.0) -> None:
        self.t = start

    def __call__(self) -> float:
        return self.t

    def advance(self, seconds: float) -> None:
        self.t += seconds


def make_test_wav(duration_sec: float = 1.0, sample_rate: int = 16000) -> bytes:
    n = int(duration_sec * sample_rate)
    buf = io.BytesIO()
    with wave.open(buf, "wb") as wf:
        wf.setnchannels(1)
        wf.setsampwidth(2)
        wf.setframerate(sample_rate)
        wf.writeframes(struct.pack(f"<{n}h", *([500] * n)))
    return buf.getvalue()


def make_config(neighbors: list[str] | None = None) -> MonitorConfig:
    return MonitorConfig(
        telegram_bot_token="test:token",
        telegram_chat_id="12345",
        gemini_api_key="fake-gemini-key",
        gemini_audio_model="gemini-3.5-flash-lite",
        gemini_audio_fallback_model="gemini-3.1-flash-lite",
        target_names_fa=["امیررضا مرزانی"],
        target_names_finglish=["amirreza marzani"],
        neighbor_names_fa=neighbors or [],
        audio_arm_timeout_minutes=20.0,
        auto_arm_on_weak_signal=True,
        auto_arm_duration_sec=120.0,
        auto_arm_cooldown_sec=300.0,
    )


def gemini_ok_json(verdict: dict, prompt_tokens: int = 180, output_tokens: int = 30) -> dict:
    return {
        "candidates": [
            {
                "content": {
                    "parts": [{"text": json.dumps(verdict, ensure_ascii=False)}],
                }
            }
        ],
        "usageMetadata": {
            "promptTokenCount": prompt_tokens,
            "candidatesTokenCount": output_tokens,
            "totalTokenCount": prompt_tokens + output_tokens,
        },
    }


def test_disarmed_audio_chunk_drops_with_zero_api_calls() -> None:
    calls: list[str] = []

    def handler(request: httpx.Request) -> httpx.Response:
        calls.append(str(request.url))
        return httpx.Response(200, json=gemini_ok_json({"a": 1, "t": "roll_call", "n": False, "s": "حضور"}))

    async def _run() -> None:
        cfg = make_config()
        client = httpx.AsyncClient(transport=httpx.MockTransport(handler))
        analyzer = GeminiAudioAnalyzer(cfg, client=client)
        sm = AlertStateMachine(audio_arm_timeout_minutes=20.0)
        det = AttendanceDetector(cfg)

        class DummyTelegram:
            async def send_alert(self, _alert) -> bool:
                return True

        server = MonitorServer(cfg, det, sm, DummyTelegram(), analyzer)  # type: ignore[arg-type]

        assert sm.audio_armed is False
        wav_b64 = base64.b64encode(make_test_wav(1.5)).decode("ascii")
        await server._process_audio_chunk({"mime_type": "audio/wav", "duration_sec": 1.5, "data_b64": wav_b64})

        assert calls == []
        assert analyzer.chunks_analyzed == 0
        assert analyzer.total_tokens == 0
        await client.aclose()

    asyncio.run(_run())


def test_http_503_triggers_failover_from_primary_to_fallback_model() -> None:
    requested_urls: list[str] = []

    def handler(request: httpx.Request) -> httpx.Response:
        url = str(request.url)
        requested_urls.append(url)
        if "gemini-3.5-flash-lite" in url:
            return httpx.Response(503, text='{"error":{"code":503,"status":"UNAVAILABLE"}}')
        return httpx.Response(
            200,
            json=gemini_ok_json({"a": 1, "t": "roll_call", "n": False, "s": "بچه‌ها حضور و غیاب کنیم"}, 190, 32),
        )

    async def _run() -> None:
        cfg = make_config()
        client = httpx.AsyncClient(transport=httpx.MockTransport(handler))
        analyzer = GeminiAudioAnalyzer(cfg, client=client)

        outcome = await analyzer.analyze_chunk(make_test_wav(2.0), "audio/wav", 2.0)

        assert outcome.ok is True
        assert outcome.used_failover is True
        assert outcome.model_used == "gemini-3.1-flash-lite"
        assert len(requested_urls) == 2
        assert "gemini-3.5-flash-lite" in requested_urls[0]
        assert "gemini-3.1-flash-lite" in requested_urls[1]
        assert analyzer.failovers == 1
        assert analyzer.chunks_analyzed == 1
        assert analyzer.total_tokens == 222
        assert outcome.alert is not None
        assert outcome.alert.severity == "HIGH"
        assert outcome.alert.bypasses_cooldown is False
        await client.aclose()

    asyncio.run(_run())


def test_strict_neighbor_call_guard_blocks_unconfigured_and_allows_matched() -> None:
    async def _run() -> None:
        def handler_empty(_req: httpx.Request) -> httpx.Response:
            return httpx.Response(
                200,
                json=gemini_ok_json({"a": 2, "t": "neighbor_call", "n": False, "s": "آقای رضایی چی پرسیدن"}),
            )

        client1 = httpx.AsyncClient(transport=httpx.MockTransport(handler_empty))
        analyzer_empty = GeminiAudioAnalyzer(make_config(neighbors=[]), client=client1)
        out1 = await analyzer_empty.analyze_chunk(make_test_wav(1.5), "audio/wav", 1.5)
        assert out1.ok is True
        assert out1.verdict is not None and out1.verdict.a == 0
        assert out1.alert is None
        await client1.aclose()

        def handler_matched(_req: httpx.Request) -> httpx.Response:
            return httpx.Response(
                200,
                json=gemini_ok_json({"a": 2, "t": "neighbor_call", "n": False, "s": "آقای مرادی حاضر هستید؟"}),
            )

        client2 = httpx.AsyncClient(transport=httpx.MockTransport(handler_matched))
        analyzer_nb = GeminiAudioAnalyzer(make_config(neighbors=["مرادی"]), client=client2)
        out2 = await analyzer_nb.analyze_chunk(make_test_wav(1.5), "audio/wav", 1.5)
        assert out2.ok is True
        assert out2.verdict is not None and out2.verdict.a == 2 and out2.verdict.t == "neighbor_call"
        assert out2.alert is not None
        assert out2.alert.severity == "CRITICAL"
        assert out2.alert.category == "audio_neighbor_call"
        assert out2.alert.bypasses_cooldown is True
        await client2.aclose()

    asyncio.run(_run())


def test_alert_severity_mapping_and_local_phonetic_name_rescue() -> None:
    responses = iter(
        [
            gemini_ok_json({"a": 0, "t": "none", "n": False, "s": ""}),
            gemini_ok_json({"a": 1, "t": "roll_call", "n": False, "s": "دوستان حاضر بزنید"}),
            gemini_ok_json({"a": 2, "t": "name_call", "n": True, "s": "آقای امیررضا مرزانی"}),
            gemini_ok_json({"a": 1, "t": "roll_call", "n": False, "s": "آقای مرذانی میکروفون"}),
        ]
    )

    def handler(_req: httpx.Request) -> httpx.Response:
        return httpx.Response(200, json=next(responses))

    async def _run() -> None:
        client = httpx.AsyncClient(transport=httpx.MockTransport(handler))
        analyzer = GeminiAudioAnalyzer(make_config(), client=client)

        assert len(analyzer.prompt_text.split()) <= 50

        o0 = await analyzer.analyze_chunk(make_test_wav(1.0), "audio/wav", 1.0)
        assert o0.alert is None

        o1 = await analyzer.analyze_chunk(
            make_test_wav(1.0),
            "audio/wav",
            1.0,
            chat_fusion_summary="2 دانشجو در چت: حاضر",
        )
        assert o1.alert is not None and o1.alert.severity == "HIGH" and o1.alert.bypasses_cooldown is False
        assert "تایید با چت" in o1.alert.title

        o2 = await analyzer.analyze_chunk(make_test_wav(1.0), "audio/wav", 1.0)
        assert o2.alert is not None and o2.alert.severity == "CRITICAL" and o2.alert.bypasses_cooldown is True
        assert o2.alert.category == "audio_name_call"

        o3 = await analyzer.analyze_chunk(make_test_wav(1.0), "audio/wav", 1.0)
        assert o3.alert is not None and o3.alert.severity == "CRITICAL" and o3.alert.category == "audio_name_call"
        assert o3.verdict is not None and o3.verdict.a == 2 and o3.verdict.n is True

        await client.aclose()

    asyncio.run(_run())


def test_auto_disarm_timeout_and_weak_signal_auto_arm_cooldown() -> None:
    clock = FakeClock(5000.0)
    sm = AlertStateMachine(
        audio_arm_timeout_minutes=20.0,
        auto_arm_on_weak_signal=True,
        auto_arm_duration_sec=120.0,
        auto_arm_cooldown_sec=300.0,
        now_fn=clock,
    )

    sm.arm_audio(reason="دستی")
    assert sm.audio_armed is True
    clock.advance(1199.0)
    assert sm.check_audio_timeout() is None
    assert sm.audio_armed is True

    clock.advance(2.0)
    timeout_alert = sm.check_audio_timeout()
    assert timeout_alert is not None
    assert timeout_alert.category == "audio_auto_disarmed"
    assert sm.audio_armed is False
    assert sm.check_audio_timeout() is None

    arm_alert = sm.try_auto_arm("2 دانشجو «حاضر» فرستادند")
    assert arm_alert is not None and arm_alert.category == "audio_auto_armed"
    assert sm.audio_armed is True
    assert sm.audio_remaining_sec() == 120

    clock.advance(121.0)
    assert sm.check_audio_timeout() is not None
    assert sm.audio_armed is False
    assert sm.try_auto_arm("نشانه ضعیف دیگر در زمان کول‌داون") is None

    clock.advance(301.0)
    arm_alert_2 = sm.try_auto_arm("نشانه ضعیف جدید بعد از کول‌داون")
    assert arm_alert_2 is not None and sm.audio_armed is True


def test_detector_emits_weak_signal_on_student_attendance_mention() -> None:
    det = AttendanceDetector(make_config())
    alerts = det.process_event(
        ClientEvent(
            type="chat_message",
            payload={"sender": "Yalda Pahlavani", "text": "ostad barghamoon mire mishe hozooram ro bezanid"},
        ),
        now=10.0,
    )
    assert alerts == []
    weak = det.consume_weak_signal()
    assert weak is not None and "hozur" in weak
    assert det.consume_weak_signal() is None


def test_wav_ring_buffer_stitches_pure_python_clips() -> None:
    rb = AudioRingBuffer(max_seconds=15.0)
    rb.push(make_test_wav(2.0), "audio/wav", 2.0, now=100.0)
    rb.push(make_test_wav(2.5), "audio/wav", 2.5, now=103.0)

    clip = rb.snapshot_for_alert()
    assert clip is not None
    assert clip.mime_type == "audio/wav"
    assert clip.duration_sec == 4.5

    with wave.open(io.BytesIO(clip.data), "rb") as wf:
        assert wf.getnchannels() == 1
        assert wf.getframerate() == 16000
        assert wf.getnframes() == int(4.5 * 16000)
