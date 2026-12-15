"""
Phase 1 — Spike 3: Ultra-Frugal Gemini Persian Audio Benchmark.

Tests Strategy C (micro-JSON audio classification) through optional PROXY_URL
and prints exact token counts, latency stats, and Persian roll-call detection output.
"""

from __future__ import annotations

import argparse
import asyncio
import base64
import json
import math
import os
import statistics
import struct
import sys
import time
import wave
from pathlib import Path
from typing import Any

# Ensure Windows PowerShell stdout/stderr handle Persian UTF-8 and emojis cleanly
if hasattr(sys.stdout, "reconfigure"):
    sys.stdout.reconfigure(encoding="utf-8", errors="replace")
if hasattr(sys.stderr, "reconfigure"):
    sys.stderr.reconfigure(encoding="utf-8", errors="replace")

import httpx
from dotenv import load_dotenv
from pydantic import BaseModel, Field

MIME_BY_EXT: dict[str, str] = {
    ".wav": "audio/wav",
    ".mp3": "audio/mpeg",
    ".ogg": "audio/ogg",
    ".opus": "audio/ogg",
    ".m4a": "audio/mp4",
    ".mp4": "audio/mp4",
    ".webm": "audio/webm",
    ".flac": "audio/flac",
    ".aac": "audio/aac",
}

MAX_INLINE_BYTES = 18 * 1024 * 1024  # Safe ceiling under 20 MB inline limit


class AttendanceDetection(BaseModel):
    a: int = Field(..., ge=0, le=2, description="0=normal, 1=roll_call/check, 2=target/neighbor name")
    t: str = Field(..., description="none | roll_call | name_call | neighbor_call | spot_check | chat_prompt")
    n: bool = Field(..., description="True if target student name or phonetic variant was heard")
    s: str = Field(..., description="Short Persian snippet (empty string when a=0)")


def normalize_proxy_url(raw_proxy: str | None) -> str | None:
    if not raw_proxy or not raw_proxy.strip():
        return None
    proxy = raw_proxy.strip()
    # httpx + socksio expects socks5:// (DNS is resolved remotely by default)
    if proxy.lower().startswith("socks5h://"):
        proxy = "socks5://" + proxy[len("socks5h://") :]
    return proxy


def generate_silence_wav(path: Path, duration_sec: float = 3.0, sample_rate: int = 16000) -> Path:
    """Generates a tiny 16kHz mono 16-bit WAV with soft noise to test API & token overhead."""
    path.parent.mkdir(parents=True, exist_ok=True)
    num_frames = int(duration_sec * sample_rate)
    # Very quiet low-amplitude sine wave (-40 dBFS) so it is a valid non-zero audio clip
    samples = [int(300 * math.sin(2 * math.pi * 440 * i / sample_rate)) for i in range(num_frames)]
    with wave.open(str(path), "wb") as wf:
        wf.setnchannels(1)
        wf.setsampwidth(2)
        wf.setframerate(sample_rate)
        wf.writeframes(struct.pack(f"<{num_frames}h", *samples))
    return path


def inspect_wav_metrics(path: Path) -> dict[str, Any]:
    """Pure-Python WAV duration & RMS energy check (zero ML / zero audioop dependency)."""
    if path.suffix.lower() != ".wav":
        return {"duration_sec": None, "rms": None}
    try:
        with wave.open(str(path), "rb") as wf:
            n_channels = wf.getnchannels()
            sampwidth = wf.getsampwidth()
            framerate = wf.getframerate()
            n_frames = wf.getnframes()
            duration_sec = round(n_frames / float(framerate), 2) if framerate else None
            raw = wf.readframes(n_frames)
        rms = None
        if sampwidth == 2 and raw:
            total_samples = len(raw) // 2
            values = struct.unpack(f"<{total_samples}h", raw)
            sum_sq = sum((v / 32768.0) ** 2 for v in values)
            rms = round(math.sqrt(sum_sq / total_samples), 4)
        return {
            "duration_sec": duration_sec,
            "channels": n_channels,
            "sample_rate": framerate,
            "rms": rms,
        }
    except Exception as exc:
        return {"duration_sec": None, "rms": None, "wav_inspect_error": str(exc)}


