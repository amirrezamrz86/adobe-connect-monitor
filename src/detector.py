"""
Tier 0 (Instant UI Traps) + Tier 1 (Bilingual Host Prompts, Name Radar,
12-Second Cross-Script / Self-Name / Consensus Chat Burst Engine) +
Phase 3 Weak-Signal Detector & Cross-Channel Chat Context Helper.
User-facing Telegram alert text is localized in concise, scannable Persian.
Pure-Python stdlib dataclasses (zero Pydantic/Rust dependency).
"""

from __future__ import annotations

import json
import re
import time
from collections import defaultdict, deque
from dataclasses import dataclass, field
from typing import Any, Literal

from src.config import MonitorConfig
from src.normalizer import (
    build_name_variants,
    classify_attendance_token,
    extract_consensus_key,
    is_self_name_message,
    match_name_in_text,
    normalize_finglish,
    normalize_persian,
)

Severity = Literal["CRITICAL", "HIGH", "INFO"]

URL_RE = re.compile(r"(https?://[^\s<>\"']+|www\.[^\s<>\"']+)", re.IGNORECASE)

HOST_PROMPT_PERSIAN_TERMS: tuple[str, ...] = (
    "حضور و غیاب",
    "حضور غیاب",
    "حاضر بزنید",
    "حاضر بنویسید",
    "حاضر بفرستید",
    "عدد",
    "بفرستید",
    "بنویسید",
    "اسمتون",
    "اسم خودتون",
    "شماره دانشجویی",
    "دست بالا",
    "دستتون رو بالا",
    "میکروفون",
    "نظرسنجی",
    "لینک حضور",
    "فرم حضور",
    "کیا هستن",
    "کی هست",
    "جواب بدید",
    "جواب بده",
)

HOST_PROMPT_FINGLISH_TERMS: tuple[str, ...] = (
    "hozur",
    "huzur",
    "qiyab",
    "hazer bezanid",
    "hazer benevisid",
    "hazer befrestid",
    "adad",
    "shomare daneshjui",
    "shomare",
    "esmetun",
    "esmeton",
    "dast bala",
    "mic",
    "mikrofon",
    "poll",
    "attendance",
    "present",
    "form",
)

# Student chat phrases that strongly hint roll call is starting (used for Strategy C Auto-Arm)
WEAK_STUDENT_PERSIAN_TERMS: tuple[str, ...] = (
    "حضور و غیاب",
    "حضور غیاب",
    "حضورم",
    "حاضری",
    "حاضر بزن",
    "لیست حضور",
)

WEAK_STUDENT_FINGLISH_TERMS: tuple[str, ...] = (
    "hozur",
    "huzur",
    "hozor",
    "hazeri",
    "attendance",
)


@dataclass
class ClientEvent:
    type: str
    ts: float | None = None
    payload: dict[str, Any] = field(default_factory=dict)

    @classmethod
    def model_validate_json(cls, raw_json: str) -> "ClientEvent":
        data = json.loads(raw_json)
        if not isinstance(data, dict):
            raise ValueError("Expected JSON object for ClientEvent")

        etype = data.get("type")
        if not isinstance(etype, str) or not etype:
            raise ValueError(f"Invalid 'type' field: {etype!r}")

        ts = data.get("ts")
        if ts is not None:
            if isinstance(ts, bool) or not isinstance(ts, (int, float)):
                raise ValueError(f"Invalid 'ts' field: {ts!r}")
            ts = float(ts)

        payload = data.get("payload")
        if payload is None:
            payload = {}
        elif not isinstance(payload, dict):
            raise ValueError(f"Invalid 'payload' field: expected dict, got {type(payload).__name__}")

        return cls(type=etype, ts=ts, payload=payload)


@dataclass
class AlertCandidate:
    severity: Severity
    category: str
    title: str
    evidence: str
    action_hint: str
    bypasses_cooldown: bool


@dataclass
class _BurstEntry:
    ts: float
    sender_key: str
    sender_display: str
    concept: str | None
    consensus_key: str | None
    raw_text: str


