"""Reject session timings that leave an activity reporting gap at expiry."""

import pytest
from pydantic import ValidationError

from app.core.config import Settings


@pytest.mark.parametrize("overrides", [
    {"auth_idle_timeout_seconds": 0},
    {"auth_session_lifetime_seconds": 299},
    {"auth_idle_warning_seconds": 0},
    {"auth_activity_throttle_seconds": 0},
    {"auth_idle_warning_seconds": 60, "auth_idle_timeout_seconds": 60},
    {"auth_activity_throttle_seconds": 61, "auth_idle_warning_seconds": 60},
    {"auth_idle_timeout_seconds": 901, "auth_session_lifetime_seconds": 900},
])
def test_invalid_session_timing_configuration_is_rejected(overrides):
    with pytest.raises(ValidationError):
        Settings(_env_file=None, **overrides)


def test_shorter_valid_session_configuration_can_be_deployed():
    settings = Settings(
        _env_file=None, auth_idle_timeout_seconds=600,
        auth_session_lifetime_seconds=14400, auth_idle_warning_seconds=30,
        auth_activity_throttle_seconds=30,
    )
    assert settings.auth_idle_timeout_seconds == 600
    assert settings.auth_session_lifetime_seconds == 14400