def build_prompt(target_fa: str, target_finglish: str, neighbors_fa: str) -> str:
    neighbors_part = f"Alphabetical predecessor names to watch: {neighbors_fa}." if neighbors_fa else ""
    return (
        "You monitor a Persian university lecture audio clip (3-10s) for attendance checks. "
        f"Target student name: '{target_fa}' (Finglish/phonetic: '{target_finglish}'). "
        f"{neighbors_part} "
        "Return ONLY compact JSON matching the schema:\n"
        "- a: 0 if normal lecture/unrelated talk; 1 if professor announces roll call, attendance, poll, "
        "chat verification ('عدد ۱', 'حاضر بزنید', 'دست بالا'), or generic cold-call ('یه نفر جواب بده'); "
        "2 if target student's name (or phonetic variant) OR an alphabetical predecessor name is called.\n"
        "- t: one of 'none', 'roll_call', 'name_call', 'neighbor_call', 'spot_check', 'chat_prompt'.\n"
        "- n: true ONLY if target student's name/variant was spoken, else false.\n"
        "- s: exact short Persian transcript snippet (max 8 words) ONLY when a>0; empty string '' when a=0."
    )


async def run_single_inference(
    client: httpx.AsyncClient,
    api_key: str,
    model: str,
    audio_b64: str,
    mime_type: str,
    prompt_text: str,
) -> dict[str, Any]:
    url = f"https://generativelanguage.googleapis.com/v1beta/models/{model}:generateContent"
    payload = {
        "contents": [
            {
                "role": "user",
                "parts": [
                    {
                        "inlineData": {
                            "mimeType": mime_type,
                            "data": audio_b64,
                        }
                    },
                    {"text": prompt_text},
                ],
            }
        ],
        "generationConfig": {
            "responseMimeType": "application/json",
            "responseSchema": {
                "type": "OBJECT",
                "properties": {
                    "a": {"type": "INTEGER"},
                    "t": {"type": "STRING"},
                    "n": {"type": "BOOLEAN"},
                    "s": {"type": "STRING"},
                },
                "required": ["a", "t", "n", "s"],
            },
            "maxOutputTokens": 96,
        },
    }

    t0 = time.perf_counter()
    resp = await client.post(
        url,
        headers={
            "x-goog-api-key": api_key,
            "Content-Type": "application/json",
        },
        json=payload,
    )
    elapsed = round(time.perf_counter() - t0, 3)

    if resp.status_code != 200:
        return {
            "ok": False,
            "status_code": resp.status_code,
            "latency_sec": elapsed,
            "error": resp.text[:600],
        }

    data = resp.json()
    usage = data.get("usageMetadata", {})
    raw_text = ""
    candidates = data.get("candidates") or []
    if candidates:
        parts = candidates[0].get("content", {}).get("parts", [])
        raw_text = "".join(p.get("text", "") for p in parts if "text" in p).strip()

    parsed: dict[str, Any] | None = None
    parse_error: str | None = None
    try:
        validated = AttendanceDetection.model_validate_json(raw_text)
        parsed = validated.model_dump()
    except Exception as exc:
        parse_error = str(exc)

    modality_tokens: dict[str, int] = {}
    for detail in usage.get("promptTokensDetails", []):
        mod = detail.get("modality", "UNKNOWN")
        modality_tokens[mod] = detail.get("tokenCount", 0)

    return {
        "ok": True,
        "status_code": resp.status_code,
        "latency_sec": elapsed,
        "parsed": parsed,
        "raw_text": raw_text,
        "parse_error": parse_error,
        "usage": {
            "prompt_tokens": usage.get("promptTokenCount"),
            "modality_breakdown": modality_tokens,
            "output_tokens": usage.get("candidatesTokenCount"),
            "thoughts_tokens": usage.get("thoughtsTokenCount", 0),
            "total_tokens": usage.get("totalTokenCount"),
        },
    }


