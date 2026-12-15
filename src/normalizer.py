"""
Unified Persian + Finglish text normalization, phonetic skeletons, cross-script
attendance concept bucketing, and self-name roll-call detection.

Portable by design: uses rapidfuzz when installed and falls back transparently to
Python stdlib difflib (zero C++ build requirement on Android Termux).
"""

from __future__ import annotations

import difflib
import re
import unicodedata

try:
    from rapidfuzz import fuzz as _rf_fuzz

    HAS_RAPIDFUZZ = True
except ImportError:  # pragma: no cover - fallback path for Termux/minimal Python
    _rf_fuzz = None
    HAS_RAPIDFUZZ = False

PERSIAN_CHAR_MAP = str.maketrans(
    {
        "ي": "ی",
        "ى": "ی",
        "ئ": "ی",
        "ك": "ک",
        "ة": "ه",
        "أ": "ا",
        "إ": "ا",
        "آ": "ا",
        "ؤ": "و",
        "\u200c": " ",  # ZWNJ -> space for clean tokenization
        "\u200f": "",
        "\u200e": "",
        "\u0640": "",  # tatweel
        "۰": "0",
        "۱": "1",
        "۲": "2",
        "۳": "3",
        "۴": "4",
        "۵": "5",
        "۶": "6",
        "۷": "7",
        "۸": "8",
        "۹": "9",
        "٠": "0",
        "١": "1",
        "٢": "2",
        "٣": "3",
        "٤": "4",
        "٥": "5",
        "٦": "6",
        "٧": "7",
        "٨": "8",
        "٩": "9",
    }
)

# Collapse homophonous Persian/Arabic letters for phonetic resilience
PERSIAN_PHONETIC_MAP = str.maketrans(
    {
        "غ": "ق",
        "ط": "ت",
        "ص": "س",
        "ث": "س",
        "ذ": "ز",
        "ض": "ز",
        "ظ": "ز",
        "ح": "ه",
        "ع": "ا",
    }
)

DIACRITICS_RE = re.compile(r"[\u064b-\u065f\u0670]")
WHITESPACE_RE = re.compile(r"\s+")
PUNCT_STRIP_RE = re.compile(r"[^\w\u0600-\u06FF\+\s]+")
REPEAT_3_RE = re.compile(r"(.)\1{2,}")
REPEAT_2_RE = re.compile(r"(.)\1+")
PERSIAN_SCRIPT_RE = re.compile(r"[\u0600-\u06FF]")
LATIN_SCRIPT_RE = re.compile(r"[a-zA-Z]")
STUDENT_ID_RE = re.compile(r"^(?:شماره|id|#)?\s*\d{7,11}$")
DECIMAL_RE = re.compile(r"^[+-]?(?:\d+\.\d+|\.\d+)$")
PURE_INT_RE = re.compile(r"^\d+$")

# High-confidence Persian attendance replies
PERSIAN_PRESENT_STRONG: frozenset[str] = frozenset(
    {
        "حاضر",
        "حاضرم",
        "هستم",
        "حاضر استاد",
        "حاضرم استاد",
        "هستم استاد",
        "من هستم",
        "اینجام",
        "حاضرین",
    }
)

# Softer Persian acknowledgments (also used during "do you hear me?" sound checks)
PERSIAN_PRESENT_SOFT: frozenset[str] = frozenset(
    {
        "بله",
        "بله استاد",
        "بله بله",
        "من",
    }
)

# High-confidence Finglish/English attendance replies
FINGLISH_PRESENT_STRONG: frozenset[str] = frozenset(
    {
        "hazer",
        "hazir",
        "hazeram",
        "hazram",
        "hazerim",
        "hastam",
        "hastm",
        "present",
        "here",
        "injam",
        "hazer ostad",
        "hastam ostad",
        "man hastam",
    }
)

# Softer Finglish acknowledgments
FINGLISH_PRESENT_SOFT: frozenset[str] = frozenset(
    {
        "bale",
        "bali",
        "bale ostad",
        "man",
    }
)

# 3+ consonant skeletons safe against English false positives
FINGLISH_PRESENT_SKELETONS: frozenset[str] = frozenset(
    {
        "hzr",    # hazer / hazr / haazer / hazeerrr
        "hzrm",   # hazeram / hazram
        "hstm",   # hastam / hstm
        "njm",    # injam / injm
        "prsnt",  # present
    }
)

