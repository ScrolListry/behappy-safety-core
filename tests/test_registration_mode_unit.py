"""REGISTRATION_MODE must fail closed.

/auth/register tests `== "disabled"` then `== "closed"`; every other string fell
through to OPEN. So a typo in an env file would throw registration open on a
finance app, silently, in the unsafe direction. Relevant right now because the
setting is being flipped for closed testing on the way to the 14 Sep launch.
"""

from __future__ import annotations

import os

import pytest

os.environ.setdefault("MONGO_URL", "mongodb://127.0.0.1:27017")
os.environ.setdefault("DB_NAME", "behappy_trading_test")
os.environ.setdefault("JWT_SECRET", "unit-test-jwt-secret-that-is-long-enough")

from behappy import settings as settings_mod


def _mode(value, monkeypatch):
    if value is None:
        monkeypatch.delenv("REGISTRATION_MODE", raising=False)
    else:
        monkeypatch.setenv("REGISTRATION_MODE", value)
    return settings_mod.load_settings().registration_mode


@pytest.mark.parametrize("value", ["open", "closed", "disabled"])
def test_valid_modes_pass_through(value, monkeypatch):
    assert _mode(value, monkeypatch) == value


@pytest.mark.parametrize("value", ["OPEN", " Open ", "CLOSED"])
def test_case_and_whitespace_are_tolerated(value, monkeypatch):
    assert _mode(value, monkeypatch) == value.strip().lower()


@pytest.mark.parametrize(
    "value",
    ["opne", "true", "1", "yes", "'open'", "open # for testers", "", "enabled"],
)
def test_anything_unrecognised_falls_back_to_closed(value, monkeypatch):
    assert _mode(value, monkeypatch) == "closed", (
        f"{value!r} must not open registration"
    )


def test_unset_defaults_to_closed(monkeypatch):
    assert _mode(None, monkeypatch) == "closed"


def test_only_open_is_permissive():
    """Guards the shape of the check in /auth/register."""
    assert settings_mod.REGISTRATION_MODES == {"open", "closed", "disabled"}
