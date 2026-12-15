"""
Offline End-to-End Class & Phase 3 Audio Simulator.

Modes:
  python scripts/simulate_class.py                 -> Phase 2 DOM + Chat Burst + Cooldown demo
  python scripts/simulate_class.py --mode consensus -> Phase 2 Secret-Code ('4'/'۴') burst demo
  python scripts/simulate_class.py --audio-demo     -> Phase 3 Strategy C Gemini Audio end-to-end demo
"""

from __future__ import annotations

import argparse
import asyncio
import base64
import io
import json
import math
import os
import struct
import sys
import wave
from pathlib import Path

if hasattr(sys.stdout, "reconfigure"):
    sys.stdout.reconfigure(encoding="utf-8", errors="replace")
if hasattr(sys.stderr, "reconfigure"):
    sys.stderr.reconfigure(encoding="utf-8", errors="replace")

from dotenv import load_dotenv
from websockets.asyncio.client import connect

MIME_BY_EXT = {
    ".ogg": "audio/ogg",
    ".opus": "audio/ogg",
    ".wav": "audio/wav",
    ".mp3": "audio/mpeg",
    ".m4a": "audio/mp4",
    ".webm": "audio/webm",
}


def make_synthetic_wav(duration_sec: float = 2.0, sample_rate: int = 16000) -> bytes:
    num_frames = int(duration_sec * sample_rate)
    samples = [int(400 * math.sin(2 * math.pi * 440 * i / sample_rate)) for i in range(num_frames)]
    buf = io.BytesIO()
    with wave.open(buf, "wb") as wf:
        wf.setnchannels(1)
        wf.setsampwidth(2)
        wf.setframerate(sample_rate)
        wf.writeframes(struct.pack(f"<{num_frames}h", *samples))
    return buf.getvalue()


async def send(ws, etype: str, payload: dict, label: str, pause: float = 1.0, recv_timeout: float = 15.0) -> dict:
    print(f"-> Sending [{etype}]: {label}")
    await ws.send(json.dumps({"type": etype, "payload": payload}, ensure_ascii=False))
    status: dict = {}
    try:
        reply = await asyncio.wait_for(ws.recv(), timeout=recv_timeout)
        status = json.loads(reply)
        print(f"   Server status: {reply}")
    except asyncio.TimeoutError:
        print("   (no immediate server reply)")
    if pause > 0:
        await asyncio.sleep(pause)
    return status


