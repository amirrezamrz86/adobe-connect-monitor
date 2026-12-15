"""Unit tests for Persian + Finglish normalization, self-name checks, and consensus filtering."""

from src.normalizer import (
    build_name_variants,
    classify_attendance_token,
    extract_consensus_key,
    finglish_consonant_skeleton,
    is_self_name_message,
    match_name_in_text,
    normalize_finglish,
    normalize_persian,
    persian_phonetic_skeleton,
)


def test_persian_normalization_and_digits() -> None:
    assert normalize_persian("كلاسِ شماره‌ی ۱۲۳") == "کلاس شماره ی 123"
    assert normalize_persian("حاضررررر") == "حاضر"
    assert normalize_persian("بلههههه") == "بله"


def test_persian_phonetic_skeleton_handles_compounds_and_homophones() -> None:
    assert persian_phonetic_skeleton("امیررضا") == persian_phonetic_skeleton("امیر رضا")
    assert persian_phonetic_skeleton("غیاب") == persian_phonetic_skeleton("قیاب")
    assert persian_phonetic_skeleton("حضور") == persian_phonetic_skeleton("هزور")


def test_finglish_canonicalizer_and_skeletons() -> None:
    assert normalize_finglish("hazerrrr") == "hazer"
    assert normalize_finglish("hazeerrrr") == "hazir"
    assert normalize_finglish("baleh") == "bale"
    assert normalize_finglish("esmetoon") == "esmetun"
    assert normalize_finglish("esmetooon") == "esmetun"

    assert finglish_consonant_skeleton("hazer") == "hzr"
    assert finglish_consonant_skeleton("hazr") == "hzr"
    assert finglish_consonant_skeleton("haazer") == "hzr"
    assert finglish_consonant_skeleton("hazeerrrr") == "hzr"
    assert finglish_consonant_skeleton("hastam") == "hstm"
    assert finglish_consonant_skeleton("hstm") == "hstm"


def test_cross_script_attendance_concept_bucketing() -> None:
    for reply in ["حاضر", "حاضرم", "هستم", "hazer", "hazr", "hazeerrr", "hstm", "present"]:
        assert classify_attendance_token(reply) == "PRESENT_STRONG", f"Failed strong for: {reply}"

    for soft in ["بله", "bale", "baleh", "+"]:
        assert classify_attendance_token(soft) == "PRESENT_SOFT", f"Failed soft for: {soft}"

    assert classify_attendance_token("۴۰۱۲۳۴۵۶۷") == "STUDENT_ID"
    assert classify_attendance_token("401234567") == "STUDENT_ID"
    assert classify_attendance_token("استاد میشه اسلاید قبلی رو بیارید؟") is None


def test_self_name_detection_matches_real_class_variants() -> None:
    assert is_self_name_message("Salar Baderan", "Salar Baderan") is True
    assert is_self_name_message("Reza Masomi", "RezaMasoumi") is True
    assert is_self_name_message("Amir Sajjad Noruzi Avval", "amirsajjadnoruzi avval") is True
    assert is_self_name_message("Reyhaneh Araghizadeh 2", "Reyhaneh Araghizadeh") is True
    assert is_self_name_message("Salar Baderan", "salam") is False
    assert is_self_name_message("Parsa Hamedparvaneh", "ok mamnon") is False


def test_consensus_key_filters_math_decimals_and_greetings() -> None:
    assert extract_consensus_key("۴") == "4"
    assert extract_consensus_key("4") == "4"
    assert extract_consensus_key("42") == "42"

    # Real false positives from class logs must be rejected
    for noise in ["2.1315", "0.01", "2.9467", "0.03", ".003", "21315", "salam", "سلام", "ok", "na", "-", "_"]:
        assert extract_consensus_key(noise) is None, f"Should ignore: {noise}"


def test_fuzzy_name_matching_persian_and_finglish() -> None:
    fa_vars = build_name_variants(["امیررضا مرزانی"])
    fg_vars = build_name_variants(["amirreza marzani"])

    hit_fa, score_fa, _ = match_name_in_text("آقای امیر رضا مرزانی صداتون میاد؟", fa_vars, fg_vars)
    assert hit_fa is True and score_fa >= 85.0

    hit_typo, _, _ = match_name_in_text("آقای مرذانی میکروفون رو باز کن", fa_vars, fg_vars)
    assert hit_typo is True

    hit_fg, score_fg, _ = match_name_in_text("amireza marzani hastid?", fa_vars, fg_vars)
    assert hit_fg is True and score_fg >= 83.0

    hit_none, _, _ = match_name_in_text("امروز مبحث لایه انتقال را بررسی می‌کنیم", fa_vars, fg_vars)
    assert hit_none is False
