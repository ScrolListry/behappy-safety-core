from behappy.settings import load_settings


def test_production_sensitive_defaults_are_locked(monkeypatch):
    for name in (
        "LIVE_TRADING_ENABLED",
        "REGISTRATION_MODE",
        "RAZORPAY_MODE",
        "OPENAI_MODEL",
    ):
        monkeypatch.delenv(name, raising=False)
    settings = load_settings()
    assert settings.live_trading_enabled is False
    assert settings.registration_mode == "closed"
    assert settings.razorpay_mode == "test"
    assert settings.openai_model == "gpt-5.6-luna"


def test_live_caps_default_to_private_release_limits(monkeypatch):
    for name in (
        "LIVE_MAX_ORDER_INR",
        "LIVE_MAX_DAILY_SUBMITTED_INR",
        "LIVE_MAX_PENDING_ORDERS",
    ):
        monkeypatch.delenv(name, raising=False)
    settings = load_settings()
    assert settings.live_max_order_inr == 1_000
    assert settings.live_max_daily_submitted_inr == 2_000
    assert settings.live_max_pending_orders == 1