SYMBOL_PRESENT_SOFT: frozenset[str] = frozenset({"+", "++", "+++", "✓", "✔", "✋", "🙋", "🙋‍♂️", "🙋‍♀️", "👍"})

# Common classroom greetings & non-attendance replies excluded from Dynamic Consensus Burst
CONSENSUS_STOPWORDS: frozenset[str] = frozenset(
    {
        "salam",
        "slm",
        "سلام",
        "hi",
        "hello",
        "na",
        "nah",
        "نه",
        "no",
        "ok",
        "oki",
        "okay",
        "are",
        "اره",
        "yes",
        "bale",
        "bali",
        "بله",
        "mamnon",
        "mamnun",
        "ممنون",
        "mersi",
        "مرسی",
        "khob",
        "خوب",
        "bashe",
        "باشه",
        "tnx",
        "thanks",
        "ty",
    }
)


def similarity_ratio(a: str, b: str) -> float:
    """Returns string similarity in range [0.0, 100.0]."""
    if not a or not b:
        return 0.0
    if a == b:
        return 100.0
    if HAS_RAPIDFUZZ and _rf_fuzz is not None:
        return float(_rf_fuzz.ratio(a, b))
    return difflib.SequenceMatcher(None, a, b).ratio() * 100.0


def normalize_persian(text: str) -> str:
    """Unifies Persian/Arabic forms, converts digits to ASCII, collapses elongated letters."""
    if not text:
        return ""
    s = unicodedata.normalize("NFKC", text)
    s = s.translate(PERSIAN_CHAR_MAP)
    s = DIACRITICS_RE.sub("", s)
    s = s.lower()
    s = REPEAT_3_RE.sub(r"\1", s)
    s = WHITESPACE_RE.sub(" ", s).strip()
    return s


def persian_phonetic_skeleton(text: str) -> str:
    """
    Compact homophone-folded Persian form without spaces.
    Handles compound splits ('امیررضا' == 'امیر رضا') and homophone typos.
    """
    s = normalize_persian(text)
    s = PUNCT_STRIP_RE.sub(" ", s)
    s = s.translate(PERSIAN_PHONETIC_MAP)
    s = s.replace(" ", "")
    s = REPEAT_2_RE.sub(r"\1", s)
    return s


def normalize_finglish(text: str) -> str:
    """
    Canonicalizes Persian-in-Latin (Finglish) spelling drift:
    'hazerrrr' -> 'hazer', 'hazeerrrr' -> 'hazir', 'baleh' -> 'bale', 'esmetooon' -> 'esmetun'.
    """
    if not text:
        return ""
    s = unicodedata.normalize("NFKC", text).translate(PERSIAN_CHAR_MAP)
    s = DIACRITICS_RE.sub("", s).lower()
    s = PUNCT_STRIP_RE.sub(" ", s)

    # Collapse 3+ repeated characters to 2 first so digraphs ('oo'/'ee'/'aa') survive
    s = REPEAT_3_RE.sub(r"\1\1", s)

    replacements = (
        ("oo", "u"),
        ("ou", "u"),
        ("ee", "i"),
        ("ei", "i"),
        ("aa", "a"),
        ("gh", "q"),
        ("kh", "x"),
        ("ph", "f"),
    )
    for src, dst in replacements:
        s = s.replace(src, dst)

    s = REPEAT_2_RE.sub(r"\1", s)

    tokens: list[str] = []
    for tok in s.split():
        if len(tok) >= 4 and tok.endswith("h") and not tok.endswith(("sh", "ch")):
            tok = tok[:-1]
        tokens.append(tok)
    return " ".join(tokens)


def finglish_consonant_skeleton(word: str) -> str:
    """Drops vowels from a canonicalized Finglish token (e.g., 'hazer' / 'hazr' -> 'hzr')."""
    canon = normalize_finglish(word).replace(" ", "")
    if not canon:
        return ""
    consonants = re.sub(r"[aeiou]", "", canon)
    return REPEAT_2_RE.sub(r"\1", consonants)


def has_persian_script(text: str) -> bool:
    return bool(PERSIAN_SCRIPT_RE.search(text or ""))


