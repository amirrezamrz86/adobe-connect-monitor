"""Unit tests for cooldown anti-spam, escalation overrides, mute, and watchdog."""

from src.detector import AlertCandidate
from src.state_machine import AlertStateMachine


class FakeClock:
    def __init__(self, start: float = 1000.0) -> None:
        self.t = start

    def __call__(self) -> float:
        return self.t

    def advance(self, seconds: float) -> None:
        self.t += seconds


def make_alert(severity: str = "HIGH", category: str = "chat_burst_present", bypass: bool = False) -> AlertCandidate:
    return AlertCandidate(
        severity=severity,  # type: ignore[arg-type]
        category=category,
        title="Test Alert",
        evidence="Sample",
        action_hint="Act",
        bypasses_cooldown=bypass,
    )


def test_cooldown_suppresses_generic_but_allows_escalation_override() -> None:
    clock = FakeClock(1000.0)
    sm = AlertStateMachine(cooldown_sec=180.0, now_fn=clock)

    # First generic burst fires and enters ROLL_CALL_ACTIVE
    d1 = sm.evaluate(make_alert("HIGH", "chat_burst_present", bypass=False))
    assert d1.should_send is True
    assert sm.state_name == "ROLL_CALL_ACTIVE"

    # Second generic burst 20s later is suppressed
    clock.advance(20.0)
    d2 = sm.evaluate(make_alert("HIGH", "host_prompt", bypass=False))
    assert d2.should_send is False
    assert sm.alerts_suppressed == 1

    # Direct name call / Poll / Private Chat breaks straight through cooldown
    d3 = sm.evaluate(make_alert("CRITICAL", "direct_name", bypass=True))
    assert d3.should_send is True
    assert d3.reason == "escalation_override"

    # After cooldown expires (>180s), generic alerts fire again
    clock.advance(165.0)
    assert sm.state_name == "IDLE"
    d4 = sm.evaluate(make_alert("HIGH", "chat_burst_present", bypass=False))
    assert d4.should_send is True


def test_mute_suppresses_everything_until_expiry_or_unmute() -> None:
    clock = FakeClock(2000.0)
    sm = AlertStateMachine(now_fn=clock)

    sm.mute(15)
    assert sm.state_name == "MUTED"
    assert sm.evaluate(make_alert("CRITICAL", "poll_opened", bypass=True)).should_send is False

    sm.unmute()
    assert sm.state_name == "IDLE"
    assert sm.evaluate(make_alert("CRITICAL", "poll_opened", bypass=True)).should_send is True


def test_watchdog_fires_once_on_disconnect_and_recovers_on_heartbeat() -> None:
    clock = FakeClock(5000.0)
    sm = AlertStateMachine(watchdog_timeout_sec=25.0, now_fn=clock)

    assert sm.on_session_connected("Networks 101") is None
    clock.advance(20.0)
    assert sm.check_watchdog() is None

    # Past 25s -> fires CRITICAL disconnect alert once
    clock.advance(6.0)
    wd1 = sm.check_watchdog()
    assert wd1 is not None
    assert wd1.severity == "CRITICAL"
    assert wd1.category == "watchdog_disconnected"

    # Second watchdog poll does not spam
    clock.advance(10.0)
    assert sm.check_watchdog() is None

    # Heartbeat returns -> emits INFO recovery notice and resets watchdog
    rec = sm.on_heartbeat()
    assert rec is not None
    assert rec.category == "watchdog_recovered"
    assert sm.disconnect_alert_sent is False


def test_audio_arm_phase3_stub_toggles() -> None:
    sm = AlertStateMachine()
    assert sm.audio_armed is False
    assert sm.toggle_audio_arm_stub() is True
    assert sm.toggle_audio_arm_stub() is False
