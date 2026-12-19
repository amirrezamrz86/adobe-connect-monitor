"""
Phase 3: Strategy C Ultra-Frugal Gemini Audio Analyzer (Blind ASR + Local Matching).

- Strictly routes outbound requests through PROXY_URL (httpx[socks]).
- Blind verbatim Persian ASR micro-prompt (no student/neighbor names in prompt) to eliminate
  prompt-priming name hallucinations on lightweight models.
- Deterministic local matching in Python (`src.normalizer`) promotes verbatim transcripts
  to `name_call` / `neighbor_call` and rejects ungrounded `a=2` / `n=True` claims.
- Resilience: fast 1-retry + automatic failover from primary model (gemini-3.5-flash-lite)
  to fallback model (gemini-3.1-flash-lite) on HTTP 503/429/5xx or timeout.
- Pure-Python 15-second audio ring buffer (stdlib `wave` concatenation, zero ffmpeg).
- Pure-Python stdlib dataclasses (zero Pydantic/Rust dependency).
"""

from __future__ import annotations

import asyncio
import base64
import io
import json
import logging
import time
import wave
from collections import deque
from dataclasses import dataclass
from typing import Any

import httpx

from src.config import MonitorConfig
from src.detector import AlertCandidate
from src.normalizer import build_name_variants, match_name_in_text, normalize_persian

logger = logging.getLogger("ac_monitor.audio")

RETRYABLE_STATUS_CODES: frozenset[int] = frozenset({429, 500, 502, 503, 504})

ROLLCALL_SNIPPET_CUES: tuple[str, ...] = (
    "حضور",
    "غیاب",
    "حاضر",
    "لیست",
    "نظرسنجی",
    "میکروفون",
    "دست بالا",
    "عدد",
    "جواب بده",
    "صدات میاد",
)


@dataclass
class GeminiAudioVerdict:
    a: int
    t: str
    n: bool
    s: str = ""

    def model_dump(self) -> dict[str, Any]:
        return {"a": self.a, "t": self.t, "n": self.n, "s": self.s}

    @classmethod
    def model_validate_json(cls, raw_json: str) -> "GeminiAudioVerdict":
        data = json.loads(raw_json)
        if not isinstance(data, dict):
            raise ValueError("Expected JSON object for GeminiAudioVerdict")

        a_val = data.get("a")
        t_val = data.get("t")
        n_val = data.get("n")
        s_val = data.get("s", "")

        if isinstance(a_val, bool) or not isinstance(a_val, int) or not (0 <= a_val <= 2):
            raise ValueError(f"Invalid 'a' value: {a_val!r}")
        if not isinstance(t_val, str):
            raise ValueError(f"Invalid 't' value: {t_val!r}")
        if not isinstance(n_val, bool):
            raise ValueError(f"Invalid 'n' value: {n_val!r}")
        if not isinstance(s_val, str):
            raise ValueError(f"Invalid 's' value: {s_val!r}")

        return cls(a=a_val, t=t_val, n=n_val, s=s_val)


@dataclass
class AudioClip:
    ts: float
    data: bytes
    mime_type: str
    duration_sec: float


@dataclass
class AudioAnalysisOutcome:
    ok: bool
    model_used: str
    used_failover: bool
    latency_sec: float
    verdict: GeminiAudioVerdict | None
    alert: AlertCandidate | None
    prompt_tokens: int = 0
    output_tokens: int = 0
    total_tokens: int = 0
    error: str | None = None


class AudioRingBuffer:
    """In-memory 15-second audio ring buffer with pure-Python WAV stitching."""

    def __init__(self, max_seconds: float = 15.0) -> None:
        self.max_seconds = max_seconds
        self._clips: deque[AudioClip] = deque(maxlen=12)
        self._last_alert_clip: AudioClip | None = None

    def push(self, data: bytes, mime_type: str, duration_sec: float, now: float | None = None) -> None:
        ts = now if now is not None else time.monotonic()
        self._clips.append(AudioClip(ts=ts, data=data, mime_type=mime_type, duration_sec=duration_sec))
        self._prune(ts)

    def _prune(self, now: float) -> None:
        while len(self._clips) > 1:
            total_dur = sum(c.duration_sec for c in self._clips)
            oldest_age = now - self._clips[0].ts
            if total_dur > self.max_seconds or oldest_age > (self.max_seconds + 5.0):
                self._clips.popleft()
            else:
                break

    def snapshot_for_alert(self) -> AudioClip | None:
        """Captures and pins the latest stitched clip so [🎧 ارسال صدای آخر] always works."""
        clip = self.export_latest_clip()
        if clip is not None:
            self._last_alert_clip = clip
        return clip

    def get_clip_for_telegram(self) -> AudioClip | None:
        if self._last_alert_clip is not None:
            return self._last_alert_clip
        return self.export_latest_clip()

    def has_clip(self) -> bool:
        return self._last_alert_clip is not None or len(self._clips) > 0

    def export_latest_clip(self) -> AudioClip | None:
        if not self._clips:
            return None
        if len(self._clips) == 1:
            return self._clips[-1]

        wav_clips = [c for c in self._clips if c.mime_type == "audio/wav"]
        if len(wav_clips) == len(self._clips):
            stitched = _stitch_wav_clips(wav_clips)
            if stitched is not None:
                return stitched

        return self._clips[-1]


