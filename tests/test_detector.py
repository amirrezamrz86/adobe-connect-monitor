"""Unit tests for Tier-0 traps, Self-Name roll calls, Self-Sender suppression, and Noise Filtering."""

from src.config import MonitorConfig
from src.detector import AttendanceDetector, ClientEvent


def make_detector() -> AttendanceDetector:
    cfg = MonitorConfig(
        telegram_bot_token="test:token",
        telegram_chat_id="12345",
        target_names_fa=["امیررضا مرزانی"],
        target_names_finglish=["amirreza marzani"],
        neighbor_names_fa=["مرادی"],
        burst_window_sec=12.0,
        burst_threshold=4,
    )
    det = AttendanceDetector(cfg)
    det.process_event(ClientEvent(type="roster_snapshot", payload={"hosts": ["دکتر احمدی"], "presenters": []}))
    return det


def test_tier0_ui_traps_fire_critical_and_bypass_cooldown() -> None:
    det = make_detector()
    for etype, payload, expected_cat in [
        ("private_chat_opened", {"tab_label": "دکتر احمدی"}, "private_chat"),
        ("poll_opened", {"question": "Are you here?"}, "poll_opened"),
        ("mic_granted", {"detail": "Mic enabled"}, "mic_granted"),
        ("breakout_changed", {"room": "Breakout 2"}, "breakout_changed"),
    ]:
        alerts = det.process_event(ClientEvent(type=etype, payload=payload), now=10.0)
        assert len(alerts) == 1
        assert alerts[0].severity == "CRITICAL"
        assert alerts[0].category == expected_cat
        assert alerts[0].bypasses_cooldown is True


def test_self_name_roll_call_burst_detected() -> None:
    det = make_detector()
    fired = []
    for i, (sender, text) in enumerate(
        [
            ("Salar Baderan", "Salar Baderan"),
            ("Meysam Khavari", "Meysam khavari"),
            ("Reza Masomi", "RezaMasoumi"),
            ("Zahra Mosaferi", "Zahra Mosaferi"),
        ]
    ):
        fired.extend(
            det.process_event(ClientEvent(type="chat_message", payload={"sender": sender, "text": text}), now=10.0 + i)
        )
    assert len(fired) == 1
    assert fired[0].category == "chat_burst_self_name"
    assert fired[0].severity == "HIGH"


def test_self_sender_never_triggers_direct_name_alert() -> None:
    det = make_detector()
    alerts = det.process_event(
        ClientEvent(type="chat_message", payload={"sender": "Amirreza Marzani", "text": "Amirreza Marzani"}),
        now=20.0,
    )
    assert alerts == []


def test_mixed_persian_and_finglish_burst_and_soft_threshold() -> None:
    det = make_detector()

    # 4 soft '+' sound-checks do NOT fire (threshold + 1 = 5 required for soft-only)
    soft_fired = []
    for i in range(4):
        soft_fired.extend(
            det.process_event(ClientEvent(type="chat_message", payload={"sender": f"S{i}", "text": "+"}), now=50.0 + i)
        )
    assert soft_fired == []

    # 5th soft '+' DOES fire
    fifth = det.process_event(ClientEvent(type="chat_message", payload={"sender": "S5", "text": "+"}), now=54.0)
    assert len(fifth) == 1 and fifth[0].category == "chat_burst_present"

    # Mixed strong + soft fires at 4
    mixed_fired = []
    for i, (sender, text) in enumerate(
        [("A", "حاضر"), ("B", "hazer"), ("C", "بله"), ("D", "hstm")]
    ):
        mixed_fired.extend(
            det.process_event(ClientEvent(type="chat_message", payload={"sender": sender, "text": text}), now=100.0 + i)
        )
    assert len(mixed_fired) == 1 and mixed_fired[0].category == "chat_burst_present"


def test_greetings_and_math_decimals_do_not_trigger_burst() -> None:
    det = make_detector()
    for i, token in enumerate(["salam", "salam", "salam", "salam"]):
        assert (
            det.process_event(ClientEvent(type="chat_message", payload={"sender": f"G{i}", "text": token}), now=10.0 + i)
            == []
        )
    for i, token in enumerate(["2.1315", "2.1315", "2.1315", "2.1315"]):
        assert (
            det.process_event(ClientEvent(type="chat_message", payload={"sender": f"M{i}", "text": token}), now=30.0 + i)
            == []
        )


def test_dynamic_consensus_burst_unifies_persian_and_ascii_digits() -> None:
    det = make_detector()
    fired = []
    for idx, (sender, token) in enumerate([("S1", "۴"), ("S2", "4"), ("S3", "۴"), ("S4", "4")]):
        fired.extend(
            det.process_event(
                ClientEvent(type="chat_message", payload={"sender": sender, "text": token}),
                now=200.0 + idx,
            )
        )
    assert len(fired) == 1
    assert fired[0].category == "chat_burst_consensus"
    assert "4" in fired[0].action_hint


def test_host_prompt_link_direct_name_and_neighbor() -> None:
    det = make_detector()

    a1 = det.process_event(
        ClientEvent(type="chat_message", payload={"sender": "دکتر احمدی", "text": "adad 7 befrestid"}),
        now=10.0,
    )
    assert len(a1) == 1 and a1[0].category == "host_prompt"

    a2 = det.process_event(
        ClientEvent(type="chat_message", payload={"sender": "دکتر احمدی", "text": "https://forms.gle/abc123"}),
        now=11.0,
    )
    assert len(a2) == 1 and a2[0].category == "host_link" and a2[0].bypasses_cooldown is True

    a3 = det.process_event(
        ClientEvent(type="chat_message", payload={"sender": "دکتر احمدی", "text": "آقای مرادی هستید؟"}),
        now=12.0,
    )
    assert len(a3) == 1 and a3[0].category == "neighbor_name" and a3[0].bypasses_cooldown is True

    a4 = det.process_event(
        ClientEvent(type="chat_message", payload={"sender": "دکتر احمدی", "text": "امیررضا مرزانی میکروفون"}),
        now=13.0,
    )
    assert len(a4) == 1 and a4[0].category == "direct_name" and a4[0].severity == "CRITICAL"