def has_latin_script(text: str) -> bool:
    return bool(LATIN_SCRIPT_RE.search(text or ""))


def is_self_name_message(sender: str, text: str) -> bool:
    """
    Detects 'type your name in chat' roll calls where students type their own name
    (e.g., sender='Reza Masomi', text='RezaMasoumi'; sender='Salar Baderan', text='Salar Baderan').
    """
    s_raw = (sender or "").strip()
    t_raw = (text or "").strip()
    if len(s_raw) < 4 or len(t_raw) < 4 or len(t_raw) > 55:
        return False

    # Strip trailing reconnect numbers Adobe Connect appends to duplicate logins ("Reyhaneh 2")
    s_base = re.sub(r"\s+\d+$", "", s_raw).strip()

    if has_persian_script(s_base) and has_persian_script(t_raw):
        s_clean = persian_phonetic_skeleton(s_base)
        t_clean = persian_phonetic_skeleton(t_raw)
    elif has_latin_script(s_base) and has_latin_script(t_raw):
        s_clean = normalize_finglish(s_base).replace(" ", "")
        t_clean = normalize_finglish(t_raw).replace(" ", "")
    else:
        return False

    if len(s_clean) < 5 or len(t_clean) < 5:
        return False

    len_ratio = min(len(s_clean), len(t_clean)) / max(len(s_clean), len(t_clean))
    if len_ratio < 0.60:
        return False

    return similarity_ratio(s_clean, t_clean) >= 75.0


def classify_attendance_token(raw_text: str) -> str | None:
    """
    Maps short Persian, Finglish, symbol, or numeric student-ID replies to a unified
    cross-script concept ID: 'PRESENT_STRONG', 'PRESENT_SOFT', 'STUDENT_ID', or None.
    """
    stripped = (raw_text or "").strip()
    if not stripped or len(stripped) > 32:
        return None

    if stripped in SYMBOL_PRESENT_SOFT:
        return "PRESENT_SOFT"

    norm_fa = normalize_persian(stripped)
    clean_fa = PUNCT_STRIP_RE.sub(" ", norm_fa).strip()
    clean_fa = WHITESPACE_RE.sub(" ", clean_fa)

    if STUDENT_ID_RE.match(clean_fa):
        return "STUDENT_ID"

    if clean_fa in PERSIAN_PRESENT_STRONG:
        return "PRESENT_STRONG"
    if clean_fa in PERSIAN_PRESENT_SOFT or clean_fa in SYMBOL_PRESENT_SOFT:
        return "PRESENT_SOFT"

    fa_tokens = clean_fa.split()
    if len(fa_tokens) == 1:
        folded = REPEAT_2_RE.sub(r"\1", fa_tokens[0])
        if folded in {"حاضر", "حاضرم", "هستم", "اینجام"}:
            return "PRESENT_STRONG"
        if folded == "بله":
            return "PRESENT_SOFT"

    if has_latin_script(stripped):
        canon_fg = normalize_finglish(stripped)
        if canon_fg in FINGLISH_PRESENT_STRONG:
            return "PRESENT_STRONG"
        if canon_fg in FINGLISH_PRESENT_SOFT:
            return "PRESENT_SOFT"

        fg_tokens = canon_fg.split()
        if len(fg_tokens) == 1 and len(fg_tokens[0]) >= 3:
            if finglish_consonant_skeleton(fg_tokens[0]) in FINGLISH_PRESENT_SKELETONS:
                return "PRESENT_STRONG"
        elif len(fg_tokens) == 2 and fg_tokens[1] in {"ostad", "ustad", "prof"}:
            if fg_tokens[0] in FINGLISH_PRESENT_STRONG or (
                finglish_consonant_skeleton(fg_tokens[0]) in FINGLISH_PRESENT_SKELETONS
            ):
                return "PRESENT_STRONG"
            if fg_tokens[0] in FINGLISH_PRESENT_SOFT:
                return "PRESENT_SOFT"

    return None