async def run_audio_demo(ws_url: str) -> int:
    print(f"Connecting to {ws_url} (Phase 3 --audio-demo)...\n")
    async with connect(ws_url, max_size=4 * 1024 * 1024) as ws:
        try:
            init_status = await asyncio.wait_for(ws.recv(), timeout=2.0)
            print(f"Connected! Initial server state: {init_status}\n")
        except asyncio.TimeoutError:
            pass

        await send(
            ws,
            "session_hello",
            {"room_title": "Phase 3 Audio Demo (webinar3.um.ac.ir)"},
            "Join simulated class",
            pause=0.4,
        )

        # 1. Prove DISARMED drop burns 0 Gemini tokens
        print("\n--- Step 1: Send Audio Chunk While DISARMED (Expect 0 Gemini Tokens) ---")
        await send(ws, "audio_control", {"action": "disarm"}, "Ensure audio is DISARMED", pause=0.3)
        synth_b64 = base64.b64encode(make_synthetic_wav(2.0)).decode("ascii")
        st_disarmed = await send(
            ws,
            "audio_chunk",
            {
                "mime_type": "audio/wav",
                "duration_sec": 2.0,
                "data_b64": synth_b64,
                "sync": True,
            },
            "2.0s WAV while disarmed (should be dropped)",
            pause=0.5,
        )
        print(f"   Chunks analyzed after disarmed send: {st_disarmed.get('audio_chunks_analyzed')} (expected unchanged)")

        # 2. Arm audio and stream real local Persian samples
        print("\n--- Step 2: Arm Audio (5m) & Stream Local Persian Audio Samples ---")
        await send(ws, "audio_control", {"action": "arm", "minutes": 5}, "Arm audio for 5 minutes", pause=0.4)

        sample_files = [
            ("samples/test_rollcall.ogg", "Roll-call sample (expect a=1 HIGH alert)"),
            ("samples/test_lecture.ogg", "Target-name sample (expect a=2 CRITICAL alert if target matches)"),
        ]

        sent_any_real = False
        for rel_path, desc in sample_files:
            p = Path(rel_path)
            if not p.exists():
                print(f"   [SKIP] {rel_path} not found.")
                continue
            sent_any_real = True
            mime = MIME_BY_EXT.get(p.suffix.lower(), "audio/ogg")
            b64 = base64.b64encode(p.read_bytes()).decode("ascii")
            await send(
                ws,
                "audio_chunk",
                {
                    "mime_type": mime,
                    "duration_sec": 5.0,
                    "data_b64": b64,
                    "sync": True,
                },
                f"{p.name} — {desc}",
                pause=1.2,
                recv_timeout=25.0,
            )

        if not sent_any_real:
            print("   No samples/*.ogg found — sending synthetic 2.0s WAV to verify live Gemini round-trip.")
            await send(
                ws,
                "audio_chunk",
                {
                    "mime_type": "audio/wav",
                    "duration_sec": 2.0,
                    "data_b64": synth_b64,
                    "sync": True,
                },
                "Synthetic 2.0s WAV while armed (expect a=0, no alert)",
                pause=1.0,
                recv_timeout=25.0,
            )

        # 3. Disarm cleanly at the end of demo
        print("\n--- Step 3: Disarm Audio Cleanly ---")
        await send(ws, "audio_control", {"action": "disarm"}, "Disarm audio after demo", pause=0.3)

    print(
        "\nPhase 3 Audio Demo complete!\n"
        "Check Telegram on your phone:\n"
        "  1. Verify real Gemini audio alerts arrived.\n"
        "  2. Tap [🎧 Send Last Clip] on the alert to receive the buffered audio clip.\n"
        "  3. Tap [📊 Status] to verify chunks analyzed + exact Gemini token count.\n"
        "  4. Tap [🎙️ Arm Audio] and [🔇 Disarm Audio] (or /arm & /disarm) to test live toggling."
    )
    return 0