async def main() -> int:
    load_dotenv()

    parser = argparse.ArgumentParser(description="Phase 1 Spike 3: Gemini Persian Audio Benchmark")
    parser.add_argument("--audio", type=str, help="Path to local Persian audio clip (.wav/.mp3/.ogg/.m4a/.webm)")
    parser.add_argument(
        "--generate-silence-test",
        action="store_true",
        help="Generate and test a 3s synthetic WAV (connectivity + baseline token check)",
    )
    parser.add_argument("--model", type=str, default=os.getenv("GEMINI_MODEL", "gemini-3.5-flash-lite"))
    parser.add_argument("--runs", type=int, default=1, help="Number of runs for latency measurement")
    parser.add_argument("--target-name-fa", type=str, default=os.getenv("TARGET_NAME_FA", "علی رضایی"))
    parser.add_argument("--target-name-finglish", type=str, default=os.getenv("TARGET_NAME_FINGLISH", "ali rezaei"))
    parser.add_argument("--neighbors-fa", type=str, default=os.getenv("NEIGHBOR_NAMES_FA", ""))
    args = parser.parse_args()

    api_key = (os.getenv("GEMINI_API_KEY") or "").strip()
    if not api_key or api_key == "your_gemini_api_key_here":
        print("ERROR: Set GEMINI_API_KEY in your .env file first.")
        return 1

    if args.generate_silence_test:
        audio_path = generate_silence_wav(Path("samples/silence_3s.wav"), duration_sec=3.0)
        print(f"Generated synthetic 3s test WAV: {audio_path}")
    elif args.audio:
        audio_path = Path(args.audio)
    else:
        print("ERROR: Provide --audio <path_to_file> OR --generate-silence-test")
        return 1

    if not audio_path.exists():
        print(f"ERROR: Audio file not found: {audio_path}")
        return 1

    mime_type = MIME_BY_EXT.get(audio_path.suffix.lower())
    if not mime_type:
        print(f"ERROR: Unsupported audio extension '{audio_path.suffix}'. Supported: {', '.join(MIME_BY_EXT)}")
        return 1

    audio_bytes = audio_path.read_bytes()
    if len(audio_bytes) > MAX_INLINE_BYTES:
        print(f"ERROR: File size {len(audio_bytes)} bytes exceeds 18 MB inline test cap. Use a 3-15s clip.")
        return 1

    wav_info = inspect_wav_metrics(audio_path)
    audio_b64 = base64.b64encode(audio_bytes).decode("ascii")
    prompt_text = build_prompt(args.target_name_fa, args.target_name_finglish, args.neighbors_fa)
    proxy_url = normalize_proxy_url(os.getenv("PROXY_URL"))

    print(f"Model      : {args.model}")
    print(f"Proxy      : {proxy_url or 'DIRECT (no PROXY_URL set)'}")
    print(f"Audio File : {audio_path} ({len(audio_bytes) / 1024:.1f} KB, {mime_type})")
    if wav_info.get("duration_sec") is not None:
        print(f"WAV Info   : {wav_info['duration_sec']}s | RMS={wav_info['rms']}")
    print(f"Target Name: {args.target_name_fa} ({args.target_name_finglish})")
    print(f"Running {args.runs} request(s)...\n")

    results: list[dict[str, Any]] = []
    async with httpx.AsyncClient(proxy=proxy_url, timeout=30.0) as client:
        for i in range(1, args.runs + 1):
            try:
                res = await run_single_inference(
                    client=client,
                    api_key=api_key,
                    model=args.model,
                    audio_b64=audio_b64,
                    mime_type=mime_type,
                    prompt_text=prompt_text,
                )
            except Exception as exc:
                res = {"ok": False, "error": f"{type(exc).__name__}: {exc}", "latency_sec": None}
            results.append(res)
            print(f"[Run {i}/{args.runs}] ok={res['ok']} latency={res.get('latency_sec')}s")
            if res["ok"]:
                print(f"   Parsed : {res['parsed']}")
                print(f"   Usage  : {res['usage']}")
            else:
                print(f"   Error  : {res.get('error')}")

    latencies = [r["latency_sec"] for r in results if r.get("ok") and r.get("latency_sec") is not None]
    token_totals = [
        r["usage"]["total_tokens"]
        for r in results
        if r.get("ok") and r.get("usage", {}).get("total_tokens") is not None
    ]

    summary = {
        "python_version": sys.version.split()[0],
        "model": args.model,
        "proxy_mode": "proxy" if proxy_url else "direct",
        "audio_file": audio_path.name,
        "audio_kb": round(len(audio_bytes) / 1024, 1),
        "mime_type": mime_type,
        "wav_info": wav_info,
        "runs_total": args.runs,
        "runs_ok": len(latencies),
        "latency_median_sec": round(statistics.median(latencies), 3) if latencies else None,
        "latency_max_sec": round(max(latencies), 3) if latencies else None,
        "avg_total_tokens_per_chunk": round(statistics.mean(token_totals), 1) if token_totals else None,
        # Strategy C estimate: 15 minutes armed (with ~50% silence skipped => ~100 chunks of 4.5s)
        "est_tokens_per_class_strategy_c_15m_armed": (
            round(statistics.mean(token_totals) * 100) if token_totals else None
        ),
        "last_run_result": results[-1] if results else None,
    }

    print("\n=== PHASE 1 SPIKE 3 REPORT ===")
    print(json.dumps(summary, ensure_ascii=False, indent=2))
    print("=== END SPIKE 3 REPORT ===")
    return 0 if len(latencies) == args.runs else 1


if __name__ == "__main__":
    raise SystemExit(asyncio.run(main()))