def extract_consensus_key(raw_text: str) -> str | None:
    """
    Extracts a short normalized token for Dynamic Consensus Burst detection.
    Unifies Persian/ASCII digits ('۴' == '4') while rejecting math decimals ('2.1315', '0.01')
    and everyday classroom greetings ('salam', 'ok', 'na').
    """
    stripped = (raw_text or "").strip()
    if not stripped or len(stripped) > 12:
        return None

    # Symbols like '+' are handled by PRESENT_SOFT; dashes ('-', '_') are common 'no' answers
    if stripped in SYMBOL_PRESENT_SOFT or stripped in {"-", "--", "_", "."}:
        return None

    norm_raw = normalize_persian(stripped)

    # Reject decimal math answers ('2.1315', '0.01', '.003') before punctuation stripping
    if DECIMAL_RE.match(norm_raw.replace(" ", "")):
        return None

    norm = PUNCT_STRIP_RE.sub("", norm_raw).strip()
    if not norm or len(norm) > 6:
        return None

    # Restrict pure numeric consensus codes to 1-3 digit integers (e.g., '1', '7', '42')
    if PURE_INT_RE.match(norm):
        return norm if len(norm) <= 3 else None

    if has_latin_script(norm):
        norm = normalize_finglish(norm).replace(" ", "")
        if not norm or len(norm) > 6:
            return None

    if norm in CONSENSUS_STOPWORDS:
        return None

    return norm


def build_name_variants(names: list[str]) -> list[str]:
    """
    Expands full names into matching candidates (full name + surname when multi-word
    and surname is at least 4 characters long).
    """
    variants: list[str] = []
    seen: set[str] = set()
    for raw in names:
        cleaned = normalize_persian(raw)
        if not cleaned:
            continue
        if cleaned not in seen:
            seen.add(cleaned)
            variants.append(cleaned)
        parts = cleaned.split()
        if len(parts) >= 2 and len(parts[-1]) >= 4:
            surname = parts[-1]
            if surname not in seen:
                seen.add(surname)
                variants.append(surname)
    return variants


def match_name_in_text(
    text: str,
    target_fa_variants: list[str],
    target_fg_variants: list[str],
    fa_threshold: float = 85.0,
    fg_threshold: float = 83.0,
) -> tuple[bool, float, str]:
    """
    Checks sliding 1-gram and 2-gram windows of `text` against Persian phonetic
    skeletons and canonicalized Finglish variants.
    Returns (matched, best_score, matched_variant).
    """
    if not text:
        return False, 0.0, ""

    norm_text = normalize_persian(text)
    clean_text = PUNCT_STRIP_RE.sub(" ", norm_text)
    tokens = clean_text.split()
    if not tokens:
        return False, 0.0, ""

    windows: list[str] = []
    for i in range(len(tokens)):
        windows.append(tokens[i])
        if i + 1 < len(tokens):
            windows.append(f"{tokens[i]} {tokens[i + 1]}")

    best_score = 0.0
    best_variant = ""

    # 1. Persian phonetic skeleton matching
    if target_fa_variants and has_persian_script(norm_text):
        window_skels = [persian_phonetic_skeleton(w) for w in windows]
        for variant in target_fa_variants:
            v_skel = persian_phonetic_skeleton(variant)
            if len(v_skel) < 3:
                continue
            for w_skel in window_skels:
                if not w_skel:
                    continue
                if v_skel == w_skel:
                    return True, 100.0, variant
                score = similarity_ratio(v_skel, w_skel)
                if score > best_score:
                    best_score = score
                    best_variant = variant
        if best_score >= fa_threshold:
            return True, round(best_score, 1), best_variant

    # 2. Finglish canonical matching
    if target_fg_variants and has_latin_script(norm_text):
        fg_best = 0.0
        fg_variant = ""
        window_fg = [normalize_finglish(w).replace(" ", "") for w in windows]
        for variant in target_fg_variants:
            v_fg = normalize_finglish(variant).replace(" ", "")
            if len(v_fg) < 3:
                continue
            for w_fg in window_fg:
                if not w_fg:
                    continue
                if v_fg == w_fg:
                    return True, 100.0, variant
                score = similarity_ratio(v_fg, w_fg)
                if score > fg_best:
                    fg_best = score
                    fg_variant = variant
        if fg_best >= fg_threshold:
            return True, round(fg_best, 1), fg_variant
        if fg_best > best_score:
            best_score = fg_best
            best_variant = fg_variant

    return False, round(best_score, 1), best_variant