class AttendanceDetector:
    def __init__(self, config: MonitorConfig) -> None:
        self.config = config
        self.target_fa_variants = build_name_variants(config.target_names_fa)
        self.target_fg_variants = build_name_variants(config.target_names_finglish)
        self.neighbor_fa_variants = build_name_variants(config.neighbor_names_fa)

        self._static_hosts: set[str] = {
            normalize_persian(name) for name in config.extra_professor_names if normalize_persian(name)
        }
        self._roster_hosts: set[str] = set()
        self._burst_window: deque[_BurstEntry] = deque()
        self._recent_chat_activity: deque[tuple[float, str, str]] = deque(maxlen=24)
        self._pending_weak_signal: str | None = None

    @property
    def known_hosts(self) -> set[str]:
        return self._static_hosts | self._roster_hosts

    def consume_weak_signal(self) -> str | None:
        """Returns and clears the latest weak-signal cue (for Strategy C auto-arm)."""
        reason = self._pending_weak_signal
        self._pending_weak_signal = None
        return reason

    def recent_chat_fusion_summary(self, now: float | None = None, window_sec: float = 20.0) -> str | None:
        """
        Returns a short Persian summary if >=1 student recently typed an attendance-like
        message (used for cross-channel fusion with Gemini verbal roll-call detection).
        """
        ts = now if now is not None else time.monotonic()
        cutoff = ts - window_sec
        samples: list[str] = []
        seen_senders: set[str] = set()
        for msg_ts, sender_key, raw_text in self._recent_chat_activity:
            if msg_ts >= cutoff and sender_key not in seen_senders:
                seen_senders.add(sender_key)
                if len(samples) < 3:
                    samples.append(raw_text[:20])
        if not samples:
            return None
        return f"{len(seen_senders)} دانشجو در چت: {', '.join(samples)}"

    def update_roster(self, hosts: list[str], presenters: list[str]) -> None:
        updated: set[str] = set()
        for name in [*hosts, *presenters]:
            norm = normalize_persian(name)
            if norm:
                updated.add(norm)
        self._roster_hosts = updated

    def is_sender_host(self, sender: str, explicit_is_host: bool = False) -> bool:
        if explicit_is_host:
            return True
        norm_sender = normalize_persian(sender)
        if not norm_sender:
            return False
        if norm_sender in self.known_hosts:
            return True
        for host in self.known_hosts:
            if len(host) >= 4 and (host in norm_sender or norm_sender in host):
                return True
        return False

    def is_sender_self(self, sender: str) -> bool:
        """Returns True if the chat sender is the monitored student themselves."""
        if not sender:
            return False
        hit, _, _ = match_name_in_text(
            sender,
            self.target_fa_variants,
            self.target_fg_variants,
            fa_threshold=85.0,
            fg_threshold=85.0,
        )
        return hit

    def process_event(self, event: ClientEvent, now: float | None = None) -> list[AlertCandidate]:
        now_ts = now if now is not None else time.monotonic()
        etype = event.type
        p = event.payload

        if etype == "roster_snapshot":
            self.update_roster(
                hosts=list(p.get("hosts") or []),
                presenters=list(p.get("presenters") or []),
            )
            return []

        if etype == "private_chat_opened":
            tab_label = str(p.get("tab_label") or "چت خصوصی")
            preview = str(p.get("preview") or "").strip()
            evidence = f"تب: {tab_label}" + (f" — «{preview}»" if preview else "")
            return [
                AlertCandidate(
                    severity="CRITICAL",
                    category="private_chat",
                    title="چت خصوصی از استاد",
                    evidence=evidence,
                    action_hint="سریع تب چت خصوصی در ادوبی کانکت را باز کنید و پاسخ دهید.",
                    bypasses_cooldown=True,
                )
            ]

        if etype == "poll_opened":
            question = str(p.get("question") or "یک پنجره نظرسنجی جدید باز شد").strip()
            return [
                AlertCandidate(
                    severity="CRITICAL",
                    category="poll_opened",
                    title="نظرسنجی (Poll) باز شد",
                    evidence=question[:160],
                    action_hint="فوری به تب کلاس برگردید و در نظرسنجی رای بدهید.",
                    bypasses_cooldown=True,
                )
            ]

        if etype == "mic_granted":
            detail = str(p.get("detail") or "دسترسی میکروفون توسط میزبان فعال شد").strip()
            return [
                AlertCandidate(
                    severity="CRITICAL",
                    category="mic_granted",
                    title="میکروفون شما باز شد",
                    evidence=detail[:160],
                    action_hint="استاد دسترسی میکروفون شما را باز کرد — آماده صحبت یا پاسخ در چت باشید!",
                    bypasses_cooldown=True,
                )
            ]

        if etype == "breakout_changed":
            room_name = str(p.get("room") or "اتاق گروهی (Breakout)").strip()
            return [
                AlertCandidate(
                    severity="CRITICAL",
                    category="breakout_changed",
                    title="انتقال به اتاق گروهی (Breakout)",
                    evidence=f"اتاق: {room_name[:120]}",
                    action_hint="فوری کلاس را چک کنید؛ در اتاق گروهی نبودن شما بلافاصله مشخص می‌شود.",
                    bypasses_cooldown=True,
                )
            ]

        if etype == "status_burst":
            count = int(p.get("count") or 0)
            status_type = str(p.get("status_type") or "بالا بردن دست")
            if count >= self.config.burst_threshold:
                return [
                    AlertCandidate(
                        severity="HIGH",
                        category="status_burst",
                        title=f"موج تغییر وضعیت ({status_type})",
                        evidence=f"{count} نفر طی چند ثانیه وضعیت «{status_type}» را فعال کردند.",
                        action_hint="به کلاس برگردید و آیکون دست بالا / وضعیت خود را بزنید.",
                        bypasses_cooldown=False,
                    )
                ]
            if count >= 2:
                self._pending_weak_signal = f"{count} نفر وضعیت «{status_type}» را فعال کردند"
            return []

        if etype == "chat_message":
            return self._process_chat_message(
                sender=str(p.get("sender") or "ناشناس"),
                text=str(p.get("text") or ""),
                explicit_is_host=bool(p.get("is_host", False)),
                now=now_ts,
            )

        return []

    def _contains_lms_url(self, text: str) -> str | None:
        matches = URL_RE.findall(text)
        if not matches:
            return None
        for url in matches:
            lower = url.lower()
            if any(dom.lower() in lower for dom in self.config.lms_domains):
                return url
        return matches[0]

    def _matches_host_prompt(self, text: str) -> str | None:
        norm_fa = normalize_persian(text)
        for term in HOST_PROMPT_PERSIAN_TERMS:
            if term in norm_fa:
                return term

        canon_fg = normalize_finglish(text)
        for term in HOST_PROMPT_FINGLISH_TERMS:
            if term in canon_fg:
                return term

        return None

    def _matches_weak_student_cue(self, text: str) -> str | None:
        norm_fa = normalize_persian(text)
        for term in WEAK_STUDENT_PERSIAN_TERMS:
            if term in norm_fa:
                return term
        canon_fg = normalize_finglish(text)
        for term in WEAK_STUDENT_FINGLISH_TERMS:
            if term in canon_fg:
                return term
        return None

    def _process_chat_message(
        self,
        sender: str,
        text: str,
        explicit_is_host: bool,
        now: float,
    ) -> list[AlertCandidate]:
        cleaned_text = text.strip()
        if not cleaned_text:
            return []

        if not explicit_is_host and self.is_sender_self(sender):
            return []

        alerts: list[AlertCandidate] = []
        sender_is_host = self.is_sender_host(sender, explicit_is_host=explicit_is_host)
        roster_unknown = len(self.known_hosts) == 0

        # 1. Direct target name check
        fa_thresh = 85.0 if (sender_is_host or roster_unknown) else 90.0
        fg_thresh = 83.0 if (sender_is_host or roster_unknown) else 90.0
        name_hit, score, matched_var = match_name_in_text(
            cleaned_text,
            self.target_fa_variants,
            self.target_fg_variants,
            fa_threshold=fa_thresh,
            fg_threshold=fg_thresh,
        )
        if name_hit:
            alerts.append(
                AlertCandidate(
                    severity="CRITICAL",
                    category="direct_name",
                    title="اسمتون در چت نوشته شد",
                    evidence=f"{sender}: «{cleaned_text[:140]}» (تطابق: {matched_var}، {score}%)",
                    action_hint="فوری در چت یا میکروفون ادوبی کانکت پاسخ دهید!",
                    bypasses_cooldown=True,
                )
            )
            return alerts

        # 2. Alphabetical neighbor check (Host or unknown roster)
        if (sender_is_host or roster_unknown) and self.neighbor_fa_variants:
            nb_hit, nb_score, nb_var = match_name_in_text(
                cleaned_text,
                self.neighbor_fa_variants,
                [],
                fa_threshold=86.0,
            )
            if nb_hit:
                alerts.append(
                    AlertCandidate(
                        severity="HIGH",
                        category="neighbor_name",
                        title="نفر قبلی لیست در چت صدا زده شد",
                        evidence=f"{sender}: «{cleaned_text[:140]}» (نام مجاور: {nb_var}، {nb_score}%)",
                        action_hint="احتمالا نوبت اسم شماست — حواستان به کلاس باشد!",
                        bypasses_cooldown=True,
                    )
                )
                return alerts

        # 3. Host/Presenter URL (LMS / Google Form attendance links)
        url_found = self._contains_lms_url(cleaned_text)
        if url_found and (
            sender_is_host
            or (roster_unknown and any(dom.lower() in url_found.lower() for dom in self.config.lms_domains))
        ):
            alerts.append(
                AlertCandidate(
                    severity="HIGH",
                    category="host_link",
                    title="لینک حضور و غیاب / فرم ارسال شد",
                    evidence=f"{sender}: {cleaned_text[:160]}",
                    action_hint="لینک ارسال‌شده را باز کنید و قبل از بسته شدن فرم، حضور خود را ثبت کنید.",
                    bypasses_cooldown=True,
                )
            )
            return alerts

        # 4. Host/Presenter explicit Persian or Finglish verification prompt
        if sender_is_host:
            prompt_term = self._matches_host_prompt(cleaned_text)
            if prompt_term:
                alerts.append(
                    AlertCandidate(
                        severity="HIGH",
                        category="host_prompt",
                        title="پیام بررسی حضور از استاد",
                        evidence=f"{sender}: «{cleaned_text[:160]}» (کلیدواژه: {prompt_term})",
                        action_hint="دستور دقیق استاد را ببینید و سریع در چت پاسخ دهید.",
                        bypasses_cooldown=False,
                    )
                )
                return alerts

        # 5. Triple 12-Second Sliding Window Chat Burst Engine (Student messages)
        if not sender_is_host:
            burst_alert = self._record_and_check_burst(sender=sender, text=cleaned_text, now=now)
            if burst_alert is not None:
                alerts.append(burst_alert)
            else:
                weak_term = self._matches_weak_student_cue(cleaned_text)
                if weak_term:
                    self._pending_weak_signal = f"اشاره به «{weak_term}» در چت دانشجو: «{cleaned_text[:60]}»"

        return alerts

    def _prune_burst_window(self, now: float) -> None:
        cutoff = now - self.config.burst_window_sec
        while self._burst_window and self._burst_window[0].ts < cutoff:
            self._burst_window.popleft()

    def _record_and_check_burst(self, sender: str, text: str, now: float) -> AlertCandidate | None:
        self._prune_burst_window(now)

        sender_key = normalize_persian(sender) or "anon"
        concept = "SELF_NAME" if is_self_name_message(sender, text) else classify_attendance_token(text)
        consensus_key = None if concept == "SELF_NAME" else extract_consensus_key(text)

        if concept in ("SELF_NAME", "PRESENT_STRONG", "STUDENT_ID"):
            self._recent_chat_activity.append((now, sender_key, text))

        if concept is None and consensus_key is None:
            return None

        self._burst_window.append(
            _BurstEntry(
                ts=now,
                sender_key=sender_key,
                sender_display=sender,
                concept=concept,
                consensus_key=consensus_key,
                raw_text=text,
            )
        )

        threshold = self.config.burst_threshold

        # Check A: Self-Name Roll Call Burst
        self_name_senders: set[str] = set()
        self_name_samples: list[str] = []
        for entry in self._burst_window:
            if entry.concept == "SELF_NAME" and entry.sender_key not in self_name_senders:
                self_name_senders.add(entry.sender_key)
                if len(self_name_samples) < 4:
                    self_name_samples.append(entry.raw_text[:28])

        if len(self_name_senders) >= threshold:
            window_span = round(now - self._burst_window[0].ts, 1)
            self._burst_window.clear()
            return AlertCandidate(
                severity="HIGH",
                category="chat_burst_self_name",
                title=f"موج ارسال اسم در چت ({len(self_name_senders)} نفر)",
                evidence=(
                    f"{len(self_name_senders)} دانشجو طی {window_span} ثانیه اسم خود را فرستادند: "
                    f"{', '.join(self_name_samples)}"
                ),
                action_hint="سریع نام و نام خانوادگی خود را در چت ادوبی کانکت بفرستید!",
                bypasses_cooldown=False,
            )

        # Check B: Unified Cross-Script Lexicon / Student ID Burst
        present_senders: set[str] = set()
        strong_senders: set[str] = set()
        sample_tokens: list[str] = []
        for entry in self._burst_window:
            if entry.concept in ("PRESENT_STRONG", "PRESENT_SOFT", "STUDENT_ID"):
                if entry.sender_key not in present_senders:
                    present_senders.add(entry.sender_key)
                    if entry.concept in ("PRESENT_STRONG", "STUDENT_ID"):
                        strong_senders.add(entry.sender_key)
                    if len(sample_tokens) < 5:
                        sample_tokens.append(entry.raw_text[:20])

        required_present = threshold if len(strong_senders) >= 1 else threshold + 1
        if len(present_senders) >= required_present:
            window_span = round(now - self._burst_window[0].ts, 1)
            self._burst_window.clear()
            return AlertCandidate(
                severity="HIGH",
                category="chat_burst_present",
                title=f"موج حضور و غیاب در چت ({len(present_senders)} نفر)",
                evidence=(
                    f"{len(present_senders)} دانشجو طی {window_span} ثانیه پاسخ دادند: "
                    f"{', '.join(sample_tokens)}"
                ),
                action_hint="سریع «حاضر» (یا شماره دانشجویی / «+») را در چت بفرستید.",
                bypasses_cooldown=False,
            )

        # Check C: Dynamic Consensus Burst
        consensus_groups: dict[str, set[str]] = defaultdict(set)
        consensus_raw_sample: dict[str, str] = {}
        for entry in self._burst_window:
            if entry.consensus_key:
                consensus_groups[entry.consensus_key].add(entry.sender_key)
                consensus_raw_sample.setdefault(entry.consensus_key, entry.raw_text)

        for key, senders in consensus_groups.items():
            if len(senders) >= threshold:
                window_span = round(now - self._burst_window[0].ts, 1)
                self._burst_window.clear()
                return AlertCandidate(
                    severity="HIGH",
                    category="chat_burst_consensus",
                    title=f"موج ارسال کد «{key}» در چت ({len(senders)} نفر)",
                    evidence=(
                        f"{len(senders)} دانشجو طی {window_span} ثانیه «{key}» فرستادند "
                        f"(نمونه: {consensus_raw_sample[key]})"
                    ),
                    action_hint=f"فوری «{key}» را در چت ادوبی کانکت بفرستید!",
                    bypasses_cooldown=False,
                )

        # Sub-threshold weak signal for Strategy C Auto-Arm (2+ strong/self-name replies)
        if len(self_name_senders) >= 2:
            self._pending_weak_signal = f"{len(self_name_senders)} دانشجو اسم خود را در چت نوشتند"
        elif len(strong_senders) >= 2:
            self._pending_weak_signal = f"{len(strong_senders)} دانشجو پیام حضور فرستادند ({', '.join(sample_tokens[:3])})"

        return None
