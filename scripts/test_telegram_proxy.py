"""
Environment Audit + Telegram PROXY_URL Smoke Test (Windows 11 & Android Termux compatible).
"""

from __future__ import annotations

import asyncio
import difflib
import importlib.metadata
import json
import os
import sys
import time
from typing import Any

if hasattr(sys.stdout, "reconfigure"):
    sys.stdout.reconfigure(encoding="utf-8", errors="replace")
if hasattr(sys.stderr, "reconfigure"):
    sys.stderr.reconfigure(encoding="utf-8", errors="replace")

from dotenv import load_dotenv


def normalize_proxy_url(raw_proxy: str | None) -> str | None:
    if not raw_proxy or not raw_proxy.strip():
        return None
    proxy = raw_proxy.strip()
    if proxy.lower().startswith("socks5h://"):
        proxy = "socks5://" + proxy[len("socks5h://") :]
    return proxy


def audit_environment() -> dict[str, Any]:
    packages = ["httpx", "socksio", "websockets", "python-dotenv", "rapidfuzz"]
    versions: dict[str, str] = {}
    for pkg in packages:
        try:
            versions[pkg] = importlib.metadata.version(pkg)
        except importlib.metadata.PackageNotFoundError:
            versions[pkg] = "OPTIONAL (difflib fallback)" if pkg == "rapidfuzz" else "MISSING"

    try:
        from rapidfuzz import fuzz

        fuzzy_engine = "rapidfuzz"
        fa_score = round(float(fuzz.ratio("امیررضا", "امیر رضا")), 1)
        finglish_score = round(float(fuzz.ratio("hazeram", "hazer")), 1)
    except ImportError:
        fuzzy_engine = "difflib (Termux fallback)"
        fa_score = round(difflib.SequenceMatcher(None, "امیررضا", "امیر رضا").ratio() * 100.0, 1)
        finglish_score = round(difflib.SequenceMatcher(None, "hazeram", "hazer").ratio() * 100.0, 1)

    return {
        "python_version": sys.version.split()[0],
        "platform": sys.platform,
        "fuzzy_engine": fuzzy_engine,
        "packages": versions,
        "fuzzy_sanity": {
            "persian_ratio": fa_score,
            "finglish_ratio": finglish_score,
        },
    }