def _stitch_wav_clips(clips: list[AudioClip]) -> AudioClip | None:
    """Concatenates PCM frames from WAV clips sharing identical audio parameters."""
    params = None
    pcm_chunks: list[bytes] = []
    total_dur = 0.0

    for clip in clips:
        try:
            with wave.open(io.BytesIO(clip.data), "rb") as wf:
                cur_params = (wf.getnchannels(), wf.getsampwidth(), wf.getframerate())
                if params is None:
                    params = cur_params
                elif cur_params != params:
                    return None
                pcm_chunks.append(wf.readframes(wf.getnframes()))
                total_dur += clip.duration_sec
        except Exception:
            return None

    if params is None or not pcm_chunks:
        return None

    out_buf = io.BytesIO()
    with wave.open(out_buf, "wb") as out_wf:
        out_wf.setnchannels(params[0])
        out_wf.setsampwidth(params[1])
        out_wf.setframerate(params[2])
        out_wf.writeframes(b"".join(pcm_chunks))

    return AudioClip(
        ts=clips[-1].ts,
        data=out_buf.getvalue(),
        mime_type="audio/wav",
        duration_sec=round(total_dur, 2),
    )


class GeminiAudioAnalyzer:
    def __init__(
        self,
        config: MonitorConfig,
        client: httpx.AsyncClient | None = None,
    ) -> None:
        self.config = config
        self._owns_client = client is None
        self._client: httpx.AsyncClient | None = client

        self.target_fa_variants = build_name_variants(config.target_names_fa)
        self.target_fg_variants = build_name_variants(config.target_names_finglish)
        self.neighbor_fa_variants = build_name_variants(config.neighbor_names_fa)

        self.ring_buffer = AudioRingBuffer(max_seconds=config.audio_ring_buffer_sec)
        self.prompt_text = self.build_micro_prompt()

        self.chunks_analyzed: int = 0
        self.chunks_failed: int = 0
        self.failovers: int = 0
        self.prompt_tokens: int = 0
        self.output_tokens: int = 0
        self.total_tokens: int = 0

    @property
    def is_configured(self) -> bool:
        return bool(self.config.gemini_api_key)

    def stats(self) -> dict[str, int]:
        return {
            "chunks_analyzed": self.chunks_analyzed,
            "chunks_failed": self.chunks_failed,
            "failovers": self.failovers,
            "prompt_tokens": self.prompt_tokens,
            "output_tokens": self.output_tokens,
            "total_tokens": self.total_tokens,
        }

    def build_micro_prompt(self) -> str:
        """
        Blind verbatim Persian ASR + attendance classifier (37 words).
        Intentionally omits student/neighbor names to prevent prompt-priming hallucinations.
        """
        return (
            "Persian class audio. Transcribe spoken Persian verbatim in s (max 20 words, '' if unclear; never invent names). "
            "Classify: a=0(normal lecture/Q&A), a=1(ONLY attendance/roll-call, reading student names, poll, or chat/mic check). "
            "t='none' if a=0 else 'roll_call'|'spot_check'|'chat_prompt'. Always n=false."
        )


    async def start(self) -> None:
        if self._client is None:
            self._client = httpx.AsyncClient(
                proxy=self.config.proxy_url,
                timeout=self.config.audio_request_timeout_sec,
            )

    async def close(self) -> None:
        if self._owns_client and self._client is not None:
            await self._client.aclose()
            self._client = None

    async def _call_model(
        self,
        model: str,
        audio_b64: str,
        mime_type: str,
    ) -> tuple[bool, int | None, dict[str, Any] | str]:
        if self._client is None:
            await self.start()
        assert self._client is not None

        url = f"https://generativelanguage.googleapis.com/v1beta/models/{model}:generateContent"
        payload = {
            "contents": [
                {
                    "role": "user",
                    "parts": [
                        {"inlineData": {"mimeType": mime_type, "data": audio_b64}},
                        {"text": self.prompt_text},
                    ],
                }
            ],
            "generationConfig": {
                "temperature": 0.0,
                "responseMimeType": "application/json",
                "responseSchema": {
                    "type": "OBJECT",
                    "properties": {
                        "s": {"type": "STRING"},
                        "a": {"type": "INTEGER"},
                        "t": {"type": "STRING"},
                        "n": {"type": "BOOLEAN"},
                    },
                    "required": ["s", "a", "t", "n"],
                },
                "maxOutputTokens": 256,
            },
        }

        try:
            resp = await self._client.post(
                url,
                headers={
                    "x-goog-api-key": self.config.gemini_api_key,
                    "Content-Type": "application/json",
                },
                json=payload,
            )
            if resp.status_code == 200:
                return True, 200, resp.json()
            return False, resp.status_code, resp.text[:400]
        except httpx.TimeoutException as exc:
            return False, 408, f"Timeout: {exc}"
        except httpx.HTTPError as exc:
            return False, None, f"{type(exc).__name__}: {exc}"

    def _apply_guards(self, verdict: GeminiAudioVerdict) -> GeminiAudioVerdict:
        """
        Deterministic post-inference guardrails:
        1. Local phonetic target match on verbatim transcript `s` -> promotes to a=2, n=True.
        2. Local phonetic neighbor match on `s` -> promotes to a=2, t='neighbor_call'.
        3. Rejects any ungrounded a=2 / n=True / name_call / neighbor_call claim whose
           transcript does not actually match target or configured neighbors.
        4. Rejects a>0 alerts with empty transcripts.
        """
        snippet = (verdict.s or "").strip()

        if snippet and (self.target_fa_variants or self.target_fg_variants):
            hit_target, _, _ = match_name_in_text(
                snippet,
                self.target_fa_variants,
                self.target_fg_variants,
                fa_threshold=84.0,
                fg_threshold=83.0,
            )
            if hit_target:
                return GeminiAudioVerdict(a=2, t="name_call", n=True, s=snippet)

        if snippet and self.neighbor_fa_variants:
            nb_hit, _, _ = match_name_in_text(
                snippet,
                self.neighbor_fa_variants,
                [],
                fa_threshold=80.0,
            )
            if nb_hit:
                return GeminiAudioVerdict(a=2, t="neighbor_call", n=False, s=snippet)

        # Ungrounded level-2 or name claim (neither target nor neighbor matched in transcript)
        if verdict.a == 2 or verdict.n or verdict.t in ("name_call", "neighbor_call"):
            norm_s = normalize_persian(snippet)
            if snippet and any(cue in norm_s for cue in ROLLCALL_SNIPPET_CUES):
                return GeminiAudioVerdict(a=1, t="roll_call", n=False, s=snippet)
            return GeminiAudioVerdict(a=0, t="none", n=False, s="")

        if verdict.a == 0 or not snippet:
            return GeminiAudioVerdict(a=0, t="none", n=False, s="")

        clean_t = verdict.t if verdict.t in ("roll_call", "spot_check", "chat_prompt") else "roll_call"
        return GeminiAudioVerdict(a=1, t=clean_t, n=False, s=snippet)

    def _verdict_to_alert(
        self,
        verdict: GeminiAudioVerdict,
        chat_fusion_summary: str | None = None,
    ) -> AlertCandidate | None:
        if verdict.a == 0:
            return None

        snippet = verdict.s or "(تشخیص صوتی حضور و غیاب)"
        fusion_suffix = f" | هم‌زمانی چت: {chat_fusion_summary}" if chat_fusion_summary else ""

        if verdict.a == 2:
            if verdict.n or verdict.t == "name_call":
                return AlertCandidate(
                    severity="CRITICAL",
                    category="audio_name_call",
                    title="اسمتون صدا زده شد",
                    evidence=f"«{snippet}»{fusion_suffix}",
                    action_hint="فوری میکروفون را باز کنید یا «حاضر» در چت بفرستید!",
                    bypasses_cooldown=True,
                )
            return AlertCandidate(
                severity="CRITICAL",
                category="audio_neighbor_call",
                title="نفر قبلی لیست صدا زده شد (صدا)",
                evidence=f"«{snippet}»{fusion_suffix}",
                action_hint="احتمالا نوبت اسم شماست — فوری آماده پاسخ‌گویی باشید!",
                bypasses_cooldown=True,
            )

        title = "حضور و غیاب صوتی (تایید با چت)" if chat_fusion_summary else "حضور و غیاب صوتی / بررسی حضور"
        return AlertCandidate(
            severity="HIGH",
            category=f"audio_{verdict.t}",
            title=title,
            evidence=f"«{snippet}»{fusion_suffix}",
            action_hint="گوش به زنگ باشید یا چت کلاس را چک کنید — استاد در حال بررسی حضور است.",
            bypasses_cooldown=False,
        )

    async def analyze_chunk(
        self,
        audio_bytes: bytes,
        mime_type: str = "audio/wav",
        duration_sec: float = 3.5,
        chat_fusion_summary: str | None = None,
    ) -> AudioAnalysisOutcome:
        self.ring_buffer.push(audio_bytes, mime_type, duration_sec)

        if not self.is_configured:
            return AudioAnalysisOutcome(
                ok=False,
                model_used=self.config.gemini_audio_model,
                used_failover=False,
                latency_sec=0.0,
                verdict=None,
                alert=None,
                error="GEMINI_API_KEY is not configured in .env",
            )

        audio_b64 = base64.b64encode(audio_bytes).decode("ascii")
        primary = self.config.gemini_audio_model
        fallback = self.config.gemini_audio_fallback_model

        t0 = time.perf_counter()
        model_used = primary
        used_failover = False

        ok, status_code, body = await self._call_model(primary, audio_b64, mime_type)

        should_retry = (not ok) and (
            status_code in RETRYABLE_STATUS_CODES or status_code in (408, None)
        )
        if should_retry:
            target_retry_model = fallback if (fallback and fallback != primary) else primary
            used_failover = target_retry_model != primary
            if used_failover:
                self.failovers += 1
            logger.warning(
                "Primary audio model '%s' failed (status=%s). Retrying on '%s'...",
                primary,
                status_code,
                target_retry_model,
            )
            await asyncio.sleep(0.35)
            model_used = target_retry_model
            ok, status_code, body = await self._call_model(target_retry_model, audio_b64, mime_type)

        latency_sec = round(time.perf_counter() - t0, 3)

        if not ok or not isinstance(body, dict):
            self.chunks_failed += 1
            return AudioAnalysisOutcome(
                ok=False,
                model_used=model_used,
                used_failover=used_failover,
                latency_sec=latency_sec,
                verdict=None,
                alert=None,
                error=f"HTTP {status_code}: {body}",
            )

        usage = body.get("usageMetadata") or {}
        p_tok = int(usage.get("promptTokenCount") or 0)
        o_tok = int(usage.get("candidatesTokenCount") or 0)
        t_tok = int(usage.get("totalTokenCount") or (p_tok + o_tok))

        self.chunks_analyzed += 1
        self.prompt_tokens += p_tok
        self.output_tokens += o_tok
        self.total_tokens += t_tok

        raw_text = ""
        candidates = body.get("candidates") or []
        if candidates:
            parts = candidates[0].get("content", {}).get("parts", [])
            raw_text = "".join(p.get("text", "") for p in parts if "text" in p).strip()

        try:
            raw_verdict = GeminiAudioVerdict.model_validate_json(raw_text)
        except Exception as exc:
            self.chunks_failed += 1
            return AudioAnalysisOutcome(
                ok=False,
                model_used=model_used,
                used_failover=used_failover,
                latency_sec=latency_sec,
                verdict=None,
                alert=None,
                prompt_tokens=p_tok,
                output_tokens=o_tok,
                total_tokens=t_tok,
                error=f"JSON parse failed: {exc} (raw={raw_text[:120]})",
            )

        guarded = self._apply_guards(raw_verdict)
        logger.info(
            "Audio [%s | %.1fs | %d tok]: a=%d t=%s | heard=%r",
            model_used,
            duration_sec,
            t_tok,
            guarded.a,
            guarded.t,
            raw_verdict.s,
        )
        alert = self._verdict_to_alert(guarded, chat_fusion_summary=chat_fusion_summary)

        if alert is not None:
            self.ring_buffer.snapshot_for_alert()

        return AudioAnalysisOutcome(
            ok=True,
            model_used=model_used,
            used_failover=used_failover,
            latency_sec=latency_sec,
            verdict=guarded,
            alert=alert,
            prompt_tokens=p_tok,
            output_tokens=o_tok,
            total_tokens=t_tok,
        )