async def run_dom_simulation(ws_url: str, mode: str) -> int:
    target_fa = (os.getenv("TARGET_NAME_FA") or "امیررضا مرزانی").split(",")[0].strip()
    target_fg = (os.getenv("TARGET_NAME_FINGLISH") or "amirreza marzani").split(",")[0].strip()

    print(f"Connecting to {ws_url} (mode={mode})...\n")
    async with connect(ws_url) as ws:
        try:
            init_status = await asyncio.wait_for(ws.recv(), timeout=2.0)
            print(f"Connected! Initial server state: {init_status}\n")
        except asyncio.TimeoutError:
            pass

        await send(
            ws,
            "session_hello",
            {"room_title": "Simulated Computer Networks Class (webinar3.um.ac.ir)"},
            "Join simulated class",
            pause=0.6,
        )
        await send(
            ws,
            "roster_snapshot",
            {"hosts": ["دکتر احمدی"], "presenters": ["استاد حل تمرین"]},
            "Roster snapshot (Host: دکتر احمدی)",
            pause=0.6,
        )

        if mode == "consensus":
            print("\n--- Testing Dynamic Consensus Secret-Code Burst ('4' / '۴') ---")
            for student, msg in [("Student A", "۴"), ("Student B", "4"), ("Student C", "4"), ("Student D", "۴")]:
                await send(ws, "chat_message", {"sender": student, "text": msg}, f"{student}: {msg}", pause=0.4)
            print("\nDone! Check Telegram for: ⚠️ HIGH — CHAT CODE BURST: «4»")
            return 0

        print("\n--- Step 1: Normal Lecture Chatter (Expect 0 Telegram Alerts) ---")
        await send(ws, "chat_message", {"sender": "سارا کریمی", "text": "استاد اسلاید بعدی لطفا"}, "Normal student Q", pause=0.5)
        await send(ws, "chat_message", {"sender": "دکتر احمدی", "text": "بخش دوم فصل سوم رو ادامه میدیم"}, "Normal host talk", pause=0.8)

        print("\n--- Step 2: Mixed Persian + Finglish Chat Burst (Expect 1 HIGH Telegram Alert) ---")
        for student, msg in [
            ("مهدی حسینی", "حاضر"),
            ("Reza Nouri", "hazeerrr"),
            ("فاطمه رضایی", "بله استاد"),
            ("Ali Karimi", "hstm"),
        ]:
            await send(ws, "chat_message", {"sender": student, "text": msg}, f"{student}: {msg}", pause=0.35)

        print("\n--- Step 3: Duplicate Flood Inside 180s Cooldown (Expect SUPPRESSED / 0 Alert) ---")
        for student, msg in [("Student 5", "حاضرم"), ("Student 6", "hazr"), ("Student 7", "+"), ("Student 8", "baleh")]:
            await send(ws, "chat_message", {"sender": student, "text": msg}, f"{student}: {msg}", pause=0.25)

        print("\n--- Step 4: Escalation Override — Host Posts Attendance Link (Expect 1 HIGH Alert) ---")
        await send(
            ws,
            "chat_message",
            {"sender": "دکتر احمدی", "text": "لینک حضور و غیاب: https://forms.gle/testAttendance123"},
            "Host drops Google Form link during cooldown",
            pause=1.5,
        )

        print("\n--- Step 5: Escalation Override — Direct Name Mention (Expect 1 CRITICAL Alert) ---")
        await send(
            ws,
            "chat_message",
            {"sender": "دکتر احمدی", "text": f"{target_fg} mikhaim soal beporsim hastid?"},
            f"Host calls target Finglish name ({target_fg}) — target_fa={target_fa}",
            pause=1.5,
        )

        print("\n--- Step 6: Escalation Override — Private Chat Tab + Poll Pod (Expect 2 CRITICAL Alerts) ---")
        await send(
            ws,
            "private_chat_opened",
            {"tab_id": "chatIndex_1", "tab_label": "دکتر احمدی (Private)", "preview": "صدای من رو دارید؟"},
            "Host opens Private Chat tab",
            pause=1.5,
        )
        await send(
            ws,
            "poll_opened",
            {"question": "حضور و غیاب لحظه‌ای: آیا در کلاس حاضر هستید؟"},
            "Host mounts Poll Pod",
            pause=0.8,
        )

    print("\nSimulation complete! Check Telegram — you should have received 5 crisp alerts (and 1 suppressed flood).")
    return 0


def main() -> None:
    load_dotenv()
    parser = argparse.ArgumentParser(description="Offline Adobe Connect Class & Audio Simulator")
    parser.add_argument(
        "--mode",
        choices=["live-demo", "consensus", "audio-demo"],
        default="live-demo",
        help="Simulation scenario to run.",
    )
    parser.add_argument(
        "--audio-demo",
        action="store_true",
        help="Shortcut for --mode audio-demo (tests Phase 3 Strategy C Gemini Audio pipeline).",
    )
    args = parser.parse_args()

    ws_host = os.getenv("WS_HOST", "127.0.0.1")
    ws_port = os.getenv("WS_PORT", "8765")
    ws_url = f"ws://{ws_host}:{ws_port}"

    if args.audio_demo or args.mode == "audio-demo":
        raise SystemExit(asyncio.run(run_audio_demo(ws_url)))
    raise SystemExit(asyncio.run(run_dom_simulation(ws_url, args.mode)))


if __name__ == "__main__":
    main()