async def run_telegram_test(
    token: str,
    chat_id: str,
    proxy_url: str | None,
    wait_seconds: int = 60,
) -> dict[str, Any]:
    import httpx

    base = f"https://api.telegram.org/bot{token}"
    report: dict[str, Any] = {
        "proxy_mode": "proxy" if proxy_url else "direct",
        "get_me_ok": False,
        "get_me_latency_sec": None,
        "send_message_ok": False,
        "send_message_latency_sec": None,
        "callback_received": False,
        "callback_data": None,
        "callback_wait_sec": None,
        "errors": [],
    }

    async with httpx.AsyncClient(proxy=proxy_url, timeout=20.0) as client:
        t0 = time.perf_counter()
        try:
            r_me = await client.get(f"{base}/getMe")
            report["get_me_latency_sec"] = round(time.perf_counter() - t0, 3)
            me_json = r_me.json()
            if r_me.status_code == 200 and me_json.get("ok"):
                report["get_me_ok"] = True
                report["bot_username"] = me_json["result"].get("username")
                print(f"[OK] getMe (@{report['bot_username']}) in {report['get_me_latency_sec']}s")
            else:
                report["errors"].append(f"getMe failed: {r_me.status_code} {r_me.text[:200]}")
                return report
        except Exception as exc:
            report["errors"].append(f"getMe exception: {type(exc).__name__}: {exc}")
            return report

        offset = 0
        try:
            r_upd = await client.get(
                f"{base}/getUpdates",
                params={"timeout": 0, "allowed_updates": '["callback_query"]'},
            )
            if r_upd.status_code == 409:
                report["errors"].append("HTTP 409 Conflict: Bot has an active webhook.")
                return report
            upd_json = r_upd.json()
            if upd_json.get("ok") and upd_json.get("result"):
                offset = upd_json["result"][-1]["update_id"] + 1
        except Exception as exc:
            report["errors"].append(f"Initial getUpdates warning: {exc}")

        text = (
            "🚨 <b>تست اتصال مانیتور ادوبی کانکت</b>\n"
            "• پلتفرم: <code>" + sys.platform + "</code>\n"
            "• تست فارسی: «حضور و غیاب شروع شد»\n\n"
            "👇 یکی از دکمه‌های زیر را طی ۶۰ ثانیه بزنید:"
        )
        reply_markup = {
            "inline_keyboard": [
                [
                    {"text": "✅ تایید", "callback_data": "p1_ack"},
                    {"text": "🎙️ فعال‌سازی صدا", "callback_data": "p1_arm"},
                ]
            ]
        }

        t1 = time.perf_counter()
        try:
            r_send = await client.post(
                f"{base}/sendMessage",
                json={
                    "chat_id": chat_id,
                    "text": text,
                    "parse_mode": "HTML",
                    "reply_markup": reply_markup,
                },
            )
            report["send_message_latency_sec"] = round(time.perf_counter() - t1, 3)
            send_json = r_send.json()
            if r_send.status_code == 200 and send_json.get("ok"):
                report["send_message_ok"] = True
                msg_id = send_json["result"]["message_id"]
                print(
                    f"[OK] sendMessage (msg_id={msg_id}) delivered in {report['send_message_latency_sec']}s"
                )
            else:
                report["errors"].append(f"sendMessage failed: {r_send.status_code} {r_send.text[:200]}")
                return report
        except Exception as exc:
            report["errors"].append(f"sendMessage exception: {type(exc).__name__}: {exc}")
            return report

        print(f"Waiting up to {wait_seconds}s for you to tap a button in Telegram...")
        deadline = time.perf_counter() + wait_seconds
        poll_start = time.perf_counter()

        while time.perf_counter() < deadline:
            remaining = max(1, int(deadline - time.perf_counter()))
            poll_timeout = min(10, remaining)
            try:
                r_poll = await client.get(
                    f"{base}/getUpdates",
                    params={
                        "offset": offset,
                        "timeout": poll_timeout,
                        "allowed_updates": '["callback_query"]',
                    },
                    timeout=poll_timeout + 10.0,
                )
                poll_json = r_poll.json()
                if not poll_json.get("ok"):
                    continue

                for upd in poll_json.get("result", []):
                    offset = upd["update_id"] + 1
                    cq = upd.get("callback_query")
                    if not cq:
                        continue
                    cb_data = cq.get("data")
                    if cb_data in ("p1_ack", "p1_arm"):
                        report["callback_received"] = True
                        report["callback_data"] = cb_data
                        report["callback_wait_sec"] = round(time.perf_counter() - poll_start, 2)

                        await client.post(
                            f"{base}/answerCallbackQuery",
                            json={
                                "callback_query_id": cq["id"],
                                "text": f"دریافت شد: {cb_data}",
                                "show_alert": False,
                            },
                        )
                        print(f"[OK] Callback '{cb_data}' received after {report['callback_wait_sec']}s!")
                        return report
            except Exception as exc:
                report["errors"].append(f"Poll warning: {type(exc).__name__}: {exc}")
                await asyncio.sleep(1.5)

        report["errors"].append(f"Timed out after {wait_seconds}s waiting for button tap.")
        return report


async def main() -> int:
    load_dotenv()

    env_audit = audit_environment()
    print("=== Environment Audit ===")
    print(json.dumps(env_audit, ensure_ascii=False, indent=2))
    print()

    token = (os.getenv("TELEGRAM_BOT_TOKEN") or "").strip()
    chat_id = (os.getenv("TELEGRAM_CHAT_ID") or "").strip()
    proxy_url = normalize_proxy_url(os.getenv("PROXY_URL"))

    if not token or "your_telegram_bot_token" in token:
        print("ERROR: Set TELEGRAM_BOT_TOKEN in .env first.")
        return 1
    if not chat_id or "your_numeric_telegram_chat_id" in chat_id:
        print("ERROR: Set TELEGRAM_CHAT_ID in .env first.")
        return 1

    tg_report = await run_telegram_test(token=token, chat_id=chat_id, proxy_url=proxy_url)

    final_report = {
        "env_audit": env_audit,
        "telegram_smoke_test": tg_report,
    }
    print("\n=== TELEGRAM SMOKE TEST REPORT ===")
    print(json.dumps(final_report, ensure_ascii=False, indent=2))
    print("=== END REPORT ===")

    ok = tg_report["get_me_ok"] and tg_report["send_message_ok"] and tg_report["callback_received"]
    return 0 if ok else 1


if __name__ == "__main__":
    try:
        raise SystemExit(asyncio.run(main()))
    except KeyboardInterrupt:
        print("\nCancelled by user.")
        raise SystemExit(130)
